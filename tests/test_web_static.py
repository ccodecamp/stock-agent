"""Deploy contract: one service serves both the API and the web UI, with no secrets baked in."""

from __future__ import annotations

import re
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from src.api import app as app_module

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def client():
    return TestClient(app_module.app)


def test_root_serves_the_chat_page(client):
    r = client.get("/")
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("text/html")
    assert "Stock Guide" in r.text


def test_static_assets_are_served(client):
    assert client.get("/app.js").status_code == 200
    assert client.get("/style.css").status_code == 200


def test_api_routes_are_not_shadowed_by_static_files(client):
    r = client.get("/api/health")
    assert r.status_code == 200
    assert r.json() == {"status": "ok"}


def test_unknown_api_path_is_a_404_not_the_html_page(client):
    r = client.get("/api/does-not-exist")
    assert r.status_code == 404
    assert "Stock Guide" not in r.text


def test_page_calls_the_api_on_the_same_origin():
    # A hard-coded localhost URL would break every deployed copy of the page.
    html = (ROOT / "web" / "index.html").read_text()
    match = re.search(r'<meta name="api-base" content="([^"]*)"', html)
    assert match is not None
    assert match.group(1) == ""


def test_dockerignore_keeps_secrets_out_of_the_image():
    lines = {line.strip() for line in (ROOT / ".dockerignore").read_text().splitlines()}
    assert ".env" in lines
    assert ".env.*" in lines


def test_dockerfile_never_copies_env_files():
    dockerfile = (ROOT / "Dockerfile").read_text()
    copies = [line for line in dockerfile.splitlines() if line.strip().startswith(("COPY", "ADD"))]
    assert copies, "expected COPY instructions"
    assert not any(".env" in line for line in copies)


def test_manifest_is_served_and_its_icons_exist(client):
    r = client.get("/manifest.webmanifest")
    assert r.status_code == 200
    manifest = r.json()
    assert manifest["display"] == "standalone"
    assert manifest["start_url"] == "/"
    sizes = {icon["sizes"] for icon in manifest["icons"]}
    assert {"192x192", "512x512"} <= sizes
    for icon in manifest["icons"]:
        served = client.get("/" + icon["src"])
        assert served.status_code == 200, icon["src"]
        assert served.content.startswith(b"\x89PNG"), icon["src"]


def test_iphone_home_screen_pieces_are_in_the_page(client):
    html = client.get("/").text
    assert 'rel="manifest"' in html
    assert 'rel="apple-touch-icon" href="icons/icon-180.png"' in html
    assert client.get("/icons/icon-180.png").status_code == 200
    assert "viewport-fit=cover" in html  # without it the safe-area insets are always 0


def test_browser_tab_favicon_is_linked_and_served(client):
    html = client.get("/").text
    for href in ("icons/icon.svg", "icons/icon-192.png"):
        assert 'rel="icon"' in html and f'href="{href}"' in html
        assert client.get(f"/{href}").status_code == 200


def test_service_worker_is_served_from_the_root_so_it_covers_the_whole_app(client):
    r = client.get("/sw.js")
    assert r.status_code == 200
    assert "javascript" in r.headers["content-type"]


def test_service_worker_never_touches_api_calls():
    # Chat answers and prices must always be live, so /api must be skipped before any caching.
    sw = (ROOT / "web" / "sw.js").read_text()
    assert 'startsWith("/api/")' in sw
    assert 'request.method !== "GET"' in sw


POOL = {
    "snapshot": ["How's Nvidia doing?", "How's Toyota doing?", "How's the S&P 500 doing?"],
    "what-if": [
        "If I'd put $100 into Apple a year ago, what would I have now?",
        "If I'd put $100 into Amazon two years ago, what would I have now?",
        "If I'd put $100 into Microsoft a year ago, what would I have now?",
    ],
    "pattern": [
        "Does buying Tesla after a big drop usually work?",
        "Does buying Amazon after a big drop usually work?",
        "Does buying Apple when its price starts climbing usually work?",
    ],
    "trend": [
        "How has Nike done over the last 6 months?",
        "How has Netflix done over the last year?",
        "How has Costco done over the last 2 years?",
    ],
}


def _page_chips() -> list[tuple[str, str]]:
    """(data-type, text) of every chip button in web/index.html."""
    import html as htmllib

    page = (ROOT / "web" / "index.html").read_text()
    chips = []
    for m in re.finditer(r"<button\b([^>]*)>(.*?)</button>", page, re.S):
        attrs = m.group(1)
        if not re.search(r'class="[^"]*\bchip\b', attrs):
            continue
        kind = re.search(r'data-type="([^"]*)"', attrs)
        chips.append((kind.group(1) if kind else "", htmllib.unescape(m.group(2)).strip()))
    return chips


def test_page_holds_the_twelve_question_pool_three_per_type():
    # AC1
    chips = _page_chips()
    assert len(chips) == 12
    for kind, texts in POOL.items():
        assert sorted(t for k, t in chips if k == kind) == sorted(texts)
    assert len({t for _, t in chips}) == 12


@pytest.mark.parametrize("text", [t for texts in POOL.values() for t in texts])
def test_every_pool_question_is_plain_english_and_fits_the_composer(text):
    # AC2: checked on the spec's pool, and the page must contain it (AC1)
    banned = ["rsi", "bollinger", "sma", "macd", "moving average", "overbought", "oversold",
              "should i", "buy now", "sell", "hold"]
    assert not [w for w in banned if w in text.lower()]
    assert len(text) <= 1000
    assert text in {t for _, t in _page_chips()}


def test_chips_on_the_page_obey_the_content_rules():
    # AC2: the texts actually in the page, whatever they are
    banned = ["rsi", "bollinger", "sma", "macd", "moving average", "overbought", "oversold",
              "should i", "buy now", "sell", "hold"]
    chips = _page_chips()
    assert chips
    for _, text in chips:
        assert not [w for w in banned if w in text.lower()], text
        assert len(text) <= 1000
