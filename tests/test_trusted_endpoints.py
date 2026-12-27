"""Trusted-endpoint allowlist tests: opt-in exact host:port exemptions from the
public-IP SSRF policy, for self-hosted feed generators (e.g. RSSHub on localhost).

Scoping contract:
- exact host:port match only (no wildcards); a portless entry matches only the
  scheme's default port; invalid ports are rejected, not defaulted,
- the allowlist only applies to the URL the user configured — a redirect or a
  <link> candidate from an untrusted fetch never inherits trust,
- trusted hosts must resolve to loopback/private addresses only (link-local /
  cloud metadata stay blocked),
- missing/empty file = policy unchanged (blocked),
- scheme allowlist still enforced, literal IPs work the same as hostnames.
"""

from __future__ import annotations

import httpx
import pytest

from conftest import RSS2, load_plugin


@pytest.fixture
def np(plugin):
    return plugin


def _allow(np, monkeypatch, tmp_path, lines):
    f = tmp_path / "trusted_endpoints.txt"
    f.write_text("\n".join(lines) + "\n", encoding="utf-8")
    monkeypatch.setattr(np, "_TRUSTED_ENDPOINTS_FILE", f)


def _resolve_localhost(np, monkeypatch):
    monkeypatch.setattr(np, "_resolve_host_sync", lambda host: ["127.0.0.1", "::1"])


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


# --- The allowlist itself ----------------------------------------------------

def test_trusted_exact_host_port_allowed_when_opted_in(np, monkeypatch, tmp_path):
    _allow(np, monkeypatch, tmp_path, ["localhost:1200"])
    _resolve_localhost(np, monkeypatch)
    ips = np._resolve_validated_ips("http://localhost:1200/twitter/user/x", trusted=True)
    assert set(ips) == {"127.0.0.1", "::1"}


def test_trust_requires_the_explicit_flag(np, monkeypatch, tmp_path):
    """Allowlisted or not, the flag is what grants trust — default deny."""
    _allow(np, monkeypatch, tmp_path, ["localhost:1200"])
    _resolve_localhost(np, monkeypatch)
    with pytest.raises(np.UnsafeURL):
        np._resolve_validated_ips("http://localhost:1200/feed")


def test_other_port_on_same_host_still_blocked(np, monkeypatch, tmp_path):
    _allow(np, monkeypatch, tmp_path, ["localhost:1200"])
    _resolve_localhost(np, monkeypatch)
    with pytest.raises(np.UnsafeURL):
        np._resolve_validated_ips("http://localhost:9200/probe", trusted=True)


def test_other_host_with_same_port_still_blocked(np, monkeypatch, tmp_path):
    _allow(np, monkeypatch, tmp_path, ["localhost:1200"])
    with pytest.raises(np.UnsafeURL):
        np._resolve_validated_ips("http://127.0.0.1:1200/probe", trusted=True)


def test_missing_file_keeps_upstream_behavior(np, monkeypatch, tmp_path):
    monkeypatch.setattr(np, "_TRUSTED_ENDPOINTS_FILE", tmp_path / "does-not-exist.txt")
    _resolve_localhost(np, monkeypatch)
    with pytest.raises(np.UnsafeURL):
        np._resolve_validated_ips("http://localhost:1200/feed", trusted=True)


def test_empty_or_comment_only_file_keeps_upstream_behavior(np, monkeypatch, tmp_path):
    _allow(np, monkeypatch, tmp_path, ["# just a comment", ""])
    _resolve_localhost(np, monkeypatch)
    with pytest.raises(np.UnsafeURL):
        np._resolve_validated_ips("http://localhost:1200/feed", trusted=True)


def test_scheme_allowlist_still_enforced_for_trusted(np, monkeypatch, tmp_path):
    _allow(np, monkeypatch, tmp_path, ["localhost:1200"])
    with pytest.raises(np.UnsafeURL):
        np._resolve_validated_ips("ftp://localhost:1200/feed", trusted=True)


def test_literal_ip_trusted_host(np, monkeypatch, tmp_path):
    _allow(np, monkeypatch, tmp_path, ["127.0.0.1:1200"])
    ips = np._resolve_validated_ips("http://127.0.0.1:1200/feed", trusted=True)
    assert ips == ["127.0.0.1"]


def test_public_host_behavior_unchanged(np, monkeypatch, tmp_path):
    _allow(np, monkeypatch, tmp_path, ["localhost:1200"])
    monkeypatch.setattr(np, "_resolve_host_sync", lambda host: ["93.184.216.34"])
    ips = np._resolve_validated_ips("http://example.com/rss.xml", trusted=True)
    assert ips == ["93.184.216.34"]


def test_default_https_port_matching(np, monkeypatch, tmp_path):
    _allow(np, monkeypatch, tmp_path, ["feedhost.local"])
    monkeypatch.setattr(np, "_resolve_host_sync", lambda host: ["192.168.1.10"])
    ips = np._resolve_validated_ips("https://feedhost.local/rss.xml", trusted=True)
    assert ips == ["192.168.1.10"]


def test_portless_entry_does_not_match_a_non_default_port(np, monkeypatch, tmp_path):
    _allow(np, monkeypatch, tmp_path, ["feedhost.local"])
    monkeypatch.setattr(np, "_resolve_host_sync", lambda host: ["192.168.1.10"])
    with pytest.raises(np.UnsafeURL):
        np._resolve_validated_ips("http://feedhost.local:8080/rss.xml", trusted=True)


def test_invalid_port_is_rejected_not_defaulted(np, monkeypatch, tmp_path):
    _allow(np, monkeypatch, tmp_path, ["localhost"])
    _resolve_localhost(np, monkeypatch)
    with pytest.raises(np.UnsafeURL):
        np._resolve_validated_ips("http://localhost:99999/feed", trusted=True)


def test_ipv6_bracket_form(np, monkeypatch, tmp_path):
    _allow(np, monkeypatch, tmp_path, ["[::1]:1200"])
    ips = np._resolve_validated_ips("http://[::1]:1200/feed", trusted=True)
    assert ips == ["::1"]


def test_unbracketed_ipv6_line_is_ignored(np, monkeypatch, tmp_path):
    _allow(np, monkeypatch, tmp_path, ["::1:1200"])
    with pytest.raises(np.UnsafeURL):
        np._resolve_validated_ips("http://[::1]:1200/feed", trusted=True)


def test_trusted_host_resolving_to_metadata_is_rejected(np, monkeypatch, tmp_path):
    _allow(np, monkeypatch, tmp_path, ["rsshub.lan:80"])
    monkeypatch.setattr(np, "_resolve_host_sync", lambda host: ["169.254.169.254"])
    with pytest.raises(np.UnsafeURL, match="non-local"):
        np._resolve_validated_ips("http://rsshub.lan/feed", trusted=True)


def test_trusted_host_with_mixed_public_and_local_answers_is_rejected(np, monkeypatch, tmp_path):
    _allow(np, monkeypatch, tmp_path, ["rsshub.lan:80"])
    monkeypatch.setattr(np, "_resolve_host_sync", lambda host: ["127.0.0.1", "93.184.216.34"])
    with pytest.raises(np.UnsafeURL, match="non-local"):
        np._resolve_validated_ips("http://rsshub.lan/feed", trusted=True)


# --- Trust does not travel: redirects and discovery candidates --------------

@pytest.mark.anyio
async def test_fetch_of_allowlisted_url_with_trust_works(np, monkeypatch, tmp_path):
    _allow(np, monkeypatch, tmp_path, ["localhost:1200"])
    install_transport(np, monkeypatch,
                      lambda req: httpx.Response(200, content=RSS2, headers={"content-type": "application/rss+xml"}),
                      resolve=["127.0.0.1"])
    out = await np._http_fetch("http://localhost:1200/feed.xml", trusted=True)
    assert out.status == 200 and out.body == RSS2


@pytest.mark.anyio
async def test_redirect_from_untrusted_url_into_trusted_endpoint_is_refused(np, monkeypatch, tmp_path):
    """An untrusted internet feed must not be able to bounce the fetcher into a
    trusted local service: trust only covers the URL the user configured."""
    _allow(np, monkeypatch, tmp_path, ["localhost:1200"])

    def handler(req):
        if req.url.host == "example.com":
            return httpx.Response(302, headers={"location": "http://localhost:1200/admin/anything"})
        return httpx.Response(200, content=RSS2)

    install_transport(np, monkeypatch, handler,
                      resolve=None)
    monkeypatch.setattr(np, "_resolve_host_sync",
                        lambda host: ["127.0.0.1"] if "localhost" in host else ["93.184.216.34"])
    with pytest.raises(np.UnsafeURL, match="non-public"):
        await np._http_fetch("https://example.com/feed.xml")


@pytest.mark.anyio
async def test_discovery_candidates_do_not_inherit_trust_from_untrusted_page(np, monkeypatch, tmp_path):
    """A <link> found in an untrusted page is fetched without trust, even when
    the candidate itself is on an allowlisted host:port."""
    _allow(np, monkeypatch, tmp_path, ["localhost:1200"])
    calls = []

    async def fake_fetch(url, **kwargs):
        calls.append((url, kwargs.get("trusted", False)))
        return np.FetchOutcome(
            status=200,
            headers={"content-type": "text/html"},
            body=b'<html><head><link rel="alternate" type="application/rss+xml" href="http://localhost:1200/feed.xml"></head></html>',
            url=url,
        )

    monkeypatch.setattr(np, "_http_fetch", fake_fetch)
    await np._discover_url("https://example.com/")
    assert calls, "expected at least the page fetch"
    assert all(trusted is False for _, trusted in calls), calls


@pytest.mark.anyio
async def test_discovery_from_trusted_page_passes_trust_only_to_allowlisted_candidates(np, monkeypatch, tmp_path):
    _allow(np, monkeypatch, tmp_path, ["localhost:1200"])
    calls = []

    async def fake_fetch(url, **kwargs):
        calls.append((url, bool(kwargs.get("trusted", False))))
        return np.FetchOutcome(
            status=200,
            headers={"content-type": "text/html"},
            body=(b'<html><head>'
                  b'<link rel="alternate" type="application/rss+xml" href="http://localhost:1200/feed.xml">'
                  b'<link rel="alternate" type="application/rss+xml" href="http://evil.example/feed.xml">'
                  b'</head></html>'),
            url=url,
        )

    monkeypatch.setattr(np, "_http_fetch", fake_fetch)
    await np._discover_url("http://localhost:1200/")
    assert calls[0] == ("http://localhost:1200/", True)
    assert len(calls) >= 2
