"""Plain-English data source errors: "the price service is down" and "no such stock" must read differently.

No network. Yahoo is stubbed one level below yfinance: the HTTP session's `get` returns recorded-shape responses
(status code, body) or raises. yfinance's own code (cookies aside) runs on top, so the app can detect the
difference through any yfinance entry point (download, Ticker.history, Search) and sees what yfinance really does.
The response shapes were recorded from real Yahoo for an unknown symbol (404 with a "Not Found" chart error, a 404
quoteSummary, an empty v7 quote). Each stub also isolates yfinance's global state (timezone cache, lookup counter,
call cache) so results never depend on test order.
"""

from __future__ import annotations

import json
import re

import pytest
import requests
import yfinance as yf
from curl_cffi import requests as curl_requests
from curl_cffi.requests import exceptions as curl_exceptions
from yfinance.data import YfData
from yfinance.exceptions import YFPricesMissingError

from src.api import tools
from tests.test_api_chat import FakeClient, _text_turn, _tool_turn
from tests.test_indicators import _synthetic_df

SECRET = "boom-host-8472.internal"

OUTAGES = [
    ConnectionError(SECRET),
    TimeoutError(SECRET),
    requests.exceptions.ConnectionError(SECRET),
    requests.exceptions.Timeout(SECRET),
    curl_exceptions.ConnectionError(SECRET),
    curl_exceptions.Timeout(SECRET),
]
OUTAGE_IDS = [f"{type(e).__module__.split('.')[0]}.{type(e).__name__}" for e in OUTAGES]

# One valid call per tool, for a stock that exists. (NVDA is served by the stub when Yahoo is reachable.)
CALLS = [
    ("find_company", {"query": "Nvidia"}),
    ("get_stock_snapshot", {"symbol": "NVDA"}),
    ("get_price_trend", {"symbol": "NVDA", "period": "1y"}),
    ("get_price_chart", {"symbols": ["NVDA", "AAPL"], "period": "3mo"}),
    ("run_backtest", {"symbol": "NVDA", "strategy": "dip_buying"}),
]
CALL_IDS = [name for name, _ in CALLS]

KNOWN = {"NVDA", "AAPL"}


class _Response:
    """What yfinance reads from an HTTP response: status code, text, url, json(), raise_for_status()."""

    def __init__(self, status, body, url="https://query1.finance.yahoo.com/"):
        self.status_code = status
        self.text = body if isinstance(body, str) else json.dumps(body)
        self.url = url

    def json(self):
        return json.loads(self.text)  # raises for a non-JSON body, as the real response does

    def raise_for_status(self):
        if self.status_code >= 400:
            raise curl_exceptions.HTTPError(f"HTTP Error {self.status_code}: {self.text}", response=self)


def _chart_payload(symbol):
    """Yahoo's chart answer for a stock it knows, built from the synthetic prices."""
    df = _synthetic_df(n=520)
    stamps = [int(t.replace(hour=14, minute=30).tz_localize("UTC").timestamp()) for t in df.index]
    meta = {
        "currency": "USD",
        "symbol": symbol,
        "exchangeName": "NMS",
        "instrumentType": "EQUITY",
        "exchangeTimezoneName": "America/New_York",
        "timezone": "EST",
        "gmtoffset": -18000,
        "regularMarketTime": stamps[-1],
        "firstTradeDate": stamps[0],
        "dataGranularity": "1d",
        "range": "2y",
        "validRanges": ["1d", "5d", "1mo", "3mo", "6mo", "1y", "2y", "5y", "10y", "ytd", "max"],
    }
    quote = {col.lower(): [float(v) for v in df[col]] for col in ("Open", "High", "Low", "Close", "Volume")}
    return {
        "chart": {
            "result": [
                {
                    "meta": meta,
                    "timestamp": stamps,
                    "indicators": {"quote": [quote], "adjclose": [{"adjclose": quote["close"]}]},
                }
            ],
            "error": None,
        }
    }


def _isolate_yfinance(monkeypatch):
    """Cut yfinance's global state and its network-only steps, so a test does not depend on other tests."""
    from yfinance import base as yf_base
    from yfinance import cache as yf_cache

    # Timezone cache: a real one is a file on disk shared by every run. A dummy never remembers anything.
    monkeypatch.setattr(yf_cache._TzCacheManager, "_tz_cache", yf_cache._TzCacheDummy())
    # The first two failed timezone lookups in a process go through Ticker.info, later ones do not. Start each
    # test from the same point (0) so the Ticker.info path is always the one exercised, as in a fresh process.
    monkeypatch.setattr(yf_base, "_tz_info_fetch_ctr", 0)
    YfData.cache_get.cache_clear()  # YfData.cache_get remembers answers per URL for the whole process
    # Cookie and crumb are fetched from Yahoo before a request; there is no Yahoo here.
    monkeypatch.setattr(YfData, "_get_cookie_and_crumb", lambda self, timeout=30: (None, "basic"))
    monkeypatch.setattr(YfData, "_set_cookie_strategy", lambda self, *a, **k: None)


def _patch_yahoo_http(monkeypatch, handler):
    """handler(url) returns a _Response or raises. Installed as get/post of yfinance's HTTP session class (yf.download
    builds a fresh session on every call, so patching one session object would let it reach the real Yahoo)."""
    _isolate_yfinance(monkeypatch)
    monkeypatch.setattr(curl_requests.Session, "get", lambda self, url=None, **kwargs: handler(url))
    monkeypatch.setattr(curl_requests.Session, "post", lambda self, url=None, **kwargs: handler(url))


def _stub_yahoo_down(monkeypatch, exc):
    """Yahoo cannot be reached: every HTTP request fails with the connection error."""

    def handler(url):
        raise exc

    _patch_yahoo_http(monkeypatch, handler)


def _symbol_of(url):
    return url.split("?")[0].rstrip("/").rsplit("/", 1)[-1]


def _reachable_handler(url):
    """Real Yahoo: prices for KNOWN symbols; for any other symbol the recorded 404s and empty answers."""
    if "/finance/search" in url:
        return _Response(200, {"quotes": [{"symbol": "NVDA", "longname": "NVIDIA Corporation", "quoteType": "EQUITY"}]})
    symbol = _symbol_of(url)
    if "/v8/finance/chart/" in url:
        if symbol in KNOWN:
            return _Response(200, _chart_payload(symbol))
        error = {"code": "Not Found", "description": "No data found, symbol may be delisted"}
        return _Response(404, {"chart": {"result": None, "error": error}})
    if "/quoteSummary/" in url:
        error = {"code": "Not Found", "description": f"Quote not found for symbol: {symbol}"}
        return _Response(404, {"quoteSummary": {"result": None, "error": error}})
    if "/v7/finance/quote" in url:
        return _Response(200, {"quoteResponse": {"result": [], "error": None}})
    if "/timeseries/" in url:
        return _Response(200, {"timeseries": {"result": [{"meta": {"symbol": [symbol]}}], "error": None}})
    raise AssertionError(f"the stub has no answer for {url}")


def _stub_yahoo_reachable(monkeypatch):
    """Yahoo answers: prices for KNOWN symbols, the recorded "not found" answers for the rest."""
    _patch_yahoo_http(monkeypatch, _reachable_handler)


def _stub_yahoo_failing(monkeypatch, failure):
    """Yahoo is reachable-looking but a request for a KNOWN symbol's prices, or a name search, fails in some way that
    is neither an outage nor "no such stock". `failure` is an exception to raise or a _Response to return."""

    def handler(url):
        if "/finance/search" in url or ("/v8/finance/chart/" in url and _symbol_of(url) in KNOWN):
            if isinstance(failure, Exception):
                raise failure
            return failure
        return _reachable_handler(url)

    _patch_yahoo_http(monkeypatch, handler)


class _Flaky:
    """One stub whose answer changes mid-test: `bad` for a name search until `recovered` is set, then normal.
    Nothing is cleared when it flips, so anything yfinance remembers from the bad answer stays remembered."""

    recovered = False


def _stub_yahoo_flaky(monkeypatch, bad):
    state = _Flaky()

    def handler(url):
        if "/finance/search" in url and not state.recovered:
            return bad
        return _reachable_handler(url)

    _patch_yahoo_http(monkeypatch, handler)
    return state


def _break_our_code(monkeypatch):
    """An unexpected error in our own code: Yahoo answers fine, then the market lookup every tool uses blows up."""
    from src import markets

    calls = []

    def broken(symbol):
        calls.append(symbol)
        raise RuntimeError(SECRET)

    monkeypatch.setattr(markets, "lookup", broken)
    return calls


@pytest.fixture(autouse=True)
def _clean_cache():
    tools.clear_cache()
    yield
    tools.clear_cache()


def _run(name, inp):
    content, is_error = tools.execute_tool(name, inp)
    return content, json.loads(content), is_error


def _message(parsed):
    return parsed["error"]


# ---------------------------------------------------------------- AC1: Yahoo cannot be reached


@pytest.mark.parametrize(("name", "inp"), CALLS, ids=CALL_IDS)
@pytest.mark.parametrize("exc", OUTAGES, ids=OUTAGE_IDS)
def test_an_unreachable_price_service_says_so_and_asks_to_try_again(monkeypatch, name, inp, exc):
    # AC1
    _stub_yahoo_down(monkeypatch, exc)
    _, out, is_error = _run(name, inp)
    assert is_error
    message = _message(out).lower()
    assert "price data service" in message
    assert re.search(r"(couldn't|could not) be reached", message)
    assert "try again in a few minutes" in message


@pytest.mark.parametrize(("name", "inp"), CALLS, ids=CALL_IDS)
@pytest.mark.parametrize("exc", OUTAGES, ids=OUTAGE_IDS)
def test_an_unreachable_price_service_is_not_called_a_missing_stock_and_leaks_no_exception_text(
    monkeypatch, name, inp, exc
):
    # AC1: the outage message is the new one (so this cannot pass on the old generic text), without raw detail.
    _stub_yahoo_down(monkeypatch, exc)
    content, out, _ = _run(name, inp)
    assert "price data service" in _message(out).lower()
    lowered = content.lower()
    for wrong in ("no stock", "not found", "no price data", "check the company name", "check the name"):
        assert wrong not in lowered
    assert SECRET not in content
    assert type(exc).__name__ not in content
    for word in ("Traceback", "Error", "Exception", "curl", "requests"):
        assert word not in content


# ---------------------------------------------------------------- AC2: Yahoo answers, symbol unknown

NOT_FOUND_CALLS = [
    ("get_stock_snapshot", {"symbol": "ZZZQX"}),
    ("get_price_trend", {"symbol": "ZZZQX", "period": "1y"}),
    ("get_price_chart", {"symbols": ["ZZZQX"], "period": "3mo"}),
    ("get_price_chart", {"symbols": ["NVDA", "ZZZQX"], "period": "3mo"}),
    ("run_backtest", {"symbol": "ZZZQX", "strategy": "dip_buying"}),
]
NOT_FOUND_IDS = ["snapshot", "trend", "chart", "chart_with_one_good_symbol", "backtest"]


@pytest.mark.parametrize(("name", "inp"), NOT_FOUND_CALLS, ids=NOT_FOUND_IDS)
def test_an_unknown_symbol_says_no_stock_was_found_for_it(monkeypatch, name, inp):
    # AC2
    _stub_yahoo_reachable(monkeypatch)
    _, out, is_error = _run(name, inp)
    assert is_error
    message = _message(out)
    assert "no stock was found" in message.lower()
    assert "ZZZQX" in message


@pytest.mark.parametrize(("name", "inp"), NOT_FOUND_CALLS, ids=NOT_FOUND_IDS)
def test_an_unknown_symbol_is_not_reported_as_a_service_outage(monkeypatch, name, inp):
    # AC2: needs the new wording too, so it cannot pass on the old "No price data returned" text.
    _stub_yahoo_reachable(monkeypatch)
    content, out, _ = _run(name, inp)
    assert "no stock was found" in _message(out).lower()
    lowered = content.lower()
    for wrong in ("service", "reached", "try again", "down", "unavailable"):
        assert wrong not in lowered


# ---------------------------------------------------------------- AC2: only a real "no data" answer means "not found"
# A failed request says nothing about whether the stock exists. The wording for these errors is set by AC6 (see the
# AC6 tests below); this test checks the AC2 side: it is an error, it is not "no stock was found", nothing raw leaks.

FAILURES = {
    "rate_limited_429": _Response(429, "Too Many Requests " + SECRET),
    "server_error_503_html": _Response(503, "<html>Service Unavailable " + SECRET + "</html>"),
    "http_error_raised": requests.exceptions.HTTPError("503 " + SECRET),
    "curl_http_error_raised": curl_exceptions.HTTPError("503 " + SECRET),
    "code_bug_type_error": TypeError(SECRET),
}
PRICE_CALLS = [
    ("get_stock_snapshot", {"symbol": "NVDA"}),
    ("get_price_trend", {"symbol": "NVDA", "period": "1y"}),
    ("get_price_chart", {"symbols": ["NVDA", "AAPL"], "period": "3mo"}),
    ("run_backtest", {"symbol": "NVDA", "strategy": "dip_buying"}),
]


@pytest.mark.parametrize(("name", "inp"), PRICE_CALLS, ids=[n for n, _ in PRICE_CALLS])
@pytest.mark.parametrize("failure", FAILURES.values(), ids=FAILURES.keys())
def test_a_failed_request_for_a_real_stock_is_not_a_missing_stock_and_leaks_no_raw_text(
    monkeypatch, name, inp, failure
):
    # AC2
    _stub_yahoo_failing(monkeypatch, failure)
    content, out, is_error = _run(name, inp)
    assert is_error
    assert "no stock was found" not in content.lower()
    assert "no price data" not in content.lower()
    # Nothing raw gets out either (the secret sits in the exception or the response body).
    assert SECRET not in content
    for word in ("Traceback", "Error", "Exception", "HTTP", "curl", "<html>"):
        assert word not in content


# ---------------------------------------------------------------- AC6: any other failure -> the generic message

GENERIC = "Data source failed; try again shortly."
AC6_FAILURES = [
    "rate_limited_429",
    "server_error_503_html",
    "http_error_raised",
    "curl_http_error_raised",
    "code_bug_type_error",
]


# These cases must FAIL before the feature. Cases that already gave the generic message on HEAD are not here: they
# are in the separate regression test below.
AC6_CASES = [
    (which, name, inp)
    for which in AC6_FAILURES
    for name, inp in CALLS
    if not (name == "find_company" and which != "server_error_503_html")
]


@pytest.mark.parametrize(("which", "name", "inp"), AC6_CASES, ids=[f"{w}-{n}" for w, n, _ in AC6_CASES])
def test_an_unexpected_failure_gives_the_generic_message_for_every_tool(monkeypatch, which, name, inp):
    # AC6
    _stub_yahoo_failing(monkeypatch, FAILURES[which])
    _, out, is_error = _run(name, inp)
    assert is_error
    assert out["error"] == GENERIC


# AC6 REGRESSION CASES. These 9 cases already gave the generic message on HEAD, before this feature, so they would
# pass without any change. They are kept anyway because the new code decides what an error means (outage, not found,
# or neither), and a mistake there would turn these into "No stock was found" or an empty result. The user approved
# keeping them as an exception to "new tests must fail first", for this run only. Do not add other passing cases here.
REGRESSION_CASES = [
    ("find_company", {"query": "Nvidia"}, which)
    for which in ("rate_limited_429", "http_error_raised", "curl_http_error_raised", "code_bug_type_error")
] + [(name, inp, "our_own_code_breaks") for name, inp in CALLS]


@pytest.mark.parametrize(
    ("name", "inp", "which"), REGRESSION_CASES, ids=[f"{w}-{n}" for n, _, w in REGRESSION_CASES]
)
def test_regression_these_failures_still_give_the_generic_message_and_leak_nothing(monkeypatch, name, inp, which):
    # AC6, regression only (passed before the feature; see the comment above)
    broken_calls = None
    if which == "our_own_code_breaks":
        _stub_yahoo_reachable(monkeypatch)
        broken_calls = _break_our_code(monkeypatch)
    else:
        _stub_yahoo_failing(monkeypatch, FAILURES[which])
    content, out, is_error = _run(name, inp)
    assert is_error
    assert out["error"] == GENERIC
    assert SECRET not in content
    for word in ("Traceback", "Error", "Exception", "HTTP", "curl", "<html>"):
        assert word not in content
    if broken_calls is not None:
        assert broken_calls, "the broken function was never reached, so this did not test our own code failing"


@pytest.mark.parametrize(("name", "inp"), PRICE_CALLS, ids=[n for n, _ in PRICE_CALLS])
def test_a_plain_value_error_that_looks_like_no_price_data_is_our_own_bug_not_a_missing_stock(monkeypatch, name, inp):
    # AC6 (an unexpected error in our own code). Only the real "no data" signal may be called "not found", never a
    # ValueError that merely starts with the same words.
    def broken_fetch(symbol, lookback_years=2):
        raise ValueError(f"No price data returned for {symbol}")

    monkeypatch.setattr(tools, "fetch_history", broken_fetch)
    content, out, is_error = _run(name, inp)
    assert is_error
    assert out["error"] == GENERIC
    assert "no stock was found" not in content.lower()


# ---------------------------------------------------------------- AC8: find_company recovers without a restart


# Two real kinds of 503 page: yfinance turns the first into an empty result and raises RuntimeError for the second.
ERROR_PAGES = {
    "service_unavailable_page": "<html>Service Unavailable</html>",
    "will_be_right_back_page": "<html>Will be right back. Our engineers are working on it.</html>",
}


@pytest.mark.parametrize("error_page", ERROR_PAGES.values(), ids=ERROR_PAGES.keys())
def test_a_name_search_answers_again_once_yahoo_recovers_from_a_503_page(monkeypatch, error_page):
    # AC8. One stub, flipped from a 503 HTML page to working. No cache is cleared in between.
    state = _stub_yahoo_flaky(monkeypatch, _Response(503, error_page))
    _, first, first_is_error = _run("find_company", {"query": "Nvidia"})
    assert first_is_error
    assert first["error"] == GENERIC

    state.recovered = True
    _, second, second_is_error = _run("find_company", {"query": "Nvidia"})
    assert not second_is_error
    assert [m["symbol"] for m in second["matches"]] == ["NVDA"]


# ---------------------------------------------------------------- pins on yfinance 0.2.66 (pass today by nature)
# The fix relies on these. If a yfinance upgrade changes one, these fail first and say why.


@pytest.mark.parametrize("exc", OUTAGES, ids=OUTAGE_IDS)
def test_yfinance_download_hides_an_outage_as_an_empty_result(monkeypatch, exc):
    # Why fetch_history cannot tell "down" from "not found" through yf.download.
    _stub_yahoo_down(monkeypatch, exc)
    df = yf.download("NVDA", start="2026-01-01", end="2026-02-01", progress=False, auto_adjust=True)
    assert df.empty


@pytest.mark.parametrize("exc", OUTAGES, ids=OUTAGE_IDS)
def test_yfinance_history_with_raise_errors_raises_the_real_outage_error(monkeypatch, exc):
    _stub_yahoo_down(monkeypatch, exc)
    with pytest.raises(type(exc)):
        yf.Ticker("NVDA").history(period="5d", raise_errors=True)


@pytest.mark.parametrize("exc", OUTAGES, ids=OUTAGE_IDS)
def test_yfinance_hides_an_outage_in_history_without_raise_errors_once_its_info_lookups_are_used_up(monkeypatch, exc):
    from yfinance import base as yf_base

    _stub_yahoo_down(monkeypatch, exc)
    monkeypatch.setattr(yf_base, "_tz_info_fetch_ctr", 2)
    assert yf.Ticker("NVDA").history(period="5d").empty


@pytest.mark.parametrize("exc", OUTAGES, ids=OUTAGE_IDS)
def test_yfinance_lets_an_outage_escape_history_during_its_first_info_lookups_without_raise_errors(monkeypatch, exc):
    # Order-dependent in real use (a process-wide counter), which is why the stubs reset it.
    _stub_yahoo_down(monkeypatch, exc)
    with pytest.raises(type(exc)):
        yf.Ticker("NVDA").history(period="5d")


@pytest.mark.parametrize("exc", OUTAGES, ids=OUTAGE_IDS)
def test_yfinance_search_raises_on_an_outage(monkeypatch, exc):
    _stub_yahoo_down(monkeypatch, exc)
    with pytest.raises(type(exc)):
        yf.Search("nvidia")


def test_yfinance_reports_an_unknown_symbol_as_empty_download_and_a_prices_missing_error(monkeypatch):
    _stub_yahoo_reachable(monkeypatch)
    assert yf.download("ZZZQX", start="2026-01-01", end="2026-02-01", progress=False, auto_adjust=True).empty
    with pytest.raises(YFPricesMissingError):
        yf.Ticker("ZZZQX").history(period="5d", raise_errors=True)


@pytest.mark.parametrize("starting_counter", [0, 2], ids=["info_path_used", "info_path_skipped"])
def test_yfinance_answers_every_unknown_symbol_the_same_whatever_its_global_counter(monkeypatch, starting_counter):
    # The first two failed timezone lookups in a process go through Ticker.info; later ones do not. Both end the same.
    from yfinance import base as yf_base

    _stub_yahoo_reachable(monkeypatch)
    monkeypatch.setattr(yf_base, "_tz_info_fetch_ctr", starting_counter)
    for symbol in ("ZZZQA", "ZZZQB", "ZZZQC", "ZZZQD", "ZZZQE"):
        with pytest.raises(YFPricesMissingError):
            yf.Ticker(symbol).history(period="5d", raise_errors=True)


def test_yfinance_turns_a_429_into_a_rate_limit_error_and_hides_it_from_download(monkeypatch):
    from yfinance.exceptions import YFRateLimitError

    _stub_yahoo_failing(monkeypatch, FAILURES["rate_limited_429"])
    assert yf.download("NVDA", start="2026-01-01", end="2026-02-01", progress=False, auto_adjust=True).empty
    with pytest.raises(YFRateLimitError):
        yf.Ticker("NVDA").history(period="5d", raise_errors=True)


def test_yfinance_hides_a_503_from_download_and_raises_something_that_is_not_a_missing_prices_error(monkeypatch):
    _stub_yahoo_failing(monkeypatch, FAILURES["server_error_503_html"])
    assert yf.download("NVDA", start="2026-01-01", end="2026-02-01", progress=False, auto_adjust=True).empty
    with pytest.raises(Exception) as caught:  # noqa: B017 - pinning only that it is not YFPricesMissingError
        yf.Ticker("NVDA").history(period="5d", raise_errors=True)
    assert not isinstance(caught.value, YFPricesMissingError)


def test_yfinance_search_turns_a_503_html_page_into_an_empty_result_without_raising(monkeypatch):
    _stub_yahoo_flaky(monkeypatch, _Response(503, "<html>Service Unavailable</html>"))
    assert yf.Search("Nvidia", max_results=8).quotes == []


def test_yfinance_keeps_serving_the_cached_503_page_for_the_same_search_after_yahoo_recovers(monkeypatch):
    # Why AC8 is a real bug: yfinance remembers the answer per URL, so the same search keeps failing.
    state = _stub_yahoo_flaky(monkeypatch, _Response(503, "<html>Service Unavailable</html>"))
    assert yf.Search("Nvidia", max_results=8).quotes == []
    state.recovered = True
    assert yf.Search("Nvidia", max_results=8).quotes == []  # still the cached 503 page
    YfData.cache_get.cache_clear()
    assert [q["symbol"] for q in yf.Search("Nvidia", max_results=8).quotes] == ["NVDA"]  # fresh request works


def test_yfinance_search_raises_runtime_error_for_a_will_be_right_back_page_and_keeps_raising_after_recovery(
    monkeypatch,
):
    # Why the "Will be right back" page needs its own AC8 case: yfinance stores the page in its call cache first.
    state = _stub_yahoo_flaky(monkeypatch, _Response(503, ERROR_PAGES["will_be_right_back_page"]))
    with pytest.raises(RuntimeError):
        yf.Search("Nvidia", max_results=8)
    state.recovered = True
    with pytest.raises(RuntimeError):  # still the cached page
        yf.Search("Nvidia", max_results=8)


def test_the_offline_yahoo_stub_serves_a_known_stock_through_the_real_yfinance_parser(monkeypatch):
    # Keeps the stub honest: if this fails, the AC2 tests above are testing the stub, not the app.
    _stub_yahoo_reachable(monkeypatch)
    history = yf.Ticker("NVDA").history(period="2y", raise_errors=True)
    assert len(history) == 520
    assert not yf.download("NVDA", start="2024-01-01", end="2026-12-31", progress=False, auto_adjust=True).empty


# ---------------------------------------------------------------- the error reaches Claude intact


def test_the_outage_message_is_what_claude_is_given_as_the_tool_result(monkeypatch):
    # AC1/AC3 plumbing: stream_chat passes the tool's error through with is_error set.
    from src.api import chat

    _stub_yahoo_down(monkeypatch, ConnectionError(SECRET))
    client = FakeClient([_tool_turn(inp={"symbol": "AAPL"}), _text_turn("The service isn't responding.")])
    list(chat.stream_chat([{"role": "user", "content": "How's Apple?"}], client=client))
    result = client.calls[1]["messages"][-1]["content"][0]
    assert result["is_error"] is True
    assert "try again in a few minutes" in result["content"].lower()
    assert SECRET not in result["content"]
