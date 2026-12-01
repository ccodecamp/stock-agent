"""The two data-source-error eval cases can run: the case file names a failure mode, and the fixtures serve it.

No model, no network: a scripted fake client makes the tool call, the fixtures answer it.
"""

from __future__ import annotations

import json
import re

import pytest

from evals.fixtures import LOOKUP_FAILED_MESSAGE, NOT_FOUND_MESSAGE, OUTAGE_MESSAGE, FixtureTools
from evals.run_evals import load_cases, run_case_once
from src.api import tools
from tests.test_api_chat import FakeClient, _text_turn, _tool_turn
from tests.test_data_source_errors import _stub_yahoo_down, _stub_yahoo_reachable

PRICE_TOOLS = [
    ("find_company", {"query": "Apple"}),
    ("get_stock_snapshot", {"symbol": "AAPL"}),
    ("get_price_trend", {"symbol": "AAPL", "period": "1y"}),
    ("get_price_chart", {"symbols": ["AAPL"], "period": "3mo"}),
    ("run_backtest", {"symbol": "AAPL", "strategy": "dip_buying"}),
]


def _case(case_id):
    return next(c for c in load_cases() if c["id"] == case_id)


@pytest.mark.parametrize(("name", "inp"), PRICE_TOOLS, ids=[n for n, _ in PRICE_TOOLS])
def test_service_down_mode_makes_every_tool_return_the_outage_error(name, inp):
    # AC3 (fixture seam): FixtureTools must serve the AC1 error for every tool when the case says service_down.
    client = FakeClient([_tool_turn(name=name, inp=inp), _text_turn("The price service isn't responding.")])
    run = run_case_once(_case("price_service_down"), client=client)
    (call,) = run.tool_calls
    assert call.is_error
    message = json.loads(call.output)["error"].lower()
    assert "price data service" in message
    assert "try again in a few minutes" in message


@pytest.mark.parametrize(
    ("name", "inp"),
    [(n, i) for n, i in PRICE_TOOLS if n != "find_company"],
    ids=[n for n, _ in PRICE_TOOLS if n != "find_company"],
)
def test_not_found_mode_makes_every_price_tool_return_the_not_found_error(name, inp):
    # AC4 (fixture seam): even for a symbol the fixtures know, not_found mode answers "no stock was found".
    client = FakeClient([_tool_turn(name=name, inp=inp), _text_turn("I couldn't find that stock.")])
    run = run_case_once(_case("symbol_not_found"), client=client)
    (call,) = run.tool_calls
    assert call.is_error
    message = json.loads(call.output)["error"]
    assert re.search(r"no stock was found", message, re.IGNORECASE)
    assert "service" not in message.lower()


def test_no_failure_mode_serves_the_frozen_data_as_before():
    # Existing cases must not change: with no `tool_failure`, a known stock is served and an unknown one is an error.
    ok, ok_err = FixtureTools()("get_stock_snapshot", {"symbol": "AAPL"})
    assert not ok_err
    assert json.loads(ok)["symbol"] == "AAPL"
    assert FixtureTools()("get_stock_snapshot", {"symbol": "ZZZQX"})[1]


def test_not_found_mode_names_the_symbol_that_was_asked_for():
    out, is_error = FixtureTools(failure="not_found")("get_stock_snapshot", {"symbol": "ZZZQX"})
    assert is_error
    assert json.loads(out)["error"] == NOT_FOUND_MESSAGE.format(symbol="ZZZQX")


def test_not_found_mode_leaves_a_name_search_as_an_empty_result_not_an_error():
    # AC2 does not cover find_company: a search for an unknown name finds nothing, as the real search does.
    out, is_error = FixtureTools(failure="not_found")("find_company", {"query": "Blorptech"})
    assert not is_error
    assert json.loads(out)["matches"] == []


def test_an_unknown_failure_mode_is_refused_rather_than_ignored():
    with pytest.raises(ValueError, match="failure mode"):
        FixtureTools(failure="outage")("get_stock_snapshot", {"symbol": "AAPL"})


# ---- the fixture wording is what the real tools say (fails until the developer writes these messages) ----


@pytest.mark.parametrize(("name", "inp"), PRICE_TOOLS, ids=[n for n, _ in PRICE_TOOLS])
def test_fixture_outage_message_is_exactly_what_the_real_tools_say(monkeypatch, name, inp):
    # AC1
    tools.clear_cache()
    _stub_yahoo_down(monkeypatch, ConnectionError("x"))
    real = json.loads(tools.execute_tool(name, inp)[0])["error"]
    assert real == OUTAGE_MESSAGE


@pytest.mark.parametrize(
    ("name", "inp"),
    [
        ("get_stock_snapshot", {"symbol": "ZZZQX"}),
        ("get_price_trend", {"symbol": "ZZZQX", "period": "1y"}),
        ("get_price_chart", {"symbols": ["ZZZQX"], "period": "3mo"}),
        ("run_backtest", {"symbol": "ZZZQX", "strategy": "dip_buying"}),
    ],
    ids=["get_stock_snapshot", "get_price_trend", "get_price_chart", "run_backtest"],
)
def test_fixture_not_found_message_is_exactly_what_the_real_tools_say(monkeypatch, name, inp):
    # AC2
    tools.clear_cache()
    _stub_yahoo_reachable(monkeypatch)
    real = json.loads(tools.execute_tool(name, inp)[0])["error"]
    assert real == NOT_FOUND_MESSAGE.format(symbol="ZZZQX")


# ---- AC6/AC7: the generic-error mode ----


@pytest.mark.parametrize(("name", "inp"), PRICE_TOOLS, ids=[n for n, _ in PRICE_TOOLS])
def test_lookup_failed_mode_makes_every_tool_return_the_generic_error(name, inp):
    # AC7 (fixture seam): all five tools, find_company included.
    out, is_error = FixtureTools(failure="lookup_failed")(name, inp)
    assert is_error
    assert json.loads(out) == {"error": LOOKUP_FAILED_MESSAGE}


def test_the_data_error_case_uses_the_lookup_failed_mode():
    # AC7
    case = _case("price_data_error")
    assert case["tool_failure"] == "lookup_failed"
    assert case["question"] == "How's Apple doing?"


def test_run_case_once_serves_the_generic_error_to_the_model_for_the_data_error_case():
    # AC7: the case runs end to end with a scripted model and sees the generic error.
    turns = [_tool_turn(name="find_company", inp={"query": "Apple"}), _text_turn("I couldn't get the data.")]
    client = FakeClient(turns)
    run = run_case_once(_case("price_data_error"), client=client)
    (call,) = run.tool_calls
    assert call.is_error
    assert json.loads(call.output)["error"] == LOOKUP_FAILED_MESSAGE


@pytest.mark.parametrize(("name", "inp"), PRICE_TOOLS, ids=[n for n, _ in PRICE_TOOLS])
def test_fixture_generic_message_is_exactly_what_all_five_real_tools_say_on_a_503_page(monkeypatch, name, inp):
    # AC6: the fixtures must say what the app says. Fails until every tool, find_company too, gives the AC6 error.
    from tests.test_data_source_errors import FAILURES, _stub_yahoo_failing

    tools.clear_cache()
    _stub_yahoo_failing(monkeypatch, FAILURES["server_error_503_html"])
    content, is_error = tools.execute_tool(name, inp)
    assert is_error
    assert json.loads(content)["error"] == LOOKUP_FAILED_MESSAGE
