"""Signal-lane tests: opt-in defaults, Hyperliquid fetch seam, Telegram URLs,
watchlist filtering.

Covers the review findings on the fleet-extensions work:
- the trades lane must go through the SSRF gate + pinned transport (no direct
  client.post), so an unpinned production client fails closed,
- Telegram URLs must not lose the first letter of channels starting with "s",
- no personal defaults (wallet address, trades lane, watchlist, notifications)
  ship enabled,
- watchlist/severity filtering must page over all matches, not just the page.
"""

from __future__ import annotations

import asyncio
import json
from datetime import timedelta

import httpx
import pytest

from conftest import RSS2, outcome

PREFIX = "/api/plugins/hermes-newswire"


def ok(plugin, body=RSS2, **kw):
    return outcome(plugin, body, **kw)


def install_transport(plugin, monkeypatch, handler, *, resolve=None):
    """MockTransport at the _build_async_client seam, deterministic DNS."""
    def build():
        client = httpx.AsyncClient(
            follow_redirects=False,
            trust_env=False,
            timeout=httpx.Timeout(plugin.TOTAL_TIMEOUT, connect=plugin.CONNECT_TIMEOUT),
            headers={"User-Agent": plugin.USER_AGENT, "Accept": "*/*"},
            transport=httpx.MockTransport(handler),
        )
        client._newswire_mock_transport = True
        return client

    monkeypatch.setattr(plugin, "_build_async_client", build)
    if resolve is not None:
        monkeypatch.setattr(plugin, "_resolve_host_sync", lambda host: resolve)


# --- No personal defaults ----------------------------------------------------

def test_settings_defaults_are_opt_in(plugin, client):
    s = client.get(f"{PREFIX}/settings").json()["settings"]
    assert s["hl_address"] == ""
    assert s["ticker_lanes"] == {"news": True, "trades": False}
    assert s["watchlist"] == []
    assert s["notify_on_watch"] is False


# --- Telegram URL normalisation ---------------------------------------------

@pytest.mark.parametrize("url,expect", [
    ("https://t.me/spacex", "https://t.me/s/spacex"),
    ("https://t.me/s/spacex", "https://t.me/s/spacex"),
    ("https://t.me/sss", "https://t.me/s/sss"),
    ("https://t.me/s/SSS/", "https://t.me/s/sss"),
    ("https://telegram.me/berlin", "https://t.me/s/berlin"),
])
def test_telegram_url_normalisation_keeps_channels_starting_with_s(plugin, client, url, expect):
    r = client.post(f"{PREFIX}/sources", json={"url": url, "kind": "telegram"})
    assert r.status_code == 201, r.text
    assert r.json()["source"]["feed_url"] == expect


def test_telegram_url_rejects_lookalike_host(plugin, client):
    r = client.post(f"{PREFIX}/sources",
                    json={"url": "https://evil.example/t.me/s/spacex", "kind": "telegram"})
    assert r.status_code == 400


# --- Hyperliquid goes through the SSRF seam ---------------------------------

@pytest.mark.anyio
async def test_hl_post_blocked_by_ssrf_gate(plugin, monkeypatch):
    """A loopback answer for the API host is refused before any request."""
    calls = []
    install_transport(plugin, monkeypatch,
                      lambda req: (calls.append(req), httpx.Response(200, json={}))[1],
                      resolve=["127.0.0.1"])
    with pytest.raises(plugin.UnsafeURL):
        await plugin._hl_post({"type": "allMids"})
    assert calls == []


@pytest.mark.anyio
async def test_hl_post_uses_the_pinned_client(plugin, monkeypatch):
    seen = {}

    def handler(req):
        seen["method"], seen["url"] = req.method, str(req.url)
        seen["body"] = json.loads(req.content)
        return httpx.Response(200, json={"mid": "123"})

    install_transport(plugin, monkeypatch, handler, resolve=["93.184.216.34"])
    assert await plugin._hl_post({"type": "allMids"}) == {"mid": "123"}
    assert seen["method"] == "POST"
    assert seen["url"] == plugin._HL_INFO
    assert seen["body"] == {"type": "allMids"}


@pytest.mark.anyio
async def test_hl_post_refuses_redirects(plugin, monkeypatch):
    install_transport(plugin, monkeypatch,
                      lambda req: httpx.Response(302, headers={"location": "https://other.example/x"}),
                      resolve=["93.184.216.34"])
    with pytest.raises(RuntimeError, match="redirect"):
        await plugin._hl_post({"type": "allMids"})


# --- Trades lane ------------------------------------------------------------

WALLET_A = "0x" + "ab" * 20
WALLET_B = "0x" + "cd" * 20


def fixture_snapshot(payload, value):
    if payload["type"] == "clearinghouseState":
        return {"marginSummary": {"accountValue": value, "withdrawable": value},
                "assetPositions": [{"position": {"coin": f"FIXTURE-{value}", "szi": "1"}}]}
    if payload["type"] == "spotClearinghouseState":
        return {"balances": [{"coin": "USDC", "total": value}]}
    if payload["type"] == "userFills":
        return [{"coin": f"FIXTURE-{value}"}]
    return []


def assert_empty_snapshot(result):
    assert result["ok"] is False
    assert all(not result.get(field) for field in ("positions", "spot", "fills", "warnings"))
    assert all(result.get(field) is None for field in ("account_value", "total_value", "withdrawable", "spot_value"))


@pytest.mark.parametrize("next_address, fails", [(WALLET_B, False), (WALLET_B, True), ("", False)])
def test_trades_follows_wallet_setting(plugin, client, monkeypatch, next_address, fails):
    calls = []

    async def post(payload):
        user = payload.get("user")
        if user:
            calls.append(user)
        if user == WALLET_B and fails:
            raise RuntimeError("fixture unavailable")
        return fixture_snapshot(payload, "22" if user == WALLET_B else "11")

    monkeypatch.setattr(plugin, "_hl_post", post)
    client.patch(f"{PREFIX}/settings", json={"hl_address": WALLET_A}).raise_for_status()
    assert client.get(f"{PREFIX}/trades").json()["account_value"] == 11
    calls.clear()
    settings = client.patch(f"{PREFIX}/settings", json={"hl_address": next_address}).json()["settings"]
    result = client.get(f"{PREFIX}/trades").json()
    if not next_address or fails:
        assert_empty_snapshot(result)
        assert result["error"] == ("fixture unavailable" if fails else "no_hl_address")
    else:
        assert result["account_value"] == 22
    assert result["address"] == next_address
    assert result["address_revision"] == settings["hl_address_revision"]
    assert calls == ([] if not next_address else [WALLET_B] * (1 if fails else 3))


def test_trades_keeps_expired_fallback_for_same_wallet(plugin, client, monkeypatch):
    fail = False

    async def post(payload):
        if fail:
            raise RuntimeError("fixture unavailable")
        return fixture_snapshot(payload, "11")

    monkeypatch.setattr(plugin, "_hl_post", post)
    saved = client.patch(f"{PREFIX}/settings", json={"hl_address": WALLET_A}).json()["settings"]
    first = client.get(f"{PREFIX}/trades").json()
    case_only = client.patch(f"{PREFIX}/settings", json={"hl_address": "0x" + "AB" * 20}).json()["settings"]
    assert case_only["hl_address_revision"] == saved["hl_address_revision"]
    fail = True
    assert client.get(f"{PREFIX}/trades").json() == first
    plugin.datetime.instant += timedelta(hours=2)
    stale = client.get(f"{PREFIX}/trades").json()
    assert stale == {**first, "ok": False, "error": "fixture unavailable"}


@pytest.mark.anyio
@pytest.mark.parametrize("changes", [(WALLET_B,), ("",), (WALLET_B, WALLET_A)])
@pytest.mark.parametrize("late_failure", [False, True])
async def test_trades_discards_in_flight_results_after_wallet_change(plugin, monkeypatch, changes, late_failure):
    def select(address):
        return plugin.patch_settings({"hl_address": address})["settings"]

    started, release = asyncio.Event(), asyncio.Event()
    first = True

    async def post(payload):
        nonlocal first
        if payload["type"] == "clearinghouseState" and first:
            first = False
            started.set()
            await release.wait()
            if late_failure:
                raise RuntimeError("old fixture unavailable")
            return fixture_snapshot(payload, "11")
        return fixture_snapshot(payload, "22")

    monkeypatch.setattr(plugin, "_hl_post", post)
    initial = select(WALLET_A)
    pending = asyncio.create_task(plugin.trades_lane())
    try:
        await asyncio.wait_for(started.wait(), 2)
        for address in changes:
            current = select(address)
        fresh = await plugin.trades_lane()
    finally:
        release.set()
        late = await asyncio.wait_for(pending, 2)

    assert_empty_snapshot(late)
    assert late["error"] == "hl_address_changed"
    assert late["address_revision"] == initial["hl_address_revision"]
    assert fresh["address_revision"] == current["hl_address_revision"]
    if changes[-1]:
        assert fresh["account_value"] == 22
    else:
        assert_empty_snapshot(fresh)
    assert await plugin.trades_lane() == fresh


def test_trades_lane_idle_without_address(plugin, client, monkeypatch):
    """No address configured: no Hyperliquid request, an explicit error."""
    calls = []
    install_transport(plugin, monkeypatch,
                      lambda req: (calls.append(req), httpx.Response(200, json={}))[1],
                      resolve=["93.184.216.34"])
    r = client.get(f"{PREFIX}/trades").json()
    assert r["ok"] is False and r["error"] == "no_hl_address"
    assert calls == []


def test_trades_lane_warns_on_partial_failure(plugin, client, monkeypatch):
    addr = "0x" + "ab" * 20
    client.patch(f"{PREFIX}/settings", json={"hl_address": addr})

    def handler(req):
        payload = json.loads(req.content)
        kind = payload.get("type")
        if kind == "clearinghouseState":
            return httpx.Response(200, json={
                "assetPositions": [{"position": {"coin": "BTC", "szi": "0.5", "entryPx": "100",
                                                  "unrealizedPnl": "5", "positionValue": "60"}}],
                "marginSummary": {"accountValue": "60", "withdrawable": "20"},
            })
        if kind == "perpDexs":
            return httpx.Response(500, json={"error": "boom"})
        return httpx.Response(200, json=[])

    install_transport(plugin, monkeypatch, handler, resolve=["93.184.216.34"])
    r = client.get(f"{PREFIX}/trades").json()
    assert r["ok"] is True
    assert r["positions"] and r["positions"][0]["coin"] == "BTC"
    assert any("perpDexs" in w for w in r["warnings"])


# --- Watchlist filter paging -------------------------------------------------

def test_watch_filter_pages_over_all_matches(plugin, client, fake_fetch):
    titles = ["HYPE pumps", "Market news", "ETH rises", "More ETH", "HYPE falls"]
    body = b"<rss version='2.0'><channel>" + b"".join(
        b"<item><title>%s</title><link>https://example.com/n%d</link></item>" % (t.encode(), i)
        for i, t in enumerate(titles)
    ) + b"</channel></rss>"
    fake_fetch({"https://example.com/feed.xml": lambda h: ok(plugin, body)})
    client.post(f"{PREFIX}/sources", json={"url": "https://example.com/feed.xml"})
    client.patch(f"{PREFIX}/settings", json={"watchlist": ["HYPE", "ETH"]})

    r = client.get(f"{PREFIX}/articles?watch=1&limit=1").json()
    assert r["total"] == 4
    assert len(r["items"]) == 1
    r2 = client.get(f"{PREFIX}/articles?watch=1&limit=2&offset=2").json()
    assert r2["total"] == 4
    assert len(r2["items"]) == 2
    assert [i["title"] for i in r2["items"]].count("Market news") == 0


# --- Spot valuation (pair name is the mids key; base token comes from tokens) ---

@pytest.mark.anyio
async def test_hl_spot_prices_use_pair_name_and_base_token(plugin, monkeypatch):
    def handler(req):
        payload = json.loads(req.content)
        if payload["type"] == "spotMeta":
            return httpx.Response(200, json={
                "tokens": [
                    {"name": "USDC", "index": 0},
                    {"name": "PURR", "index": 1},
                    {"name": "HYPE", "index": 150},
                ],
                "universe": [
                    {"name": "@1", "tokens": [150, 0], "index": 1},
                    {"name": "PURR/USDC", "tokens": [1, 0], "index": 2},
                    {"name": "@2", "tokens": [1, 2], "index": 3},
                ],
            })
        return httpx.Response(200, json={"@1": "25.5", "PURR/USDC": "0.2"})

    install_transport(plugin, monkeypatch, handler, resolve=["93.184.216.34"])
    prices = await plugin._hl_spot_prices()
    assert prices == {"HYPE": 25.5, "PURR": 0.2}


def test_telegram_sources_default_to_a_polite_refresh_interval(plugin, client):
    r = client.post(f"{PREFIX}/sources", json={"url": "https://t.me/somechannel", "kind": "telegram"})
    assert r.status_code == 201, r.text
    assert r.json()["source"]["refresh_interval"] == 900
