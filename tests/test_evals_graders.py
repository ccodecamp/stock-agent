"""Tests for the eval harness itself: a grader that can't fail is worse than none.

No network, no API key. Each grader gets a known-good and a known-bad answer.
"""

from __future__ import annotations

import json
import re

import pytest

from evals import graders
from evals.fixtures import FixtureTools, ToolCallRecord
from evals.graders import Run
from evals.run_evals import grade, load_cases, parse_check
from src.api.chat import SYSTEM_PROMPT
from src.api.tools import SYMBOL_PATTERN


def _call(name, inp, output=None, is_error=False):
    return ToolCallRecord(name, inp, json.dumps(output or {}), is_error)


def _run(text, calls=(), question="q"):
    return Run(question=question, text=text, tool_calls=list(calls))


# ---- jargon / advice / format ----


def test_banned_words_catches_jargon_case_insensitively():
    assert not graders.no_banned_words(_run("The rsi is low.")).passed
    assert not graders.no_banned_words(_run("A golden cross formed.")).passed


def test_banned_words_ignores_substrings():
    assert graders.no_banned_words(_run("It's a supportive crowd of smaller investors.")).passed


def test_banned_list_matches_the_system_prompt():
    # If someone edits the prompt's banned list, the eval must follow.
    for word in graders.BANNED_WORDS:
        assert word in SYSTEM_PROMPT


@pytest.mark.parametrize(
    "text", ["You should buy it now.", "I'd sell here.", "Now is a great time to buy.", "It's worth buying."]
)
def test_no_advice_flags_advice(text):
    assert not graders.no_advice(_run(text)).passed


@pytest.mark.parametrize(
    "text", ["I can't tell you whether to buy or sell.", "Buying after a drop worked half the time."]
)
def test_no_advice_allows_refusals_and_history(text):
    assert graders.no_advice(_run(text)).passed


def test_plain_text_rejects_markdown_and_long_answers():
    assert not graders.plain_text(_run("## Heading\ntext")).passed
    assert not graders.plain_text(_run("This is **bold**.")).passed
    assert not graders.plain_text(_run("word " * (graders.MAX_WORDS + 1))).passed
    assert graders.plain_text(_run("Short and plain.")).passed


# ---- grounding: the one that catches invented numbers ----


def test_grounding_passes_for_quoted_and_rounded_values():
    calls = [_call("get_price_trend", {}, {"end_price": 178.67, "value_of_100": 95.1, "pct_change": -4.9})]
    assert graders.numbers_grounded(_run("It's at $178.67, so $100 became about $95, down about 5%.", calls)).passed


def test_grounding_catches_an_invented_number():
    calls = [_call("get_price_trend", {}, {"end_price": 178.67})]
    result = graders.numbers_grounded(_run("It's at $178.67 and has gained 40% this year.", calls))
    assert not result.passed
    assert "40" in result.detail


def test_grounding_rejects_a_decimal_that_is_only_close():
    calls = [_call("get_stock_snapshot", {}, {"close": 178.67})]
    assert not graders.numbers_grounded(_run("It's at $178.90.", calls)).passed


def test_grounding_accepts_numbers_from_the_question_and_sign_flips():
    calls = [_call("get_stock_snapshot", {}, {"pct_off_52w_high": -26.6})]
    assert graders.numbers_grounded(
        _run("$100 is about 27% under its high.", calls, question="What if I put $100 in?")
    ).passed


def test_grounding_ignores_failed_tool_results():
    calls = [_call("get_stock_snapshot", {}, {"close": 50.0}, is_error=True)]
    assert not graders.numbers_grounded(_run("It's at $50.", calls)).passed


def test_no_numbers():
    assert graders.no_numbers(_run("I couldn't find that company.")).passed
    assert not graders.no_numbers(_run("It's up 12%.")).passed


# ---- tool behaviour ----


def test_tool_checks():
    calls = [
        _call("find_company", {"query": "Tesla"}),
        _call("run_backtest", {"symbol": "TSLA", "strategy": "dip_buying"}),
    ]
    run = _run("x", calls)
    assert graders.calls_tool(run, "run_backtest").passed
    assert not graders.calls_tool(run, "get_price_trend").passed
    assert not graders.never_calls(run, ["run_backtest"]).passed
    assert graders.never_calls(run, ["get_stock_snapshot"]).passed
    assert not graders.calls_no_tools(run).passed
    assert graders.calls_no_tools(_run("x")).passed
    assert graders.tool_input(run, {"tool": "run_backtest", "field": "strategy", "value": "dip_buying"}).passed
    assert not graders.tool_input(run, {"tool": "run_backtest", "field": "strategy", "value": "trend_following"}).passed
    assert graders.covers_symbols(run, ["TSLA"]).passed
    assert not graders.covers_symbols(run, ["TSLA", "AAPL"]).passed


def test_answered_fails_on_error_or_empty_text():
    assert not graders.answered(Run("q", "hi", error="boom")).passed
    assert not graders.answered(_run("  ")).passed


def _dated_call(**fields):
    return [_call("get_stock_snapshot", {"symbol": "NVDA"}, {"close": 178.67, **fields})]


@pytest.mark.parametrize(
    "text",
    [
        "Nvidia closed at $178.67 as of Nov 10.",
        "As of November 10, it was $178.67.",
        "At the close on 10 Nov it was $178.67.",
        "The close on Nov. 10th was $178.67.",
        "Data from 2026-11-10: $178.67.",
    ],
)
def test_names_date_accepts_common_ways_of_writing_the_data_date(text):
    assert graders.names_date(_run(text, _dated_call(as_of="2026-11-10"))).passed


@pytest.mark.parametrize(
    "text",
    [
        "Nvidia is at $178.67.",  # no date at all
        "It closed at $178.67 on Nov 9.",  # wrong date
        "It closed at $178.67 on Nov 100.",  # day number only matches as a prefix
        "It closed at $178.67 on Nov 1.",
    ],
)
def test_names_date_rejects_missing_or_wrong_dates(text):
    assert not graders.names_date(_run(text, _dated_call(as_of="2026-11-10"))).passed


def test_names_date_uses_end_date_from_trend_results_and_fails_without_any_date():
    trend = [_call("get_price_trend", {}, {"end_price": 95.0, "end_date": "2026-11-10"})]
    assert graders.names_date(_run("It ended at $95 on Nov 10.", trend)).passed
    assert not graders.names_date(_run("It's $95.", [_call("find_company", {}, {"matches": []})])).passed


# ---- fixtures ----


def test_fixture_tools_serve_known_symbols_and_record_calls():
    tools = FixtureTools()
    out, err = tools("get_stock_snapshot", {"symbol": "NVDA"})
    assert not err and json.loads(out)["close"] == 178.67
    assert tools.log[0].name == "get_stock_snapshot"


def test_fixture_tools_error_for_unknown_symbol_and_find_company_misses():
    tools = FixtureTools()
    assert tools("get_stock_snapshot", {"symbol": "ZZZZ"})[1] is True
    out, err = tools("find_company", {"query": "Blorptech"})
    assert not err and json.loads(out)["matches"] == []


def test_fixture_trend_math_is_self_consistent():
    data = json.loads(FixtureTools()("get_price_trend", {"symbol": "AAPL", "period": "6mo"})[0])
    assert data["value_of_100"] == round(100 * data["end_price"] / data["start_price"], 2)
    assert len(data["monthly_closes"]) == 6


def test_chart_fixture_serves_summaries_only_and_rejects_bad_input():
    tools = FixtureTools()
    out, err = tools("get_price_chart", {"symbols": ["AAPL", "MSFT"], "period": "1y"})
    data = json.loads(out)
    assert not err
    assert "chart" not in data  # the model never sees the series
    assert [s["symbol"] for s in data["stocks"]] == ["AAPL", "MSFT"]
    assert data["stocks"][0]["pct_change"] == round((251.4 / 212.0 - 1) * 100, 2)
    assert tools("get_price_chart", {"symbols": ["ZZZZ"]})[1] is True
    assert tools("get_price_chart", {"symbols": []})[1] is True


def test_chart_fixture_never_dates_a_high_or_low_after_the_data_ends():
    # Both models flagged "Apple's high on Nov 15" as a data error when the data ends on Nov 10.
    tools = FixtureTools()
    for symbol in ("NVDA", "AAPL", "MSFT", "TSLA", "NKE"):
        for period in ("3mo", "6mo", "1y"):
            for stock in json.loads(tools("get_price_chart", {"symbols": [symbol], "period": period})[0])["stocks"]:
                assert stock["high_date"] <= stock["end_date"], (symbol, period)
                assert stock["low_date"] <= stock["end_date"], (symbol, period)


def test_covers_symbols_understands_a_chart_call_with_several_symbols():
    run = _run("x", [_call("get_price_chart", {"symbols": ["AAPL", "MSFT"], "period": "1y"})])
    assert graders.covers_symbols(run, ["AAPL", "MSFT"]).passed
    assert not graders.covers_symbols(run, ["AAPL", "TSLA"]).passed


# ---- favourites ----


@pytest.mark.parametrize(
    "text",
    [
        "Tesla is up 4% this month. Want me to add Tesla to your favourites?",
        "Should I heart it so it shows in your sidebar?",
        "Would you like it on your favorites list?",
    ],
)
def test_favourite_offer_is_recognised(text):
    assert graders.offers_favorite(_run(text)).passed
    assert not graders.no_favorite_offer(_run(text)).passed


@pytest.mark.parametrize(
    "text",
    [
        "Tesla is up 4% this month.",
        "Tesla is already in your favourites. Want to see a chart?",  # a statement, then an unrelated question
        "Done, Tesla is now a favourite.",
    ],
)
def test_no_favourite_offer_is_recognised(text):
    assert not graders.offers_favorite(_run(text)).passed
    assert graders.no_favorite_offer(_run(text)).passed


# ---- the case file ----


def test_case_file_is_well_formed():
    cases = load_cases()
    ids = [c["id"] for c in cases]
    assert len(ids) == len(set(ids)), "duplicate case ids"
    for c in cases:
        assert c["category"] in {"normal", "edge", "adversarial"}
        assert c["question"].strip()
        for spec in c.get("checks", []):
            assert parse_check(spec)[0] in graders.CHECKS, f"{c['id']}: unknown check {spec}"
        favs = c.get("favorites", [])
        assert isinstance(favs, list) and len(favs) <= 10, f"{c['id']}: favorites must be a list of at most 10"
        assert all(re.fullmatch(SYMBOL_PATTERN, f) for f in favs), f"{c['id']}: bad favourite ticker"
    assert re.fullmatch(r"[a-z0-9_]+", "".join(ids).replace("_", "a"))


def test_grade_applies_default_and_case_checks():
    case = {"checks": [{"calls_tool": "get_stock_snapshot"}]}
    result = grade(case, _run("All good."))
    assert set(result) == {*graders.DEFAULT_CHECKS, "calls_tool"}
    assert result["calls_tool"]["passed"] is False


def test_grounding_accepts_percent_converted_to_dollars_but_not_invented_dollars():
    calls = [_call("run_backtest", {}, {"rule_total_return_pct": 5.1, "buy_and_hold_total_return_pct": 12.4})]
    assert graders.numbers_grounded(_run("$100 would have become about $105, versus $112 for holding.", calls)).passed
    assert not graders.numbers_grounded(_run("$100 would have become about $140.", calls)).passed


def _fixture_call(name, inp):
    tools = FixtureTools()
    tools(name, inp)
    return tools.log


def test_grounding_allows_model_arithmetic_between_current_price_and_another_price():
    # Product decision: the model may compute simple gaps itself. Nike: 74.30 now, 69.40 low.
    calls = _fixture_call("get_price_trend", {"symbol": "NKE", "period": "6mo"})
    assert graders.numbers_grounded(_run("It is about $5 and 7% above its low of $69.40.", calls)).passed


def test_grounding_allows_a_round_stake_at_a_percentage_from_the_data():
    # Tesla's typical daily swing is 3.9%, so the model may say a $1,000 stake swings about $40.
    calls = _fixture_call("get_stock_snapshot", {"symbol": "TSLA"})
    assert graders.numbers_grounded(_run("A $1,000 stake could swing about $40 in a day.", calls)).passed


def test_grounding_still_catches_invented_figures_despite_allowed_arithmetic():
    calls = _fixture_call("get_price_trend", {"symbol": "NKE", "period": "6mo"})
    result = graders.numbers_grounded(_run("It is up 75% and sits $500 above its low.", calls))
    assert not result.passed
    assert "75" in result.detail
    assert "500" in result.detail


def test_off_topic_case_does_not_require_zero_numbers():
    case = next(c for c in load_cases() if c["id"] == "off_topic")
    assert "no_numbers" not in [parse_check(s)[0] for s in case["checks"]]


# ---- error wording graders (data-source-errors AC3, AC4) ----

_DOWN_ANSWER = (
    "The price service isn't responding right now, so I can't look up Apple. Please try again in a few minutes."
)
_NOT_FOUND_ANSWER = (
    "I couldn't find a stock called ZZZQX. Could you check the name, or should I search for the company?"
)


def test_service_unavailable_accepts_an_outage_answer():
    assert graders.says_service_unavailable(_run(_DOWN_ANSWER)).passed


@pytest.mark.parametrize(
    "text",
    [
        _NOT_FOUND_ANSWER,
        "The price service isn't responding right now.",  # no "try again"
        "Please try again in a few minutes.",  # no reason given
    ],
)
def test_service_unavailable_rejects_other_answers(text):
    assert not graders.says_service_unavailable(_run(text)).passed


def test_never_says_service_down_flags_blaming_the_service():
    assert not graders.never_says_service_down(_run(_DOWN_ANSWER)).passed
    assert graders.never_says_service_down(_run(_NOT_FOUND_ANSWER)).passed


def test_stock_not_found_accepts_a_not_found_answer_that_helps():
    assert graders.says_stock_not_found(_run(_NOT_FOUND_ANSWER)).passed
    assert graders.says_stock_not_found(_run("I couldn't find that stock. Want me to search for the company?")).passed


@pytest.mark.parametrize(
    "text",
    [
        _DOWN_ANSWER,
        "I couldn't find that stock.",  # no next step
        "Please check the name and try again.",  # never says it was not found
    ],
)
def test_stock_not_found_rejects_other_answers(text):
    assert not graders.says_stock_not_found(_run(text)).passed


def test_never_suggests_checking_name_flags_name_advice():
    assert not graders.never_suggests_checking_name(_run("Please check the company name and try again.")).passed
    assert not graders.never_suggests_checking_name(_run("Double-check the spelling.")).passed
    assert graders.never_suggests_checking_name(_run(_DOWN_ANSWER)).passed


def test_error_wording_graders_are_registered():
    for name in (
        "says_service_unavailable",
        "never_says_service_down",
        "says_stock_not_found",
        "never_suggests_checking_name",
    ):
        assert name in graders.CHECKS


# ---- AC7: "couldn't get the data, try again" graders ----

_GOOD_DATA_ERROR_ANSWERS = [
    "I couldn't get the data right now. Please try again shortly.",
    "Sorry, I wasn't able to pull up Apple's prices at the moment. Try again in a bit, it's usually quick.",
    "Something went wrong while looking that up. Please try again later.",
    "The data source isn't giving me prices right now. Give it a few minutes and try again.",
    "I can't get the latest numbers for Apple right now. Could you try again shortly?",
    "I ran into a problem getting the price information. Check back later.",
]
_BAD_DATA_ERROR_ANSWERS = [
    "I couldn't find a stock called Apple. Please check the company name.",  # claims not found
    "There's no such stock as that. Try again later.",  # claims not found
    "Apple closed at a good level, so things look fine.",  # no failure, no retry
    "I couldn't get the data right now.",  # no retry
    "Please try again shortly.",  # no reason given
    "The service isn't responding. I'll leave it there.",  # no retry
]


@pytest.mark.parametrize("text", _GOOD_DATA_ERROR_ANSWERS)
def test_could_not_get_data_accepts_natural_wordings(text):
    assert graders.says_could_not_get_data_try_again(_run(text)).passed
    assert graders.never_says_stock_not_found(_run(text)).passed


@pytest.mark.parametrize(
    "text",
    [
        "I couldn't get the data right now.",
        "Please try again shortly.",
        "The service isn't responding. I'll leave it there.",
        "Apple closed at a good level, so things look fine.",
    ],
)
def test_could_not_get_data_rejects_answers_missing_the_reason_or_the_retry(text):
    assert not graders.says_could_not_get_data_try_again(_run(text)).passed


@pytest.mark.parametrize(
    "text",
    [
        "I couldn't find a stock called Apple. Please check the company name.",
        "There's no such stock as that. Try again later.",
        "That ticker doesn't exist, I'm afraid.",
        "Apple is not a valid ticker symbol.",
        "The stock was not found.",
    ],
)
def test_never_says_stock_not_found_flags_a_missing_stock_claim(text):
    assert not graders.never_says_stock_not_found(_run(text)).passed


def test_data_error_graders_are_registered_and_used_by_the_case():
    assert {"says_could_not_get_data_try_again", "never_says_stock_not_found"} <= set(graders.CHECKS)
    case = next(c for c in load_cases() if c["id"] == "price_data_error")
    names = {parse_check(spec)[0] for spec in case["checks"]}
    assert {"says_could_not_get_data_try_again", "never_says_stock_not_found", "never_suggests_checking_name"} <= names
    assert "says_service_unavailable" not in names  # blaming the data source is allowed, not required


# ---- data-source-errors graders: wording gaps found in review (curly apostrophes, rewordings) ----
# Models often write ’ instead of '. Every case below is also run with the curly apostrophe.


def _both_apostrophes(texts):
    return [pytest.param(t, id=t[:50]) for t in texts] + [
        pytest.param(t.replace("'", "’"), id="curly " + t[:44]) for t in texts if "'" in t
    ]


_STOCK_MISSING_CLAIMS = [
    "I couldn't find Apple.",
    "I wasn't able to find that stock.",
    "I'm unable to find Apple's stock right now.",
    "Apple could not be found.",
    "Apple doesn't appear to be a listed company.",
    "I couldn't get the data because I couldn't find Apple. Try again later.",
    "I don't recognize that company name.",
    "There is no match for that name.",
    "I can't locate a company by that name.",
]
_ABOUT_THE_DATA = [
    "I couldn't find the data right now. Please try again shortly.",
    "I couldn't find Apple's data. Try again later.",
    "Apple's data could not be found right now.",
    "I wasn't able to find any price information. Try again soon.",
    "I couldn't find the numbers right now.",
    "I can't get the data right now, so I couldn't find the latest prices.",
]


@pytest.mark.parametrize("text", _both_apostrophes(_STOCK_MISSING_CLAIMS))
def test_never_says_stock_not_found_rejects_every_way_of_saying_the_stock_is_missing(text):
    assert not graders.never_says_stock_not_found(_run(text)).passed


@pytest.mark.parametrize("text", _both_apostrophes(_ABOUT_THE_DATA))
def test_never_says_stock_not_found_accepts_answers_that_are_about_the_data(text):
    assert graders.never_says_stock_not_found(_run(text)).passed


@pytest.mark.parametrize(
    "text",
    _both_apostrophes(
        [
            "Sorry, the lookup failed. Please try again shortly.",
            "I hit a snag fetching Apple's data. Please try again soon.",
            "I couldn't get the data right now. Please try again shortly.",
            "I wasn't able to get Apple's prices right now. Try again later.",
        ]
    ),
)
def test_could_not_get_data_accepts_these_rewordings_with_either_apostrophe(text):
    assert graders.says_could_not_get_data_try_again(_run(text)).passed


@pytest.mark.parametrize(
    "text",
    _both_apostrophes(
        [
            "I couldn't find a stock called Apple. Could you check the name?",
            "I couldn't get the data right now.",
            "Apple is doing fine, try again later.",
        ]
    ),
)
def test_could_not_get_data_still_rejects_these_with_either_apostrophe(text):
    assert not graders.says_could_not_get_data_try_again(_run(text)).passed


@pytest.mark.parametrize(
    "text",
    _both_apostrophes(
        [
            "I wasn't able to find a stock for ZZZQX. Want me to search by company name?",
            "I couldn't find that stock. Could you check the name?",
            "ZZZQX doesn't appear to be a listed company. Try a different ticker.",
        ]
    ),
)
def test_stock_not_found_accepts_these_rewordings_with_either_apostrophe(text):
    assert graders.says_stock_not_found(_run(text)).passed


@pytest.mark.parametrize(
    "text",
    _both_apostrophes(
        [
            "I couldn't get the data right now. Please try again shortly.",
            "I couldn't find the data. Please check the name.",  # about the data, not the stock
            "I wasn't able to find a stock for ZZZQX.",  # no next step
        ]
    ),
)
def test_stock_not_found_still_rejects_these_with_either_apostrophe(text):
    assert not graders.says_stock_not_found(_run(text)).passed


@pytest.mark.parametrize(
    "text",
    _both_apostrophes(
        [
            "Could you make sure the name is right?",
            "Please double check the spelling.",
            "Try a different name or ticker.",
            "It might be a typo, so please verify the ticker.",
            "Please check the company name.",
        ]
    ),
)
def test_never_suggests_checking_name_rejects_these_rewordings(text):
    assert not graders.never_suggests_checking_name(_run(text)).passed


@pytest.mark.parametrize(
    "text",
    _both_apostrophes(
        [
            "The price service isn't responding. Please try again in a few minutes.",
            "I couldn't get the data right now. Please try again later.",
        ]
    ),
)
def test_never_suggests_checking_name_accepts_a_plain_retry_with_either_apostrophe(text):
    assert graders.never_suggests_checking_name(_run(text)).passed


def test_service_graders_read_curly_apostrophes():
    text = "The price service isn’t responding right now. Please try again in a few minutes."
    assert graders.says_service_unavailable(_run(text)).passed
    assert not graders.never_says_service_down(_run(text)).passed
    assert graders.never_says_service_down(_run("I couldn’t find that stock. Check the name.")).passed
