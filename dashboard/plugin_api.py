# ruff: noqa: BLE001, PLW1510, S110
"""Hermes Newswire plugin backend — RSS/Atom/JSON Feed engine.

Mounted at ``/api/plugins/hermes-newswire/`` by the Hermes dashboard plugin
system (``dashboard/manifest.json`` declares ``api=plugin_api.py``; the plugin
must be listed in ``plugins.enabled`` in config.yaml before the serve process
imports it — GHSA-mcfc-hp25-cjv7).

Design (M2 backend, Kanban t_e0c80073):

* Feed parsing ported from the proven stdlib parser in the ``rss-feeds`` skill
  (``research/rss-feeds/scripts/feed.py``): RSS 2.0 / RSS 1.0 RDF / Atom /
  JSON Feed, plus HTML discovery via ``<link rel=alternate>`` and common paths.
* SQLite storage under ``<SHARED_HOME>/state/newswire/newswire.db`` (WAL),
  where SHARED_HOME is the DEFAULT/shared Hermes home (``get_default_hermes_root()``)
  — the fleet board's store is shared across profiles, not profile-local.
* All fetches go through one seam — ``_http_fetch`` — which enforces the SSRF
  policy (http/https only, DNS-resolved IP allow-listing per hop, redirect
  target validation BEFORE following, ≤3 redirects, 5s connect / 15s total,
  5 MB body cap). Connections are PINNED to the validated addresses
  (``_PinnedIPBackend``): the resolution the gate approved is the one dialed,
  with no second DNS lookup between validation and the socket — DNS
  rebinding/TOCTOU has no window. TLS SNI + certificate verification and the
  HTTP Host header keep the original hostname.
* Conditional GETs: per-source ``etag`` / ``last_modified`` persisted and sent
  as ``If-None-Match`` / ``If-Modified-Since``; 304 is a success (timestamps
  updated, no reparse).
* Dedup order per article: feed GUID → canonical URL → normalized URL →
  normalized title (within source) → content hash (global unique index).
* Background refresher rides a router-level lifespan (FastAPI merges router
  lifespans into the app's custom lifespan; router ``on_startup`` would never
  fire because the dashboard app defines its own lifespan).
* HTML is stripped from every stored title/summary/author — the renderer never
  renders feed HTML.
* No secrets, no telemetry, no LLM calls.

Routes (all under /api/plugins/hermes-newswire/):
    GET    /health
    GET    /state                      settings + counts
    GET    /sources
    POST   /sources                    add (with feed discovery), fetch first page
    PATCH  /sources/{id}
    DELETE /sources/{id}
    POST   /sources/{id}/refresh
    GET    /articles                   ?limit&offset&source_id&unread&include_summary
    POST   /articles/{id}/read         body {"read": true|false}
    POST   /articles/read-all          body {"source_id":?}
    GET    /settings
    PATCH  /settings
    POST   /refresh-all
    GET    /opml/export
    GET    /opml/export.json             JSON twin {"xml": "..."} for ctx.rest
    POST   /opml/import                body {"xml": "<opml…>"} or raw OPML text
    POST   /discover                   body {"url": "https://site.example/"}
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import html as html_mod
import ipaddress
import json
import logging
import re
import socket
import sqlite3
import threading
import time
import xml.etree.ElementTree as ET
from contextlib import asynccontextmanager, contextmanager, suppress
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any, Iterator
from urllib.parse import urljoin, urlsplit, urlunsplit, parse_qsl, urlencode

from fastapi import APIRouter, Body, HTTPException, Query
from fastapi.responses import Response

try:  # available in-gateway; tests get it via the hermes-agent venv
    from hermes_constants import get_hermes_home, get_default_hermes_root
except Exception:  # pragma: no cover - defensive fallback
    import os

    def get_hermes_home() -> Path:  # type: ignore[misc]
        return Path(os.environ.get("HERMES_HOME") or Path.home() / ".hermes")

    def get_default_hermes_root() -> Path:  # type: ignore[misc]
        env = os.environ.get("HERMES_HOME", "").strip()
        native = Path.home() / ".hermes"
        if not env:
            return native
        env_path = Path(env)
        try:
            env_path.resolve().relative_to(native.resolve())
            return native
        except ValueError:
            return env_path.parent.parent if env_path.parent.name == "profiles" else env_path


def _shared_home() -> Path:
    """The DEFAULT/shared Hermes home that owns ``state/``, ``kanban.db`` and ``profiles/``.

    ``get_hermes_home()`` is profile-aware: Hermes exports ``HERMES_HOME=<root>/profiles/<p>``
    for agent/cron sessions, so it would point the newswire store at an empty profile-local
    directory. The newswire DB and settings are shared state, not per-profile.
    ``get_default_hermes_root()`` (hermes_constants) collapses ``<root>/profiles/<p>`` back
    to ``<root>`` and keeps the default home as itself, so the default home and every
    profile land on the same store. Existing profile-local databases are left where they
    are (no automatic migration).
    """
    return Path(get_default_hermes_root())

PLUGIN_VERSION = "0.1.0"
USER_AGENT = f"hermes-newswire/{PLUGIN_VERSION} (+https://github.com/NousResearch/hermes-agent)"
logger = logging.getLogger("hermes.plugins.newswire")

# ---------------------------------------------------------------------------
# Tunables / policy constants
# ---------------------------------------------------------------------------
DEFAULT_REFRESH_INTERVAL = 300          # seconds; per-source override supported
REFRESHER_GRANULARITY = 15              # background loop tick
MAX_REDIRECTS = 3
# Favicon proxy (GET /icon.json): tiny by design — an icon is not a feed.
# Renderer <img> fetches bypass the pinned transport entirely (the SDK exposes
# no raw-bytes door), so icons are fetched HERE through the same SSRF gate +
# validated-IP pinning as feeds, then handed to the renderer as a data URL.
ICON_MAX_BODY_BYTES = 64 * 1024
ICON_ALLOWED_CONTENT_TYPES = (
    "image/png", "image/jpeg", "image/webp", "image/gif",
    "image/x-icon", "image/vnd.microsoft.icon", "image/svg+xml",
)
ICON_CACHE_TTL_SECONDS = 24 * 3600
ICON_NEGATIVE_TTL_SECONDS = 2 * 60  # failed icon fetches retry sooner
CONNECT_TIMEOUT = 5.0
TOTAL_TIMEOUT = 15.0
MAX_BODY_BYTES = 5 * 1024 * 1024        # 5 MB
SUMMARY_MAX_CHARS = 2000
MAX_DISCOVERY_PROBES = 10
# Hard ceiling on new article rows a single refresh may insert, however large
# the feed document is: one accidental giant backfill (or a hostile feed)
# cannot burst-write the DB or flood the ticker beyond retention's reach.
# Entries past the cap are skipped THIS refresh (feeds list newest-first as a
# rule, so the cap drops the oldest tail); the next refresh picks up more.
MAX_ARTICLES_PER_REFRESH = 100

ALLOWED_SCHEMES = {"http", "https"}
_CGNAT = ipaddress.ip_network("100.64.0.0/10")

DEFAULT_SETTINGS: dict[str, Any] = {
    "refresh_interval": DEFAULT_REFRESH_INTERVAL,
    "max_article_age_hours": 168,       # 0 = keep forever
    "max_headlines": 500,               # 0 = keep everything
    "ticker_enabled": True,
    "ticker_speed": "normal",           # slow | normal | fast
    "ticker_font_size": 11,             # px, 9-20 — readability knob (Tony)
    "ticker_grouping": "newest",        # newest | source | unread_first
    "pause_on_hover": True,
    "show_source": True,
    "relative_time": True,
    "open_article_behavior": "internal",   # internal (preview pane) | external (OS browser)
    "only_unread": False,
    # --- Signal lanes: news on; the Hyperliquid trades lane is opt-in ---
    # No wallet address, watchlist or notifications are pre-set: the trades
    # lane stays idle until the user enters their own address and flips it on.
    "ticker_lanes": {"news": True, "trades": False},
    "hl_address": "",
    "hl_poll_interval": 60,
    "watchlist": [],
    "notify_on_watch": False,
    "pins_enabled": True,
}
_TICKER_SPEEDS = {"slow", "normal", "fast"}

# ---------------------------------------------------------------------------
# Feed parsing (ported from research/rss-feeds skill feed.py)
# ---------------------------------------------------------------------------
NS = {
    "atom": "http://www.w3.org/2005/Atom",
    "dc": "http://purl.org/dc/elements/1.1/",
    "content": "http://purl.org/rss/1.0/modules/content/",
    "media": "http://search.yahoo.com/mrss/",
}
RSS1_NS = "http://purl.org/rss/1.0/"
FEED_TYPES = ("application/rss+xml", "application/atom+xml", "application/feed+json", "application/json")
COMMON_FEED_PATHS = (
    "/feed", "/feed.xml", "/rss", "/rss.xml", "/atom.xml",
    "/index.xml", "/feed.json", "/blog/feed", "/blog/rss.xml",
)

_TAG_RE = re.compile(r"<[^>]+>")
_WS_RE = re.compile(r"\s+")
_LINK_TAG_RE = re.compile(r"<link\b[^>]*>", re.I)
_ATTR_RES = {
    "type": re.compile(r"""type\s*=\s*["']([^"']+)["']""", re.I),
    "href": re.compile(r"""href\s*=\s*["']([^"']+)["']""", re.I),
    "rel": re.compile(r"""rel\s*=\s*["']([^"']+)["']""", re.I),
}


def strip_html(text: str | None) -> str:
    """Unescape entities FIRST, then strip all tags, then collapse whitespace.

    Order matters: unescaping after stripping lets hex/named-escaped tags
    (``&#x3C;script&#x3E;``) survive as literal ``<script>`` text. Unescape-then-
    strip guarantees no tag-like sequence remains — the renderer only ever sees
    plain text.
    """
    if not text:
        return ""
    return _WS_RE.sub(" ", _TAG_RE.sub(" ", html_mod.unescape(text))).strip()


def parse_date(value: str | None) -> str | None:
    """Normalise RFC 822 (RSS) and ISO 8601 (Atom/JSON Feed) dates to UTC ISO."""
    if not value:
        return None
    value = value.strip()
    try:
        dt = parsedate_to_datetime(value)
    except (TypeError, ValueError):
        try:
            dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).isoformat()


def _text(el: ET.Element, *paths: str) -> str | None:
    for p in paths:
        found = el.find(p, NS)
        if found is not None and (found.text or "").strip():
            return found.text
    return None


def _atom_link(entry: ET.Element) -> str | None:
    alternate = None
    for link in entry.findall("atom:link", NS) + entry.findall("link"):
        href = link.get("href")
        if not href:
            continue
        rel = link.get("rel", "alternate")
        if rel == "alternate":
            return href
        alternate = alternate or href
    return alternate


def parse_xml_feed(data: bytes) -> dict[str, Any]:
    root = ET.fromstring(data)
    tag = root.tag.rsplit("}", 1)[-1].lower()
    if tag == "feed":  # Atom
        entries = []
        for e in root.findall("atom:entry", NS):
            entries.append({
                "title": strip_html(_text(e, "atom:title")),
                "link": _atom_link(e),
                "guid": _text(e, "atom:id") or None,
                "published": parse_date(_text(e, "atom:published", "atom:updated")),
                "author": strip_html(_text(e, "atom:author/atom:name", "dc:creator")),
                "summary": strip_html(_text(e, "atom:summary", "atom:content"))[:SUMMARY_MAX_CHARS],
            })
        return {"format": "atom", "title": strip_html(_text(root, "atom:title")), "entries": entries}
    channel = root.find("channel") if tag == "rss" else root.find(f"{{{RSS1_NS}}}channel")
    if channel is None:
        channel = root  # RDF without a channel element: fall back to the root
    entries = []
    items = channel.iter("item") if tag == "rss" else root.iter(f"{{{RSS1_NS}}}item")
    for item in items:
        entries.append({
            "title": strip_html(_text(item, "title", f"{{{RSS1_NS}}}title")),
            "link": (_text(item, "link", f"{{{RSS1_NS}}}link") or "").strip() or None,
            "guid": (_text(item, "guid") or None),
            "published": parse_date(_text(item, "pubDate", "dc:date")),
            "author": strip_html(_text(item, "dc:creator", "author")),
            "summary": strip_html(
                _text(item, "content:encoded", "description", f"{{{RSS1_NS}}}description")
            )[:SUMMARY_MAX_CHARS],
        })
    return {
        "format": "rss",
        "title": strip_html(_text(channel, "title", f"{{{RSS1_NS}}}title")),
        "entries": entries,
    }


def parse_json_feed(data: bytes) -> dict[str, Any]:
    doc = json.loads(data)
    entries = []
    for item in doc.get("items", []):
        authors = item.get("authors") or ([item["author"]] if item.get("author") else [])
        entries.append({
            "title": strip_html(item.get("title")),
            "link": item.get("url") or item.get("external_url"),
            "guid": item.get("id") or None,
            "published": parse_date(item.get("date_published") or item.get("date_modified")),
            "author": ", ".join(a.get("name", "") for a in authors if isinstance(a, dict)) or None,
            "summary": strip_html(
                item.get("summary") or item.get("content_text") or item.get("content_html")
            )[:SUMMARY_MAX_CHARS],
        })
    return {"format": "jsonfeed", "title": strip_html(doc.get("title")), "entries": entries}


def parse_feed(data: bytes, content_type: str = "") -> dict[str, Any]:
    head = data.lstrip()[:1]
    if head == b"{" or "json" in content_type.lower():
        return parse_json_feed(data)
    return parse_xml_feed(data)


def looks_like_feed(data: bytes, content_type: str = "") -> bool:
    head = data.lstrip()[:300].lower()
    if head.startswith(b"{") and b"items" in data[:2000]:
        return True
    return b"<rss" in head or b"<feed" in head or b"<rdf" in head


def discover_in_html(page_url: str, page_html: bytes | str) -> list[str]:
    """Candidate feed URLs for a page: <link rel=alternate> first, then common paths."""
    text = page_html.decode("utf-8", "replace") if isinstance(page_html, bytes) else page_html
    found: list[str] = []
    for m in _LINK_TAG_RE.finditer(text):
        tag = m.group(0)
        type_m = _ATTR_RES["type"].search(tag)
        href_m = _ATTR_RES["href"].search(tag)
        rel_m = _ATTR_RES["rel"].search(tag)
        if not href_m or not type_m or type_m.group(1).lower() not in FEED_TYPES:
            continue
        if rel_m and "alternate" not in rel_m.group(1).lower():
            continue
        url = urljoin(page_url, html_mod.unescape(href_m.group(1)))
        if url not in found:
            found.append(url)
    if found:
        return found
    parsed = urlsplit(page_url)
    base = f"{parsed.scheme}://{parsed.netloc}"
    return [base + p for p in COMMON_FEED_PATHS]


# ---------------------------------------------------------------------------
# URL normalisation + dedup keys
# ---------------------------------------------------------------------------
_UTM_RE = re.compile(r"^utm_")


def canonical_url(feed_url: str, link: str | None) -> str | None:
    """Absolute URL for an item link, fragment stripped. None if no link."""
    if not link or not link.strip():
        return None
    return urljoin(feed_url, link.strip()).split("#", 1)[0] or None


def normalize_url(url: str | None) -> str | None:
    """Lowercase scheme/host, drop default ports, drop utm_* + empty query."""
    if not url:
        return None
    try:
        parts = urlsplit(url)
    except ValueError:
        return url
    host = (parts.hostname or "").lower()
    port = parts.port
    netloc = host
    if port and not ((parts.scheme == "http" and port == 80) or (parts.scheme == "https" and port == 443)):
        netloc = f"{host}:{port}"
    if parts.username:
        netloc = f"{parts.username}@{netloc}"
    query = urlencode([(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True)
                       if not _UTM_RE.match(k.lower())])
    return urlunsplit((parts.scheme.lower(), netloc, parts.path or "/", query, ""))


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", "replace")).hexdigest()


def content_hash(title: str, summary: str, fallback: str) -> str:
    basis = f"{(title or '').strip().lower()}\x00{(summary or '')[:500].strip().lower()}"
    if not basis.strip("\x00"):
        basis = fallback
    return _sha256(basis)


# ---------------------------------------------------------------------------
# SSRF policy
# ---------------------------------------------------------------------------
class UnsafeURL(Exception):
    """Raised when a URL (or redirect target) violates the SSRF policy."""


def _resolve_host_sync(host: str) -> list[str]:
    """Resolve a hostname to IP strings. Module seam: tests monkeypatch this."""
    try:
        infos = socket.getaddrinfo(host, None)
    except socket.gaierror:
        return []
    seen: list[str] = []
    for info in infos:
        ip = info[4][0]
        if ip not in seen:
            seen.append(ip)
    return seen


def _ip_is_blocked(ip_text: str) -> bool:
    try:
        ip = ipaddress.ip_address(ip_text)
    except ValueError:
        return True
    if (ip.is_loopback or ip.is_private or ip.is_link_local or ip.is_reserved
            or ip.is_multicast or ip.is_unspecified):
        return True
    if ip.version == 4 and ip in _CGNAT:  # 100.64/10 CGNAT (explicit; is_private coverage varies)
        return True
    return False


# ---------------------------------------------------------------------------
# Opt-in trusted endpoints (self-hosted feed generators)
# ---------------------------------------------------------------------------
# The SSRF policy requires every source URL to resolve to public addresses
# only, which locks out feed generators running next to Hermes (RSSHub,
# FreshRSS, miniflux, a cron-written static feed). A user can opt individual
# local services back in with an exact host:port allowlist kept beside the
# plugin's state:
#     ~/.hermes/state/newswire/trusted_endpoints.txt
# One entry per line, e.g. "localhost:1200" or "[::1]:1200"; '#' starts a
# comment; exact match only, no wildcards. A portless entry matches only the
# scheme's default port (443 https / 80 http). Missing or empty file leaves
# the policy unchanged.
#
# A configured feed, OPML entry, or discovery URL must start out allowlisted
# to enable the exception. Each redirect or discovery target must separately
# match the allowlist; proxied icon fetches never use the exception. Trusted
# endpoints may still only resolve to loopback or private addresses — never
# link-local/cloud-metadata, multicast, reserved or unspecified.
_TRUSTED_ENDPOINTS_FILE: Path | None = None  # test seam; None -> default path
_TRUSTED_LOCAL_NETS = (
    ipaddress.ip_network("127.0.0.0/8"),
    ipaddress.ip_network("10.0.0.0/8"),
    ipaddress.ip_network("172.16.0.0/12"),
    ipaddress.ip_network("192.168.0.0/16"),
    ipaddress.ip_network("::1/128"),
    ipaddress.ip_network("fc00::/7"),
)


def _trusted_endpoints_path() -> Path:
    if _TRUSTED_ENDPOINTS_FILE is not None:
        return _TRUSTED_ENDPOINTS_FILE
    # Alongside the shared newswire DB (see _shared_home), so a profile
    # session sees the same allowlist the default session does.
    return _shared_home() / "state" / "newswire" / "trusted_endpoints.txt"


def _parse_trusted_line(raw: str) -> tuple[str, int | None] | None:
    """Parse one allowlist line into (host, port|None); None = unusable line."""
    line = raw.split("#", 1)[0].strip().lower()
    if not line:
        return None
    if line.startswith("["):                # bracketed IPv6, optional :port
        end = line.find("]")
        if end < 0:
            return None
        host, rest = line[1:end], line[end + 1:]
        if rest == "":
            port_text = ""
        elif rest.startswith(":"):
            port_text = rest[1:]
        else:
            return None
    else:
        host, sep, port_text = line.rpartition(":")
        if not sep:
            host, port_text = line, ""
        elif ":" in host:                   # bare IPv6 is ambiguous: use [ ]
            return None
    if not host:
        return None
    if port_text == "":
        return host, None
    if not port_text.isdigit():
        return None
    port = int(port_text)
    if not 1 <= port <= 65535:
        return None
    return host, port


def _trusted_entries() -> list[tuple[str, int | None]]:
    try:
        text = _trusted_endpoints_path().read_text(encoding="utf-8")
    except OSError:
        return []
    out: list[tuple[str, int | None]] = []
    for raw in text.splitlines():
        entry = _parse_trusted_line(raw)
        if entry is not None:
            out.append(entry)
    return out


def _trusted_endpoint(host: str, port: int | None, scheme: str) -> bool:
    """True when host/port exactly match an allowlist entry (scheme-aware)."""
    h = (host or "").strip("[]").lower()
    if not h:
        return False
    default_port = 443 if (scheme or "").lower() == "https" else 80
    effective = port if port is not None else default_port
    for entry_host, entry_port in _trusted_entries():
        if entry_host != h:
            continue
        if entry_port is None:
            if effective == default_port:
                return True
        elif entry_port == effective:
            return True
    return False


def _is_trusted_url(url: str) -> bool:
    """True when url's scheme, host and port exactly match the allowlist."""
    try:
        parts = urlsplit(url)
        if parts.scheme.lower() not in ALLOWED_SCHEMES:
            return False
        host = parts.hostname
        if not host:
            return False
        port = parts.port  # ValueError for out-of-range ports
    except ValueError:
        return False
    return _trusted_endpoint(host, port, parts.scheme)


def _ip_is_trusted_local(ip_text: str) -> bool:
    """May a trusted endpoint resolve to this address?

    Loopback and private (RFC1918 / IPv6 ULA) only. Link-local (which includes
    cloud metadata such as 169.254.169.254), multicast, reserved and
    unspecified stay blocked even for trusted endpoints.
    """
    try:
        ip = ipaddress.ip_address(ip_text)
    except ValueError:
        return False
    if ip.is_link_local or ip.is_multicast or ip.is_unspecified:
        return False
    return any(ip in net for net in _TRUSTED_LOCAL_NETS if net.version == ip.version)


def _resolve_validated_ips(url: str, *, trusted: bool = False) -> list[str]:
    """SSRF gate: return the addresses a URL may be contacted on, or raise.

    Raise UnsafeURL unless url is http(s) and resolves to public IPs only.
    The returned list is the *validated set*: every member passed the
    public-IP policy, and — critically — nothing outside this list may be
    dialed for this URL (see ``_PinnedIPBackend``).

    ``trusted=True`` lets an allowlisted exact host:port skip the public-IP
    policy when the request starts from a trusted URL. Each redirect hop and
    discovery candidate must also match. Trusted hosts must resolve only to
    addresses in the supported loopback/private ranges.
    """
    try:
        parts = urlsplit(url)
    except ValueError as exc:
        raise UnsafeURL(f"unparseable URL: {url!r}") from exc
    if parts.scheme.lower() not in ALLOWED_SCHEMES:
        raise UnsafeURL(f"scheme not allowed: {parts.scheme!r} (http/https only)")
    host = parts.hostname
    if not host:
        raise UnsafeURL(f"no hostname in URL: {url!r}")
    try:
        port = parts.port  # ValueError for an out-of-range port
    except ValueError as exc:
        raise UnsafeURL(f"invalid port in URL: {url!r}") from exc
    if trusted and _trusted_endpoint(host, port, parts.scheme):
        # Opt-in local endpoint: skip the public-IP policy for this exact
        # host:port, but only for loopback/private destinations. Resolution
        # still happens so the caller's IP pinning stays intact.
        try:
            ipaddress.ip_address(host)
            candidates = [host]
        except ValueError:
            candidates = _resolve_host_sync(host)
            if not candidates:
                raise UnsafeURL(f"cannot resolve host: {host!r}")  # noqa: B904
        for ip_text in candidates:
            if not _ip_is_trusted_local(ip_text):
                raise UnsafeURL(
                    f"trusted endpoint {host!r} resolves to a non-local address: {ip_text}"
                )
        return candidates
    # Literal IP: check directly. Hostname: every resolved address must be public.
    try:
        ipaddress.ip_address(host)
        candidates = [host]
    except ValueError:
        candidates = _resolve_host_sync(host)
        if not candidates:
            raise UnsafeURL(f"cannot resolve host: {host!r}")  # noqa: B904
    for ip_text in candidates:
        if _ip_is_blocked(ip_text):
            raise UnsafeURL(f"host resolves to non-public address: {host} -> {ip_text}")
    return candidates


def _assert_public_http_url(url: str, *, trusted: bool = False) -> None:
    """Raise UnsafeURL unless url is http(s) and resolves to public IPs only."""
    _resolve_validated_ips(url, trusted=trusted)


class _PinnedIPBackend:
    """httpcore network backend that dials only SSRF-validated addresses.

    Why this exists: validating a hostname (resolve → policy-check the IPs)
    and then handing the *hostname* to httpx leaves a TOCTOU window — httpx
    resolves the name a second time when opening the socket, and DNS may
    answer differently on the second lookup (DNS rebinding): the gate
    approves 93.184.216.34 while the connection lands on 127.0.0.1,
    169.254.169.254, or RFC1918 space.

    This backend closes the window structurally. ``connect_tcp`` is the only
    place a socket gets opened on this client, and it dials exclusively
    addresses from the pin table that ``_validate_and_pin`` filled — from the
    very resolution the gate approved, for this exact hop, immediately before
    the request. Hostnames are never re-resolved, so a rebinding answer has
    nowhere to land. Anything unpinned fails closed with ConnectError;
    nothing is ever dialed on trust.

    TLS semantics are preserved by construction: only the dial address is
    substituted. httpcore still calls ``start_tls(server_hostname=<original
    host>)`` on the socket we return, so SNI and certificate verification
    keep using the original hostname, and the HTTP Host header is untouched.
    """

    def __init__(self, delegate):
        # ``delegate`` is the pool's original dialer (httpcore AutoBackend);
        # tests substitute a recording double here.
        import httpcore

        self._httpcore = httpcore
        self._delegate = delegate
        self._pins: dict[str, tuple[str, ...]] = {}

    def pin(self, host: str, ips: "list[str] | tuple[str, ...]") -> None:
        """Bind a hostname to its validated address set for this fetch."""
        if host and ips:
            self._pins[host] = tuple(ips)

    async def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: Any = None,
    ):
        pins = self._pins.get(host)
        if not pins:
            raise self._httpcore.ConnectError(
                f"refusing to connect to {host!r}: no SSRF-validated address pinned for this request"
            )
        last_exc: Exception | None = None
        for ip in pins:  # fallback is allowed only *within* the validated set
            try:
                return await self._delegate.connect_tcp(
                    ip, port, timeout=timeout,
                    local_address=local_address, socket_options=socket_options,
                )
            except (self._httpcore.ConnectError, self._httpcore.ConnectTimeout) as exc:
                last_exc = exc
        assert last_exc is not None
        raise last_exc

    async def connect_unix_socket(self, path: str, timeout: float | None = None,
                                  socket_options: Any = None):
        raise self._httpcore.ConnectError("unix sockets are not permitted by the SSRF policy")

    async def sleep(self, seconds: float) -> None:
        await self._delegate.sleep(seconds)


# ---------------------------------------------------------------------------
# HTTP seam (single choke point for every outbound fetch)
# ---------------------------------------------------------------------------
@dataclass
class FetchOutcome:
    status: int
    headers: dict[str, str] = field(default_factory=dict)  # lowercase keys
    body: bytes = b""
    url: str = ""  # final URL after redirects


async def _validate_and_pin(url: str, backend: "_PinnedIPBackend | None", *,
                            trusted: bool = False) -> None:
    """Resolve + SSRF-validate one hop URL, then pin the approved addresses.

    This is the anti-DNS-rebinding core: the same resolution whose results
    the gate approved is the one and only source the transport may dial for
    this hop. There is deliberately no second DNS lookup between validation
    and the network connection — ``_PinnedIPBackend.connect_tcp`` reads the
    pin table filled here and dials straight to an approved IP.

    ``backend=None`` means "validate only, never connect" and is reachable
    ONLY through the explicit test seam (a client flagged
    ``_newswire_mock_transport``): production callers must hold a pinned
    backend — ``_http_fetch`` enforces that before any resolution happens.
    """
    candidates = await asyncio.to_thread(_resolve_validated_ips, url, trusted=trusted)
    if backend is None:  # test-only MockTransport client: gate only
        return
    keys = {urlsplit(url).hostname or ""}
    try:  # authoritative key: exactly what httpcore passes to connect_tcp
        import httpx

        keys.add(str(httpx.URL(url).host))
    except Exception:  # pragma: no cover - URL rejected above already
        pass
    for key in keys:
        if key:
            backend.pin(key, candidates)


async def _http_fetch(url: str, *, headers: dict[str, str] | None = None,
                      max_bytes: int = MAX_BODY_BYTES, trusted: bool = False) -> FetchOutcome:
    """GET with SSRF-checked, IP-pinned manual redirects, timeouts, 5 MB cap.

    Per hop: resolve → validate every address against the public-IP policy →
    pin the validated set for this exact connection attempt → connect. The
    pinned network backend (see ``_PinnedIPBackend``) makes it structurally
    impossible for a fetch to land anywhere the gate did not approve — a URL
    cannot be fetched until its destination IP has been resolved, validated,
    and bound to that connection attempt. TLS SNI, certificate verification,
    and the Host header all keep using the original hostname.

    Streaming: the body is consumed chunk-by-chunk and the cap aborts the
    transfer as soon as it is exceeded, so an oversized response is never
    buffered whole. Module seam: engine tests monkeypatch this whole function;
    the transport-level behaviour is exercised in test_http.py and
    test_dns_pinning.py through the ``_build_async_client`` +
    ``_resolve_host_sync`` seams.
    """
    import httpx

    current = url
    hop_headers = dict(headers or {})
    client = _build_async_client()
    pin_backend = getattr(client, "_newswire_pin_backend", None)
    if pin_backend is None and not getattr(client, "_newswire_mock_transport", False):
        # Fail closed: without the pinned backend, httpx would re-resolve the
        # hostname itself when dialing — silently restoring the DNS-rebinding
        # window this module exists to close. Only clients explicitly flagged
        # as test mocks (httpx.MockTransport; they never open sockets) may
        # proceed past the URL gate alone. Everything else refuses to fetch.
        await client.aclose()
        raise RuntimeError(
            f"refusing to fetch {url!r}: SSRF IP-pinning transport unavailable "
            "(httpx/httpcore internals changed?)"
        )
    try:
        async with client:
            for _hop in range(MAX_REDIRECTS + 1):
                await _validate_and_pin(current, pin_backend, trusted=trusted)
                async with client.stream("GET", current, headers=hop_headers) as resp:
                    if resp.status_code in (301, 302, 303, 307, 308):
                        location = resp.headers.get("location")
                        if not location:
                            raise RuntimeError(f"redirect without Location from {current}")
                        current = urljoin(current, location)
                        continue
                    body = b""
                    async for chunk in resp.aiter_bytes():
                        body += chunk
                        if len(body) > max_bytes:
                            raise UnsafeURL(f"response body exceeds {max_bytes} bytes")
                    return FetchOutcome(
                        status=resp.status_code,
                        headers={k.lower(): v for k, v in resp.headers.items()},
                        body=body,
                        url=current,
                    )
    except httpx.TimeoutException as exc:
        raise RuntimeError(f"timeout fetching {url}") from exc
    except httpx.HTTPError as exc:
        raise RuntimeError(f"network error fetching {current}: {exc}") from exc
    raise RuntimeError(f"too many redirects (>{MAX_REDIRECTS}) fetching {url}")


async def _http_post_json(url: str, payload: dict[str, Any],
                          *, max_bytes: int = MAX_BODY_BYTES) -> FetchOutcome:
    """POST a JSON body through the same SSRF gate + pinned transport as GETs.

    One hop only: redirects are refused (a POST silently re-sent to a redirect
    target is never what this caller meant). Otherwise identical to
    ``_http_fetch``: validate → pin → connect, with the body read under the same
    cap; a production client without the pin backend fails closed.
    """
    import httpx

    client = _build_async_client()
    pin_backend = getattr(client, "_newswire_pin_backend", None)
    if pin_backend is None and not getattr(client, "_newswire_mock_transport", False):
        await client.aclose()
        raise RuntimeError(
            f"refusing to POST {url!r}: SSRF IP-pinning transport unavailable "
            "(httpx/httpcore internals changed?)"
        )
    try:
        async with client:
            await _validate_and_pin(url, pin_backend)
            async with client.stream("POST", url, json=payload) as resp:
                if resp.status_code in (301, 302, 303, 307, 308):
                    raise RuntimeError(
                        f"refusing to follow redirect for POST {url}: HTTP {resp.status_code}"
                    )
                body = b""
                async for chunk in resp.aiter_bytes():
                    body += chunk
                    if len(body) > max_bytes:
                        raise UnsafeURL(f"response body exceeds {max_bytes} bytes")
                return FetchOutcome(
                    status=resp.status_code,
                    headers={k.lower(): v for k, v in resp.headers.items()},
                    body=body,
                    url=url,
                )
    except httpx.TimeoutException as exc:
        raise RuntimeError(f"timeout posting to {url}") from exc
    except httpx.HTTPError as exc:
        raise RuntimeError(f"network error posting to {url}: {exc}") from exc


async def _assert_public_http_url_sync(url: str, *, trusted: bool = False) -> None:
    """Async wrapper: DNS resolution runs in a worker thread."""
    await asyncio.to_thread(_assert_public_http_url, url, trusted=trusted)


async def _http_fetch_as(url: str, *, trusted: bool = False, **kwargs: Any) -> FetchOutcome:
    """``_http_fetch`` that forwards the trust flag only when it is granted.

    Trust here comes from the starting URL (see ``_is_trusted_url``); the
    fetch rechecks the actual target. The default path and
    any test seam that replaces ``_http_fetch`` keep the original signature.
    """
    if trusted:
        return await _http_fetch(url, trusted=True, **kwargs)
    return await _http_fetch(url, **kwargs)


async def _assert_configured_url_sync(url: str) -> None:
    """Validate a user-configured URL; allowlisted endpoints may be local."""
    if _is_trusted_url(url):
        await _assert_public_http_url_sync(url, trusted=True)
    else:
        await _assert_public_http_url_sync(url)


def _install_pin_backend(client) -> "_PinnedIPBackend | None":
    """Install ``_PinnedIPBackend`` on the client's httpcore connection pool.

    Returns the backend, or ``None`` if this httpx/httpcore build does not
    expose the expected transport seam (``_transport._pool._network_backend``).
    Callers MUST fail closed on ``None`` — see ``_build_async_client``.
    """
    pool = getattr(getattr(client, "_transport", None), "_pool", None)
    if pool is None or not hasattr(pool, "_network_backend"):
        return None
    backend = _PinnedIPBackend(pool._network_backend)
    pool._network_backend = backend
    client._newswire_pin_backend = backend
    return backend


def _build_async_client():
    """httpx client factory seam (tests inject MockTransport here).

    Installs ``_PinnedIPBackend`` (see ``_install_pin_backend``) so the only
    dialer this client ever uses is the one that refuses unpinned hosts.
    On AsyncClient the backend is reachable as ``client._newswire_pin_backend``
    (the attribute ``_http_fetch`` reads to fill the per-hop pin table).

    FAIL CLOSED: this function relies on httpx/httpcore internals (the
    connection pool's ``_network_backend`` attribute) because httpx 0.28
    exposes no public transport-level resolver hook. If a future httpx or
    httpcore release changes that internal shape, installation returns None —
    and we REFUSE to return an ordinary client, because a plain httpx client
    re-resolves hostnames itself when dialing, which would silently restore
    the DNS-rebinding window this module exists to close. Newswire either
    connects through the validated-IP-pinned transport or it does not
    connect at all; the plugin surfaces a RuntimeError instead.
    """
    import httpx

    client = httpx.AsyncClient(
        follow_redirects=False,
        trust_env=False,
        timeout=httpx.Timeout(TOTAL_TIMEOUT, connect=CONNECT_TIMEOUT),
        headers={"User-Agent": USER_AGENT, "Accept": "*/*"},
    )
    if _install_pin_backend(client) is None:
        raise RuntimeError(
            "SSRF IP-pinning transport could not be installed: httpx/httpcore "
            "internals changed (expected _transport._pool._network_backend). "
            "Refusing outbound networking without validated-IP pinning."
        )
    return client


# ---------------------------------------------------------------------------
# SQLite storage
# ---------------------------------------------------------------------------
_SCHEMA = """
CREATE TABLE IF NOT EXISTS sources (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  name TEXT NOT NULL,
  url TEXT NOT NULL DEFAULT '',
  feed_url TEXT NOT NULL UNIQUE,
  kind TEXT NOT NULL DEFAULT 'feed',
  enabled INTEGER NOT NULL DEFAULT 1,
  category TEXT NOT NULL DEFAULT '',
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  refresh_interval INTEGER,
  last_checked_at TEXT,
  last_success_at TEXT,
  last_error TEXT,
  error_count INTEGER NOT NULL DEFAULT 0,
  etag TEXT,
  last_modified TEXT
);
CREATE TABLE IF NOT EXISTS articles (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  source_id INTEGER NOT NULL REFERENCES sources(id) ON DELETE CASCADE,
  guid TEXT,
  canonical_url TEXT,
  title TEXT NOT NULL DEFAULT '',
  summary TEXT NOT NULL DEFAULT '',
  author TEXT,
  published_at TEXT,
  discovered_at TEXT NOT NULL,
  read INTEGER NOT NULL DEFAULT 0,
  hash TEXT NOT NULL,
  UNIQUE(source_id, guid)
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_articles_hash ON articles(hash);
CREATE INDEX IF NOT EXISTS idx_articles_source_pub ON articles(source_id, published_at DESC);
CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
"""


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _db_path() -> Path:
    return _shared_home() / "state" / "newswire" / "newswire.db"


def _connect() -> sqlite3.Connection:
    path = _db_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA busy_timeout=5000")
    return conn


@contextmanager
def _db() -> Iterator[sqlite3.Connection]:
    conn = _connect()
    try:
        conn.executescript(_SCHEMA)
        # Light migration: articles_ever distinguishes "never parsed" (heal a
        # stale 304 validator) from "parsed but retention-pruned" (fast-path,
        # no churn loop — O1).
        cols = {r["name"] for r in conn.execute("PRAGMA table_info(sources)").fetchall()}
        if "favicon_url" not in cols:
            conn.execute("ALTER TABLE sources ADD COLUMN favicon_url TEXT NOT NULL DEFAULT ''")
        if "articles_ever" not in cols:
            conn.execute(
                "ALTER TABLE sources ADD COLUMN articles_ever INTEGER NOT NULL DEFAULT 0"
            )
            conn.execute(
                """UPDATE sources SET articles_ever = (
                       SELECT COUNT(*) FROM articles WHERE articles.source_id = sources.id)"""
            )
        if "kind" not in cols:
            conn.execute("ALTER TABLE sources ADD COLUMN kind TEXT NOT NULL DEFAULT 'feed'")
        yield conn
        conn.commit()
    finally:
        conn.close()


def get_setting(conn: sqlite3.Connection, key: str) -> Any:
    row = conn.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
    if row is None:
        return DEFAULT_SETTINGS[key]
    return json.loads(row["value"])


_HL_ADDRESS_REVISION = "hl_address_revision"  # server-owned; not a writable setting


def all_settings(conn: sqlite3.Connection) -> dict[str, Any]:
    out = {**DEFAULT_SETTINGS, _HL_ADDRESS_REVISION: 0}
    for row in conn.execute("SELECT key, value FROM settings"):
        try:
            out[row["key"]] = json.loads(row["value"])
        except (ValueError, TypeError):
            continue
    return out


def set_setting(conn: sqlite3.Connection, key: str, value: Any) -> None:
    conn.execute(
        "INSERT INTO settings(key, value) VALUES(?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (key, json.dumps(value)),
    )



def _favicon_for_source(row: sqlite3.Row) -> str:
    """Best favicon URL for a source: stored Feedly/website icon, else the
    Google s2 favicon service over the site domain (never the feed host —
    feedburner et al would show the wrong brand). Empty when nothing derivable."""
    def col(*names: str) -> str:
        for n in names:
            if n in row.keys():
                v = (row[n] or "").strip()
                if v:
                    return v
        return ""
    stored = col("favicon_url", "stored_favicon")
    if stored:
        return stored
    for cand in (col("url", "src_url"), col("feed_url", "src_feed_url")):
        try:
            host = urlsplit(cand).hostname
        except ValueError:
            host = None
        if host and "." in host:
            # strip common feed/www prefixes to the site brand domain
            parts = host.split(".")
            while len(parts) > 2 and parts[0] in ("feeds", "rss", "feed", "news", "www"):
                parts = parts[1:]
            domain = ".".join(parts)
            return f"https://www.google.com/s2/favicons?domain={domain}&sz=32"
    return ""


def _source_row(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": row["id"],
        "name": row["name"],
        "url": row["url"],
        "feed_url": row["feed_url"],
        "kind": (row["kind"] if "kind" in row.keys() else "feed"),
        "enabled": bool(row["enabled"]),
        "category": row["category"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
        "refresh_interval": row["refresh_interval"],
        "last_checked_at": row["last_checked_at"],
        "last_success_at": row["last_success_at"],
        "last_error": row["last_error"],
        "error_count": row["error_count"],
        "etag": row["etag"],
        "last_modified": row["last_modified"],
        "favicon_url": _favicon_for_source(row),
    }


def _article_row(row: sqlite3.Row, *, include_summary: bool = True, source_name: str | None = None) -> dict[str, Any]:
    out = {
        "id": row["id"],
        "source_id": row["source_id"],
        "guid": row["guid"],
        "canonical_url": row["canonical_url"],
        "title": row["title"],
        "author": row["author"],
        "published_at": row["published_at"],
        "discovered_at": row["discovered_at"],
        "read": bool(row["read"]),
    }
    if source_name is not None:
        out["source_name"] = source_name
    try:
        out["favicon_url"] = row["favicon_url"] or ""
    except (IndexError, KeyError):
        out["favicon_url"] = ""
    if include_summary:
        out["summary"] = row["summary"]
    return out


# ---------------------------------------------------------------------------
# Refresh engine
# ---------------------------------------------------------------------------
_refresh_locks: dict[int, asyncio.Lock] = {}


def _get_refresh_lock() -> asyncio.Lock:
    """Per-event-loop refresh lock.

    One loop in production; tests drive the router through per-request portals,
    so keying by the running loop keeps the lock valid in both worlds.
    """
    loop_id = id(asyncio.get_running_loop())
    lock = _refresh_locks.get(loop_id)
    if lock is None:
        lock = asyncio.Lock()
        _refresh_locks[loop_id] = lock
    return lock


def _conditional_headers(etag: str | None, last_modified: str | None) -> dict[str, str]:
    headers: dict[str, str] = {}
    if etag:
        headers["If-None-Match"] = etag
    if last_modified:
        headers["If-Modified-Since"] = last_modified
    return headers


async def refresh_source(source_id: int) -> dict[str, Any]:
    """Fetch + parse one source, record errors on the source row.

    Never raises for fetch/parse failures — returns a result dict so callers
    (background loop, refresh-all) get per-source isolation for free.

    Failure policy (deliberate, M5): a failing source is NEVER auto-disabled.
    ``error_count`` counts CONSECUTIVE failures (reset to 0 on any success —
    200 or 304) and ``last_error`` carries the latest message; both surface in
    the Sources UI. Rationale: transient DNS/offline blips and temporary
    Cloudflare block pages are the common failure modes, and silently stopping
    refreshes would read as "my feed went stale" with no visible cause. The
    user disables a source explicitly; the engine only reports.
    """
    with _db() as conn:
        row = conn.execute("SELECT * FROM sources WHERE id=?", (source_id,)).fetchone()
        if row is None:
            return {"source_id": source_id, "ok": False, "error": "source not found"}
        if row["kind"] == "telegram":
            return await _refresh_telegram_source(source_id, row)
        feed_url, etag, lm, name = row["feed_url"], row["etag"], row["last_modified"], row["name"]

    now = _now_iso()
    try:
        outcome = await _http_fetch_as(
            feed_url, headers=_conditional_headers(etag, lm),
            trusted=_is_trusted_url(feed_url),
        )
    except Exception as exc:  # fetch failure: record + isolate
        with _db() as conn:
            conn.execute(
                "UPDATE sources SET last_checked_at=?, last_error=?, error_count=error_count+1, updated_at=? WHERE id=?",
                (now, str(exc)[:500], now, source_id),
            )
        return {"source_id": source_id, "ok": False, "error": str(exc)[:500]}

    if outcome.status == 304:
        # Self-heal guard: a 304 means "the document we already parsed is
        # unchanged" — but if this source has NEVER stored articles, that
        # document was never parsed (validator captured from an aborted/raced
        # first fetch — observed live: serve restart between the etag write
        # and the article insert). A 304-on-never-parsed is nonsense; drop
        # the validators and force a full re-fetch next tick. A source whose
        # articles were parsed but pruned by retention (articles_ever > 0,
        # count 0) keeps the fast path — no churn loop (O1).
        with _db() as conn:
            src = conn.execute(
                "SELECT (SELECT COUNT(*) FROM articles WHERE source_id=?) AS n, articles_ever FROM sources WHERE id=?",
                (source_id, source_id),
            ).fetchone()
            if src and src["n"] == 0 and not src["articles_ever"]:
                conn.execute(
                    "UPDATE sources SET etag=NULL, last_modified=NULL WHERE id=?",
                    (source_id,),
                )
                return {"source_id": source_id, "ok": True, "not_modified": True, "added": 0,
                        "self_heal": "dropped stale validators (source had no articles)"}
        with _db() as conn:
            src2 = conn.execute(
                "SELECT (SELECT COUNT(*) FROM articles WHERE source_id=?) AS n2, articles_ever FROM sources WHERE id=?",
                (source_id, source_id),
            ).fetchone()
            if src2 and src2["n2"] == 0 and src2["articles_ever"]:
                # Parsed at least once, everything since pruned by retention —
                # a healthy-but-quiet source (all-stale feed). Explain it in
                # last_error so the Sources UI can say WHY it shows nothing
                # (O1: surfacing, not churning). Cleared on the next insert.
                conn.execute(
                    "UPDATE sources SET last_error=?, updated_at=? WHERE id=?",
                    ("all articles older than retention window (max_article_age_hours)", _now_iso(), source_id),
                )
                conn.execute(
                    """UPDATE sources SET last_checked_at=?, last_success_at=?, error_count=0 WHERE id=?""",
                    (now, now, source_id),
                )
                _apply_retention(conn)
                return {"source_id": source_id, "ok": True, "not_modified": True, "added": 0,
                        "note": "all articles older than the retention window — raise max_article_age_hours to keep stale history"}
            conn.execute(
                """UPDATE sources SET last_checked_at=?, last_success_at=?, last_error=NULL,
                   error_count=0, updated_at=? WHERE id=?""",
                (now, now, now, source_id),
            )
            _apply_retention(conn)  # settings changes apply even when feeds are unchanged
        return {"source_id": source_id, "ok": True, "not_modified": True, "added": 0}

    if outcome.status != 200:
        msg = f"HTTP {outcome.status} fetching {feed_url}"
        with _db() as conn:
            conn.execute(
                "UPDATE sources SET last_checked_at=?, last_error=?, error_count=error_count+1, updated_at=? WHERE id=?",
                (now, msg[:500], now, source_id),
            )
        return {"source_id": source_id, "ok": False, "error": msg}

    ctype = outcome.headers.get("content-type", "")
    if not looks_like_feed(outcome.body, ctype):
        if "html" in ctype.lower():
            msg = f"not a feed: {feed_url} returned text/html"
            with _db() as conn:
                conn.execute(
                    "UPDATE sources SET last_checked_at=?, last_error=?, error_count=error_count+1, updated_at=? WHERE id=?",
                    (now, msg[:500], now, source_id),
                )
            return {"source_id": source_id, "ok": False, "error": msg}
    try:
        feed = parse_feed(outcome.body, ctype)
    except (ET.ParseError, ValueError, json.JSONDecodeError) as exc:
        msg = f"parse error: {exc}"
        with _db() as conn:
            conn.execute(
                "UPDATE sources SET last_checked_at=?, last_error=?, error_count=error_count+1, updated_at=? WHERE id=?",
                (now, msg[:500], now, source_id),
            )
        return {"source_id": source_id, "ok": False, "error": msg}

    added = _insert_articles(source_id, feed_url, feed)
    new_name = name if (name and name != feed_url) else (feed.get("title") or name)

    with _db() as conn:
        if added:
            conn.execute(
                "UPDATE sources SET articles_ever = articles_ever + ? WHERE id=?",
                (added, source_id),
            )
        conn.execute(
            """UPDATE sources SET last_checked_at=?, last_success_at=?, last_error=NULL,
               error_count=0, etag=?, last_modified=?, name=?, updated_at=? WHERE id=?""",
            (
                now, now,
                outcome.headers.get("etag") or None,
                outcome.headers.get("last-modified") or None,
                new_name, now, source_id,
            ),
        )
        _apply_retention(conn)
    return {"source_id": source_id, "ok": True, "added": added, "format": feed.get("format")}


def _insert_articles(source_id: int, feed_url: str, feed: dict[str, Any]) -> int:
    """Insert feed entries with the dedup ladder. Returns rows actually added.

    Ladder per item: feed GUID → canonical URL → normalized URL → normalized
    title (all within-source) → global content hash (unique index). The maps are
    preloaded once per source and updated as rows insert, so normalized URLs are
    always compared against normalized stored URLs (never raw vs normalized).

    New-row inserts are capped at MAX_ARTICLES_PER_REFRESH: whatever the feed
    document contains, one refresh never burst-writes more rows than that.
    """
    added = 0
    now = _now_iso()
    with _db() as conn:
        guids: dict[str, int] = {}
        canon: dict[str, int] = {}
        norms: dict[str, int] = {}
        titles: dict[str, int] = {}
        for row in conn.execute(
            "SELECT id, guid, canonical_url, title FROM articles WHERE source_id=?", (source_id,)
        ).fetchall():
            if row["guid"]:
                guids.setdefault(row["guid"], row["id"])
            if row["canonical_url"]:
                canon.setdefault(row["canonical_url"], row["id"])
                n = normalize_url(row["canonical_url"])
                if n:
                    norms.setdefault(n, row["id"])
            if row["title"]:
                titles.setdefault(_WS_RE.sub(" ", row["title"]).strip().lower(), row["id"])

        for item in feed.get("entries", []):
            guid = (item.get("guid") or "").strip() or None
            can = canonical_url(feed_url, item.get("link"))
            norm = normalize_url(can)
            title = item.get("title") or ""
            summary = item.get("summary") or ""
            author = item.get("author") or None
            published = item.get("published")

            existing_id: int | None = None
            if guid and guid in guids:
                existing_id = guids[guid]
            elif can and can in canon:
                existing_id = canon[can]
            elif norm and norm in norms:
                existing_id = norms[norm]
            elif title.strip():
                existing_id = titles.get(_WS_RE.sub(" ", title).strip().lower())

            if existing_id is not None:
                # Refresh the canonical URL if a later feed variant improved it.
                if can:
                    cur = conn.execute(
                        "UPDATE articles SET canonical_url=? WHERE id=? AND canonical_url IS NULL",
                        (can, existing_id),
                    )
                    if cur.rowcount:
                        canon.setdefault(can, existing_id)
                        n2 = normalize_url(can)
                        if n2:
                            norms.setdefault(n2, existing_id)
                continue

            if added >= MAX_ARTICLES_PER_REFRESH:
                continue  # per-refresh insert cap reached; next refresh continues

            chash = content_hash(title, summary, guid or can or norm or f"{source_id}:{now}:{added}")
            try:
                conn.execute(
                    """INSERT INTO articles
                       (source_id, guid, canonical_url, title, summary, author, published_at, discovered_at, read, hash)
                       VALUES (?,?,?,?,?,?,?,?,0,?)""",
                    (source_id, guid, can, title, summary, author, published, now, chash),
                )
            except sqlite3.IntegrityError:
                continue  # global hash unique — identical content already stored (dedup fallback)
            new_id = conn.execute("SELECT last_insert_rowid() id").fetchone()["id"]
            if guid:
                guids.setdefault(guid, new_id)
            if can:
                canon.setdefault(can, new_id)
                if norm:
                    norms.setdefault(norm, new_id)
            if title.strip():
                titles.setdefault(_WS_RE.sub(" ", title).strip().lower(), new_id)
            added += 1
    return added


def _apply_retention(conn: sqlite3.Connection) -> None:
    settings = all_settings(conn)
    age_hours = settings.get("max_article_age_hours") or 0
    if age_hours > 0:
        cutoff = (datetime.now(timezone.utc) - timedelta(hours=age_hours)).isoformat(timespec="seconds")
        conn.execute("DELETE FROM articles WHERE COALESCE(published_at, discovered_at) < ?", (cutoff,))
    max_headlines = settings.get("max_headlines") or 0
    if max_headlines > 0:
        conn.execute(
            """DELETE FROM articles WHERE id NOT IN (
                 SELECT id FROM articles ORDER BY COALESCE(published_at, discovered_at) DESC LIMIT ?
               )""",
            (max_headlines,),
        )


# ---------------------------------------------------------------------------
# Background refresher (router lifespan; merged into the app's lifespan)
# ---------------------------------------------------------------------------
_refresher_task: asyncio.Task | None = None


def _due_source_ids(interval_default: int) -> list[int]:
    now = datetime.now(timezone.utc)
    with _db() as conn:
        rows = conn.execute("SELECT id, refresh_interval, last_checked_at FROM sources WHERE enabled=1").fetchall()
    due: list[int] = []
    for row in rows:
        interval = row["refresh_interval"] or interval_default or DEFAULT_REFRESH_INTERVAL
        if not row["last_checked_at"]:
            due.append(row["id"])
            continue
        try:
            checked = datetime.fromisoformat(row["last_checked_at"])
        except ValueError:
            due.append(row["id"])
            continue
        if (now - checked).total_seconds() >= interval:
            due.append(row["id"])
    return due


async def _refresher_loop() -> None:
    while True:
        try:
            with _db() as conn:
                interval_default = int(get_setting(conn, "refresh_interval") or DEFAULT_REFRESH_INTERVAL)
            for source_id in await asyncio.to_thread(_due_source_ids, interval_default):
                async with _get_refresh_lock():
                    await refresh_source(source_id)
        except asyncio.CancelledError:
            raise
        except Exception:
            pass  # never let the loop die; per-source errors are already recorded
        await asyncio.sleep(REFRESHER_GRANULARITY)


@asynccontextmanager
async def _router_lifespan(app: Any):
    global _refresher_task
    with suppress(Exception):
        with _db():
            pass  # initialise schema + WAL before the first request
    _refresher_task = asyncio.create_task(_refresher_loop(), name="hermes-newswire-refresher")
    try:
        yield
    finally:
        task, _refresher_task = _refresher_task, None
        if task is not None:
            task.cancel()
            with suppress(asyncio.CancelledError, Exception):
                await task


router = APIRouter(lifespan=_router_lifespan)


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------
def _err(status: int, code: str, message: str) -> HTTPException:
    return HTTPException(status_code=status, detail={"code": code, "message": message})


@router.get("/health")
def health() -> dict[str, Any]:
    return {"status": "ok", "plugin": "hermes-newswire", "version": PLUGIN_VERSION}


@router.get("/state")
def state() -> dict[str, Any]:
    with _db() as conn:
        settings = all_settings(conn)
        counts = {
            "sources": conn.execute("SELECT COUNT(*) c FROM sources").fetchone()["c"],
            "enabled_sources": conn.execute("SELECT COUNT(*) c FROM sources WHERE enabled=1").fetchone()["c"],
            "articles": conn.execute("SELECT COUNT(*) c FROM articles").fetchone()["c"],
            "unread": conn.execute("SELECT COUNT(*) c FROM articles WHERE read=0").fetchone()["c"],
        }
    return {"settings": settings, "counts": counts}


@router.get("/sources")
def list_sources() -> dict[str, Any]:
    with _db() as conn:
        rows = conn.execute("SELECT * FROM sources ORDER BY created_at, id").fetchall()
        counts: dict[int, int] = {
            r["source_id"]: r["c"] for r in conn.execute(
                "SELECT source_id, COUNT(*) c FROM articles GROUP BY source_id")
        }
    items = []
    for row in rows:
        src = _source_row(row)
        src["article_count"] = counts.get(row["id"], 0)
        items.append(src)
    return {"sources": items}


async def _probe_feed(feed_url: str, *, trusted: bool = False
                      ) -> tuple[bool, dict[str, Any] | None, str, "FetchOutcome | None"]:
    """Fetch a URL and report (is_feed, parsed_feed, content_type, outcome).

    The outcome is returned so callers can persist the etag/last-modified that
    actually belong to the feed response (never a preceding HTML page).
    """
    outcome = await _http_fetch_as(feed_url, trusted=trusted)
    ctype = outcome.headers.get("content-type", "")
    if outcome.status != 200:
        return False, None, ctype, outcome
    if not looks_like_feed(outcome.body, ctype):
        return False, None, ctype, outcome
    try:
        feed = parse_feed(outcome.body, ctype)
    except (ET.ParseError, ValueError, json.JSONDecodeError):
        return False, None, ctype, outcome
    return True, feed, ctype, outcome


@router.post("/sources", status_code=201)
async def add_source(payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
    url = str(payload.get("url") or payload.get("feed_url") or "").strip()
    if not url:
        raise _err(400, "missing_url", "body must include 'url' (feed or site URL)")
    if urlsplit(url).scheme not in ALLOWED_SCHEMES:
        raise _err(400, "bad_scheme", "url must be http(s)")
    name = str(payload.get("name") or "").strip() or None
    category = str(payload.get("category") or "").strip()
    enabled = payload.get("enabled", True)
    enabled = bool(enabled) if isinstance(enabled, bool) else True
    refresh_interval = payload.get("refresh_interval")
    if refresh_interval is not None:
        try:
            refresh_interval = int(refresh_interval)
            if not 30 <= refresh_interval <= 86400:
                raise ValueError
        except (TypeError, ValueError):
            raise _err(400, "bad_refresh_interval", "refresh_interval must be int in [30, 86400]") from None

    kind = str(payload.get("kind") or "feed").strip() or "feed"
    if kind not in {"feed", "telegram"}:
        raise _err(400, "bad_kind", "kind must be 'feed' or 'telegram'")

    # Telegram: no feed probe — the t.me/s channel preview is HTML, parsed by
    # the telegram refresh branch. Accept t.me/<user> or t.me/s/<user>, store
    # the normalized preview URL; the first refresh ingests current posts.
    if kind == "telegram":
        # Accept t.me/<user> or t.me/s/<user>. The optional "s/" must be matched
        # as a unit: "s?" would swallow the first letter of a channel whose name
        # starts with s (t.me/spacex -> t.me/s/pacex).
        m = re.fullmatch(r"https?://(?:t\.me|telegram\.me)/(?:s/)?([A-Za-z0-9_]{2,64})/?",
                         url, re.IGNORECASE)
        if not m:
            raise _err(400, "bad_telegram_url", "telegram sources must be https://t.me/s/<username>")
        username = m.group(1).lower()
        tg_feed = f"https://t.me/s/{username}"
        # Be polite to t.me's preview pages: 15 min unless the caller chose one.
        tg_interval = refresh_interval if refresh_interval is not None else 900
        now = _now_iso()
        with _db() as conn:
            dup = conn.execute("SELECT id FROM sources WHERE feed_url=?", (tg_feed,)).fetchone()
            if dup:
                raise _err(409, "duplicate", f"source already exists (id {dup['id']}) for {tg_feed}")
            cur = conn.execute(
                """INSERT INTO sources (name, url, feed_url, kind, enabled, category, created_at, updated_at, refresh_interval)
                   VALUES (?,?,?,?,?,?,?,?,?)""",
                (name or username, tg_feed, tg_feed, "telegram", int(enabled), category, now, now, tg_interval),
            )
            sid = cur.lastrowid
            row = conn.execute("SELECT * FROM sources WHERE id=?", (sid,)).fetchone()
        return {"source": _source_row(row), "articles_added": 0}

    # Feed or site? Fetch once; if it's not a feed, discover candidates on the page.
    # The URL the user typed determines whether the local exception is
    # available; the gate independently checks each candidate's endpoint.
    trusted = _is_trusted_url(url)
    try:
        outcome = await _http_fetch_as(url, trusted=trusted)
    except UnsafeURL as exc:
        # F5: a policy rejection is a client error, not an upstream failure.
        raise _err(400, "unsafe_url", str(exc)) from exc
    except Exception as exc:
        raise _err(502, "fetch_failed", f"could not fetch {url}: {exc}") from exc
    if outcome.status != 200:
        raise _err(502, "fetch_failed", f"HTTP {outcome.status} fetching {url}")

    ctype = outcome.headers.get("content-type", "")
    feed_url = url
    feed: dict[str, Any] | None = None
    if looks_like_feed(outcome.body, ctype):
        try:
            feed = parse_feed(outcome.body, ctype)
        except (ET.ParseError, ValueError, json.JSONDecodeError) as exc:
            raise _err(400, "parse_failed", f"content at {url} looks like a feed but failed to parse: {exc}") from exc
    else:
        candidates = discover_in_html(url, outcome.body)
        errors: list[str] = []
        for cand in candidates[:MAX_DISCOVERY_PROBES]:
            try:
                is_feed, cand_feed, _, cand_outcome = await _probe_feed(cand, trusted=trusted)
            except Exception as exc:
                errors.append(f"{cand}: {exc}")
                continue
            if is_feed:
                feed_url = cand
                feed = cand_feed
                outcome = cand_outcome
                break
            errors.append(f"{cand}: not a feed")
        if feed is None:
            raise _err(
                400, "no_feed_found",
                f"no feed found at {url} (tried {min(len(candidates), MAX_DISCOVERY_PROBES)} candidates)",
            )

    final_name = name or feed.get("title") or feed_url
    now = _now_iso()
    with _db() as conn:
        dup = conn.execute("SELECT id FROM sources WHERE feed_url=?", (feed_url,)).fetchone()
        if dup:
            raise _err(409, "duplicate", f"source already exists (id {dup['id']}) for {feed_url}")
        icon_url = str(payload.get("icon_url") or "").strip()
        if icon_url:
            try:
                _assert_public_http_url(icon_url,
                                       trusted=trusted and _is_trusted_url(icon_url))
            except UnsafeURL:
                icon_url = ""  # a bad icon never blocks adding the source
        cur = conn.execute(
            """INSERT INTO sources (name, url, feed_url, enabled, category, created_at, updated_at, refresh_interval, favicon_url)
               VALUES (?,?,?,?,?,?,?,?,?)""",
            (final_name, url if url != feed_url else "", feed_url, int(enabled), category, now, now, refresh_interval, icon_url),
        )
        source_id = cur.lastrowid
    added = _insert_articles(source_id, feed_url, feed)
    with _db() as conn:
        if added:
            conn.execute(
                "UPDATE sources SET articles_ever = articles_ever + ? WHERE id=?",
                (added, source_id),
            )
        conn.execute(
            "UPDATE sources SET etag=?, last_modified=?, last_checked_at=?, last_success_at=?, updated_at=? WHERE id=?",
            (outcome.headers.get("etag") or None, outcome.headers.get("last-modified") or None,
             now, now, now, source_id),
        )
        _apply_retention(conn)
        row = conn.execute("SELECT * FROM sources WHERE id=?", (source_id,)).fetchone()
    return {"source": _source_row(row), "articles_added": added}


@router.patch("/sources/{source_id}")
def patch_source(source_id: int, payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
    allowed = {"name", "url", "feed_url", "enabled", "category", "refresh_interval"}
    unknown = set(payload) - allowed
    if unknown:
        raise _err(400, "unknown_fields", f"unknown source fields: {sorted(unknown)}")
    now = _now_iso()
    with _db() as conn:
        row = conn.execute("SELECT * FROM sources WHERE id=?", (source_id,)).fetchone()
        if row is None:
            raise _err(404, "not_found", f"source {source_id} not found")
        sets, vals = [], []
        if "name" in payload:
            sets.append("name=?"); vals.append(str(payload["name"]).strip() or row["name"])
        if "category" in payload:
            sets.append("category=?"); vals.append(str(payload["category"]).strip())
        if "enabled" in payload:
            sets.append("enabled=?"); vals.append(1 if payload["enabled"] else 0)
        if "refresh_interval" in payload:
            ri = payload["refresh_interval"]
            if ri is not None:
                try:
                    ri = int(ri)
                    if not 30 <= ri <= 86400:
                        raise ValueError
                except (TypeError, ValueError):
                    raise _err(400, "bad_refresh_interval", "refresh_interval must be int in [30, 86400]") from None
            sets.append("refresh_interval=?"); vals.append(ri)
        new_feed = payload.get("feed_url")
        if new_feed:
            new_feed = str(new_feed).strip()
            if urlsplit(new_feed).scheme not in ALLOWED_SCHEMES:
                raise _err(400, "bad_scheme", "feed_url must be http(s)")
            dup = conn.execute("SELECT id FROM sources WHERE feed_url=? AND id<>?", (new_feed, source_id)).fetchone()
            if dup:
                raise _err(409, "duplicate", f"another source already uses {new_feed}")
            sets.append("feed_url=?"); vals.append(new_feed)
            # Changing the feed URL invalidates conditional-GET state.
            sets += ["etag=NULL", "last_modified=NULL", "last_checked_at=NULL"]
        if "url" in payload:
            new_site = str(payload["url"]).strip()
            if new_site and urlsplit(new_site).scheme not in ALLOWED_SCHEMES:
                raise _err(400, "bad_scheme", "url must be http(s)")
            sets.append("url=?"); vals.append(new_site)
        if not sets:
            raise _err(400, "empty_patch", "no updatable fields in payload")
        sets.append("updated_at=?"); vals.append(now)
        vals.append(source_id)
        conn.execute(f"UPDATE sources SET {', '.join(sets)} WHERE id=?", vals)
        row = conn.execute("SELECT * FROM sources WHERE id=?", (source_id,)).fetchone()
    return {"source": _source_row(row)}


@router.delete("/sources/{source_id}")
def delete_source(source_id: int) -> dict[str, Any]:
    with _db() as conn:
        row = conn.execute("SELECT id FROM sources WHERE id=?", (source_id,)).fetchone()
        if row is None:
            raise _err(404, "not_found", f"source {source_id} not found")
        deleted = conn.execute("DELETE FROM articles WHERE source_id=?", (source_id,)).rowcount
        conn.execute("DELETE FROM sources WHERE id=?", (source_id,))
    return {"deleted": source_id, "articles_removed": deleted}


@router.post("/sources/{source_id}/refresh")
async def refresh_one(source_id: int) -> dict[str, Any]:
    with _db() as conn:
        row = conn.execute("SELECT id, enabled FROM sources WHERE id=?", (source_id,)).fetchone()
        if row is None:
            raise _err(404, "not_found", f"source {source_id} not found")
    async with _get_refresh_lock():
        result = await refresh_source(source_id)
    with _db() as conn:
        row = conn.execute("SELECT * FROM sources WHERE id=?", (source_id,)).fetchone()
    return {"result": result, "source": _source_row(row)}


@router.get("/articles")
def list_articles(
    limit: int = Query(100, ge=1, le=500),
    offset: int = Query(0, ge=0),
    source_id: int | None = Query(None),
    unread: bool = Query(False),
    include_summary: bool = Query(True),
    include_disabled_sources: bool = Query(False),
    watch: bool = Query(False),
    severity: str | None = Query(None, pattern="^(high|normal)$"),
) -> dict[str, Any]:
    where, vals = [], []
    if source_id is not None:
        where.append("a.source_id=?"); vals.append(source_id)
    if unread:
        where.append("a.read=0")
    # F1 (QA HOLD): a disabled source must vanish from article lists — its
    # cached articles stay in the DB (offline value) but are excluded until
    # the source is re-enabled. Sources tab opts in explicitly.
    if not include_disabled_sources:
        where.append("s.enabled=1")
    clause = f"WHERE {' AND '.join(where)}" if where else ""
    filter_mode = bool(watch or severity)
    watch_rx = None
    with _db() as conn:
        watch_rx = _watch_regex(conn)
        total = conn.execute(
            f"""SELECT COUNT(*) c FROM articles a
                JOIN sources s ON s.id = a.source_id {clause}""",
            vals
        ).fetchone()["c"]
        # Watch/severity are regex predicates evaluated in Python, so they run
        # over the full ordered set before paging: LIMIT/OFFSET in SQL would
        # cut matches off the tail and make `total` the page length instead of
        # the match count.
        page_sql = "" if filter_mode else "\n                LIMIT ? OFFSET ?"
        rows = conn.execute(
            f"""SELECT a.*, s.name AS source_name, s.url AS src_url, s.feed_url AS src_feed_url,
                       s.favicon_url AS stored_favicon
                FROM articles a
                JOIN sources s ON s.id = a.source_id
                {clause}
                ORDER BY COALESCE(a.published_at, a.discovered_at) DESC, a.id DESC{page_sql}""",
            vals if filter_mode else vals + [limit, offset],
        ).fetchall()
    items = []
    for r in rows:
        item = _article_row(r, include_summary=include_summary, source_name=r["source_name"])
        stored = (r["stored_favicon"] or "").strip() if "stored_favicon" in r.keys() else ""
        item["favicon_url"] = stored or _favicon_for_source(r)
        matched = bool(watch_rx and watch_rx.search(f"{r['title'] or ''} {r['author'] or ''} {r['summary'] or ''}"[:500]))
        item["watch"] = matched
        item["severity"] = "high" if matched else "normal"
        items.append(item)
    if filter_mode:
        if watch:
            items = [i for i in items if i["watch"]]
        if severity:
            items = [i for i in items if i["severity"] == severity]
        total = len(items)
        items = items[offset:offset + limit]
    return {
        "items": items,
        "total": total,
        "limit": limit,
        "offset": offset,
    }


@router.post("/articles/{article_id}/read")
def mark_read(article_id: int, payload: dict[str, Any] | None = Body(None)) -> dict[str, Any]:
    read = True
    if isinstance(payload, dict) and "read" in payload:
        read = bool(payload["read"])
    with _db() as conn:
        cur = conn.execute("UPDATE articles SET read=? WHERE id=?", (1 if read else 0, article_id))
        if cur.rowcount == 0:
            raise _err(404, "not_found", f"article {article_id} not found")
    return {"id": article_id, "read": read}


@router.post("/articles/read-all")
def mark_all_read(payload: dict[str, Any] | None = Body(None)) -> dict[str, Any]:
    source_id = payload.get("source_id") if isinstance(payload, dict) else None
    with _db() as conn:
        if source_id is not None:
            cur = conn.execute("UPDATE articles SET read=1 WHERE read=0 AND source_id=?", (source_id,))
        else:
            cur = conn.execute("UPDATE articles SET read=1 WHERE read=0")
    return {"updated": cur.rowcount}


@router.get("/settings")
def get_settings_route() -> dict[str, Any]:
    with _db() as conn:
        return {"settings": all_settings(conn)}


def _validate_setting(key: str, value: Any) -> Any:
    if key not in DEFAULT_SETTINGS:
        raise _err(400, "unknown_setting", f"unknown setting: {key}")
    if key in {"ticker_enabled", "pause_on_hover", "show_source", "relative_time", "only_unread"}:
        if not isinstance(value, bool):
            raise _err(400, "bad_type", f"{key} must be a boolean")
        return value
    if key == "ticker_grouping":
        if value not in {"newest", "source", "unread_first"}:
            raise _err(400, "bad_grouping", "ticker_grouping must be one of newest|source|unread_first")
        return value
    if key == "open_article_behavior":
        if value not in {"internal", "external"}:
            raise _err(400, "bad_open_behavior", "open_article_behavior must be 'internal' or 'external'")
        return value
    if key == "ticker_speed":
        if value not in _TICKER_SPEEDS:
            raise _err(400, "bad_speed", f"ticker_speed must be one of {sorted(_TICKER_SPEEDS)}")
        return value
    if key == "ticker_font_size":
        if isinstance(value, bool) or not isinstance(value, int):
            # int(11.5) would silently truncate — require a true int.
            raise _err(400, "bad_type", "ticker_font_size must be an integer (px)")
        if not 9 <= value <= 20:
            raise _err(400, "bad_range", "ticker_font_size must be in [9, 20]")
        return value
    if key in {"refresh_interval", "max_article_age_hours", "max_headlines"}:
        try:
            iv = int(value)
        except (TypeError, ValueError):
            raise _err(400, "bad_type", f"{key} must be an integer") from None
        if iv < 0:
            raise _err(400, "bad_range", f"{key} must be >= 0")
        if key == "refresh_interval" and not 30 <= iv <= 86400:
            raise _err(400, "bad_range", "refresh_interval must be in [30, 86400]")
        return iv
    if key == "ticker_lanes":
        if not isinstance(value, dict) or not value:
            raise _err(400, "bad_type", "ticker_lanes must be a non-empty object")
        allowed_lanes = {"news", "trades"}
        out = {}
        for k, v in value.items():
            if k not in allowed_lanes:
                raise _err(400, "bad_lane", f"unknown lane: {k}")
            if not isinstance(v, bool):
                raise _err(400, "bad_type", f"ticker_lanes.{k} must be a boolean")
            out[k] = v
        return out
    if key == "hl_address":
        if not isinstance(value, str):
            raise _err(400, "bad_type", "hl_address must be a string")
        value = value.strip()
        if value and not re.fullmatch(r"0x[0-9a-fA-F]{40}", value):
            raise _err(400, "bad_address", "hl_address must be a 0x + 40-hex address")
        return value
    if key == "hl_poll_interval":
        try:
            v = int(value)
        except (TypeError, ValueError):
            raise _err(400, "bad_type", "hl_poll_interval must be an integer") from None
        if not 15 <= v <= 3600:
            raise _err(400, "bad_range", "hl_poll_interval must be in [15, 3600]")
        return v
    if key == "watchlist":
        if not isinstance(value, list):
            raise _err(400, "bad_type", "watchlist must be a list of keywords")
        out = []
        for w in value:
            s = str(w).strip().upper()
            if s and s not in out:
                out.append(s)
        return out
    if key in {"notify_on_watch", "pins_enabled"}:
        if not isinstance(value, bool):
            raise _err(400, "bad_type", f"{key} must be a boolean")
        return value
    raise _err(400, "unknown_setting", f"unknown setting: {key}")  # unreachable


@router.patch("/settings")
def patch_settings(payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
    if not isinstance(payload, dict) or not payload:
        raise _err(400, "empty_patch", "settings payload must be a non-empty object")
    validated = {k: _validate_setting(k, v) for k, v in payload.items()}
    with _hl_state_lock:
        changed = False
        with _db() as conn:
            if "hl_address" in validated:
                # Serialize revision allocation even if multiple processes use this DB.
                if not conn.in_transaction:  # a schema backfill may already hold the write lock
                    conn.execute("BEGIN IMMEDIATE")
                address, revision = _hl_identity(all_settings(conn))
                changed = address != validated["hl_address"].lower()
                if changed:
                    set_setting(conn, _HL_ADDRESS_REVISION, revision + 1)
            for k, v in validated.items():
                set_setting(conn, k, v)
            settings = all_settings(conn)
        if changed:
            _hl_cache.clear()
    return {"settings": settings}


@router.post("/refresh-all")
async def refresh_all() -> dict[str, Any]:
    with _db() as conn:
        rows = conn.execute("SELECT id FROM sources WHERE enabled=1 ORDER BY id").fetchall()
    results = []
    async with _get_refresh_lock():
        for row in rows:
            results.append(await refresh_source(row["id"]))
    return {"results": results}


@router.get("/opml/export")
def opml_export() -> Response:
    with _db() as conn:
        rows = conn.execute("SELECT * FROM sources ORDER BY created_at, id").fetchall()
    lines = ['<?xml version="1.0" encoding="UTF-8"?>',
             '<opml version="2.0">',
             "  <head><title>Hermes Newswire feeds</title></head>",
             "  <body>"]
    for row in rows:
        attrs = [
            'type="rss"',
            f'text="{_xml_escape(row["name"])}"',
            f'xmlUrl="{_xml_escape(row["feed_url"])}"',
        ]
        if row["url"]:
            attrs.append(f'htmlUrl="{_xml_escape(row["url"])}"')
        if row["category"]:
            attrs.append(f'category="{_xml_escape(row["category"])}"')
        lines.append("    <outline " + " ".join(attrs) + "/>")
    lines += ["  </body>", "</opml>", ""]
    return Response("\n".join(lines), media_type="text/xml",
                    headers={"Content-Disposition": 'attachment; filename="hermes-newswire.opml"'})


@router.get("/opml/export.json")
def opml_export_json() -> dict[str, Any]:
    """JSON twin of /opml/export.

    The desktop plugin REST bridge (Electron fetchJson) only resolves JSON
    bodies — a text/xml response rejects with "Invalid JSON", so the
    renderer's Export button can't consume the raw route above. This route
    wraps the exact same document for ctx.rest callers.
    """
    return {"xml": opml_export().body.decode("utf-8")}


def _xml_escape(text: str) -> str:
    return (text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
            .replace('"', "&quot;"))


@router.post("/opml/import")
async def opml_import(payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
    xml_text = payload.get("xml")
    if not xml_text and isinstance(payload.get("opml"), str):
        xml_text = payload["opml"]
    if not xml_text or not str(xml_text).strip():
        raise _err(400, "missing_xml", "body must include 'xml' (OPML document text)")
    try:
        root = ET.fromstring(str(xml_text))
    except ET.ParseError as exc:
        raise _err(400, "bad_opml", f"invalid OPML: {exc}") from exc
    entries: list[tuple[str, str, str, str]] = []  # (xmlUrl, title, category, htmlUrl)
    seen_urls: set[str] = set()
    for outline in root.iter("outline"):
        feed_url = (outline.get("xmlUrl") or outline.get("xmlurl") or "").strip()
        if not feed_url or feed_url in seen_urls:
            continue
        if urlsplit(feed_url).scheme not in ALLOWED_SCHEMES:
            continue
        seen_urls.add(feed_url)
        title = (outline.get("title") or outline.get("text") or "").strip()
        category = (outline.get("category") or "").strip()
        html_url = (outline.get("htmlUrl") or outline.get("htmlurl") or "").strip()
        entries.append((feed_url, title, category, html_url))

    added, skipped, errors = [], [], []
    now = _now_iso()
    for feed_url, title, category, html_url in entries:
        with _db() as conn:
            dup = conn.execute("SELECT id FROM sources WHERE feed_url=?", (feed_url,)).fetchone()
            if dup:
                skipped.append(feed_url)
                continue
        # Verify the feed is real and grab its title + first articles.
        try:
            is_feed, feed, _, feed_outcome = await _probe_feed(
                feed_url, trusted=_is_trusted_url(feed_url))
        except Exception as exc:
            errors.append({"feed_url": feed_url, "error": str(exc)[:300]})
            continue
        if not is_feed:
            errors.append({"feed_url": feed_url, "error": "not a feed"})
            continue
        final_title = title or (feed or {}).get("title") or feed_url
        with _db() as conn:
            cur = conn.execute(
                """INSERT INTO sources (name, url, feed_url, enabled, category, created_at, updated_at)
                   VALUES (?,?,?,1,?,?,?)""",
                (final_title, html_url, feed_url, category, now, now),
            )
            source_id = cur.lastrowid
        n = _insert_articles(source_id, feed_url, feed or {"entries": []})
        if feed_outcome is not None:
            with _db() as conn:
                conn.execute(
                    "UPDATE sources SET etag=?, last_modified=?, last_checked_at=?, last_success_at=?, updated_at=? WHERE id=?",
                    (feed_outcome.headers.get("etag") or None, feed_outcome.headers.get("last-modified") or None,
                     now, now, now, source_id),
                )
                _apply_retention(conn)
        added.append({"feed_url": feed_url, "id": source_id, "name": final_title, "articles_added": n})
    return {"added": added, "skipped": skipped, "errors": errors}


@router.post("/discover")
async def discover(payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
    url = str(payload.get("url") or "").strip()
    if not url:
        raise _err(400, "missing_url", "body must include 'url'")
    trusted = _is_trusted_url(url)
    try:
        outcome = await _http_fetch_as(url, trusted=trusted)
    except UnsafeURL as exc:
        # F5: a policy rejection is a client error, not an upstream failure.
        raise _err(400, "unsafe_url", str(exc)) from exc
    except Exception as exc:
        raise _err(502, "fetch_failed", f"could not fetch {url}: {exc}") from exc
    if outcome.status != 200:
        raise _err(502, "fetch_failed", f"HTTP {outcome.status} fetching {url}")

    # The URL itself may BE the feed (pasted feed URL): list it first so the
    # UI can offer it directly instead of only guessing sibling paths.
    ctype_self = outcome.headers.get("content-type", "")
    results = []
    if looks_like_feed(outcome.body, ctype_self):
        try:
            feed_self = parse_feed(outcome.body, ctype_self)
        except (ET.ParseError, ValueError, json.JSONDecodeError):
            pass
        else:
            results.append({"url": url, "is_feed": True,
                            "title": feed_self.get("title"), "format": feed_self.get("format")})
    candidates = discover_in_html(url, outcome.body)
    for cand in candidates[:MAX_DISCOVERY_PROBES]:
        entry: dict[str, Any] = {"url": cand}
        try:
            outcome = await _http_fetch_as(cand, trusted=trusted)
        except Exception as exc:
            entry["is_feed"] = False
            entry["error"] = str(exc)[:300]
            results.append(entry)
            continue
        ctype = outcome.headers.get("content-type", "")
        if outcome.status == 200 and looks_like_feed(outcome.body, ctype):
            entry["is_feed"] = True
            try:
                feed = parse_feed(outcome.body, ctype)
                entry["title"] = feed.get("title")
                entry["format"] = feed.get("format")
            except (ET.ParseError, ValueError, json.JSONDecodeError):
                entry["title"] = None
        else:
            entry["is_feed"] = False
        results.append(entry)
    return {"url": url, "candidates": results}


# ---------------------------------------------------------------------------
# Feed search (Feedly public index — no API key; fallback to discovery)
# ---------------------------------------------------------------------------
FEEDLY_SEARCH = "https://cloud.feedly.com/v3/search/feeds"
MAX_SEARCH_RESULTS = 12


@router.post("/search")
async def search_feeds(payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
    """Search feeds by topic or site name.

    Primary: Feedly's public feed search (no key). Fallback: treat the query
    as a bare hostname (e.g. "arstechnica.com") and run classic discovery on
    https://<query>/. Every candidate feed URL is re-validated through the
    SSRF gate before being returned.
    """
    q = str(payload.get("query") or payload.get("q") or "").strip()
    if not q:
        raise _err(400, "missing_query", "body must include 'query'")

    results: list[dict[str, Any]] = []

    # A URL-ish query skips the index and goes straight to discovery.
    if "://" in q or q.startswith("www.") or "." in q.split()[0] and " " not in q:
        try:
            url = q if "://" in q else f"https://{q}"
            await _assert_configured_url_sync(url)
            disc = await _discover_url(url)
            return {"query": q, "results": disc, "via": "discovery"}
        except UnsafeURL as exc:
            raise _err(400, "unsafe_url", str(exc)) from exc

    # Topic search via Feedly's public index.
    try:
        outcome = await _http_fetch(
            f"{FEEDLY_SEARCH}?{urlencode({'query': q, 'count': MAX_SEARCH_RESULTS, 'locale': 'en'})}"
        )
        if outcome.status == 200:
            doc = json.loads(outcome.body.decode("utf-8", "replace"))
            for r in doc.get("results", [])[:MAX_SEARCH_RESULTS]:
                feed_id = str(r.get("feedId") or "")
                if not feed_id.startswith("feed/"):
                    continue
                feed_url = feed_id[len("feed/"):]
                # Same trust boundary as every other URL we hand the client.
                try:
                    await _assert_public_http_url_sync(feed_url)
                except UnsafeURL:
                    continue
                results.append({
                    "title": strip_html(r.get("title")) or feed_url,
                    "feed_url": feed_url,
                    "website": (r.get("website") or "")[:300],
                    "description": strip_html(r.get("description") or "")[:300],
                    "subscribers": r.get("subscribers") or 0,
                    "language": r.get("language") or "",
                    "icon_url": ((r.get("iconUrl") or "") if await _is_safe_image_url(r.get("iconUrl")) else ""),
                })
    except Exception:
        pass  # index unreachable → fall through to discovery fallback

    if results:
        return {"query": q, "results": results, "via": "feedly"}

    # Fallback: query as bare hostname (e.g. "nasa.gov").
    if "." in q and " " not in q:
        try:
            url = f"https://{q}"
            await _assert_configured_url_sync(url)
            disc = await _discover_url(q if "://" in q else url)
            return {"query": q, "results": disc, "via": "discovery"}
        except UnsafeURL as exc:
            raise _err(400, "unsafe_url", str(exc)) from exc

    return {"query": q, "results": [], "via": "none"}


async def _is_safe_image_url(u: str | None) -> bool:
    if not u:
        return False
    try:
        await _assert_public_http_url_sync(u)
        return True
    except UnsafeURL:
        return False


async def _discover_url(url: str) -> list[dict[str, Any]]:
    """Shared discovery core for /discover and /search (hostname form)."""
    trusted = _is_trusted_url(url)
    try:
        outcome = await _http_fetch_as(url, trusted=trusted)
    except Exception as exc:
        raise _err(502, "fetch_failed", f"could not fetch {url}: {exc}") from exc
    if outcome.status != 200:
        raise _err(502, "fetch_failed", f"HTTP {outcome.status} fetching {url}")
    # The URL itself may BE the feed (pasted feed URL): return it directly
    # instead of guessing sibling paths off its host.
    ctype_self = outcome.headers.get("content-type", "")
    if looks_like_feed(outcome.body, ctype_self):
        try:
            feed_self = parse_feed(outcome.body, ctype_self)
        except (ET.ParseError, ValueError, json.JSONDecodeError):
            pass
        else:
            return [{"url": url, "feed_url": url, "is_feed": True,
                     "title": feed_self.get("title"), "format": feed_self.get("format")}]
    candidates = discover_in_html(url, outcome.body)
    results: list[dict[str, Any]] = []
    for cand in candidates[:MAX_DISCOVERY_PROBES]:
        entry: dict[str, Any] = {"url": cand, "feed_url": cand}
        try:
            outcome = await _http_fetch_as(cand, trusted=trusted)
        except Exception as exc:
            entry["is_feed"] = False
            entry["error"] = str(exc)[:300]
            results.append(entry)
            continue
        ctype = outcome.headers.get("content-type", "")
        if outcome.status == 200 and looks_like_feed(outcome.body, ctype):
            entry["is_feed"] = True
            try:
                feed = parse_feed(outcome.body, ctype)
                entry["title"] = feed.get("title")
                entry["format"] = feed.get("format")
            except (ET.ParseError, ValueError, json.JSONDecodeError):
                entry["title"] = None
        else:
            entry["is_feed"] = False
        results.append(entry)
    return results


# ---------------------------------------------------------------------------
# Open in Hermes preview pane (internal browser)
# ---------------------------------------------------------------------------
@router.post("/preview")
async def open_in_preview(payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
    """Open an article in the desktop's in-app preview pane.

    Emits the same ``preview.open`` gateway event the app's own open_preview
    tool uses (tools/desktop_ui.py emitter), broadcast to live transports so
    it works from a REST context with no turn-bound session. The renderer's
    gate opens the pane for the visible window; never steals focus for
    background content.
    """
    url = str(payload.get("url") or "").strip()
    label = str(payload.get("label") or "").strip()
    if not url:
        raise _err(400, "missing_url", "body must include 'url'")
    try:
        _assert_public_http_url(url)
    except UnsafeURL as exc:
        raise _err(400, "unsafe_url", str(exc)) from exc

    from tui_gateway.server import _broadcast_global_event

    _broadcast_global_event(
        "preview.open", {"url": url, "label": label or url}
    )
    return {"opened": url}


# ---------------------------------------------------------------------------
# Favicon proxy (issue: renderer <img> fetches bypass the pinned transport)
# ---------------------------------------------------------------------------

_ICON_CACHE: dict[str, tuple[float, str | None]] = {}
_ICON_CACHE_LOCK = asyncio.Lock()
# Bound the cache: keys come from the `url` query param (attacker-influenced —
# a malicious feed can rotate unique icon URLs with query nonces), so an
# unbounded map is a slow memory-leak handle. Simple FIFO cap; TTL still
# governs freshness.
_ICON_CACHE_MAX_ENTRIES = 512


def _icon_cache_key(url: str) -> str:
    """Collapse query-noise variants of the same icon to one cache entry."""
    parts = urlsplit(url)
    if not parts.query:
        return url
    keep = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True)
            if k.lower() not in ("utm_source", "utm_medium", "utm_campaign", "utm_content", "utm_term")]
    return urlunsplit((parts.scheme, parts.netloc, parts.path,
                       urlencode(keep), parts.fragment))


@router.get("/icon.json")
async def get_icon(url: str = Query(...)) -> dict[str, Any]:
    """Fetch a remote icon through the SSRF gate + pinned transport and return
    it as a ``data:`` URL.

    Why this exists: favicon URLs are attacker-controlled network input too,
    but the renderer loads them with plain ``<img src>`` — a second, unpinned
    DNS resolution outside the validated transport (independently reported as
    issue #6). The SDK's ``rest`` door is JSON-only, so the bytes ride back
    base64-encoded instead of raw.

    Policy: URL validated by ``_assert_public_http_url`` (which the fetch
    re-validates per hop, pinned to the validated address set), image
    content-type allowlist, 64 KB body cap, and a bounded 24 h TTL cache
    (keys normalized + capped: the URL is attacker-influenced) so the
    marquee's repeated rows do not refetch per render. Failures return
    ``{"data_url": null}`` — the renderer already hides broken images.
    """
    cache_key = _icon_cache_key(url)
    async with _ICON_CACHE_LOCK:
        cached = _ICON_CACHE.get(cache_key)
        if cached and cached[0] > time.time():
            return {"url": url, "data_url": cached[1]}

    try:
        await _assert_public_http_url_sync(url)
    except UnsafeURL as exc:
        raise _err(400, "unsafe_url", str(exc)) from exc

    fetch_error: str | None = None
    try:
        out = await _http_fetch(url, max_bytes=ICON_MAX_BODY_BYTES)
    except UnsafeURL as exc:
        raise _err(400, "unsafe_url", str(exc)) from exc
    except Exception as exc:
        out = None
        # Never raise for a broken icon — but do not swallow the reason either:
        # a silent null here is indistinguishable from a dead source.
        fetch_error = f"{type(exc).__name__}: {exc}"[:200]
        logger.warning("icon proxy fetch failed for %s: %s", url, fetch_error)


    ctype = (out.headers.get("content-type", "") if out else "").split(";")[0].strip().lower()
    data_url: str | None = None
    if (
        out is not None
        and out.status == 200
        and ctype in ICON_ALLOWED_CONTENT_TYPES
        and out.body
        and len(out.body) <= ICON_MAX_BODY_BYTES
    ):
        data_url = f"data:{ctype};base64,{base64.b64encode(out.body).decode('ascii')}"

    # Negative results cache 10× shorter: a transient icon-host blip or a
    # briefly-down backend shouldn't hide an icon for a full day.
    ttl = ICON_NEGATIVE_TTL_SECONDS if data_url is None else ICON_CACHE_TTL_SECONDS
    async with _ICON_CACHE_LOCK:
        if len(_ICON_CACHE) >= _ICON_CACHE_MAX_ENTRIES and cache_key not in _ICON_CACHE:
            # Evict the entries expiring soonest (≈oldest first: positive
            # entries share one TTL, negatives a shorter one) — keeps the map
            # bounded under unique-URL rotation without per-entry bookkeeping.
            for old_key in sorted(_ICON_CACHE, key=lambda k: _ICON_CACHE[k][0])[: max(1, _ICON_CACHE_MAX_ENTRIES // 3)]:
                _ICON_CACHE.pop(old_key, None)
        _ICON_CACHE[cache_key] = (time.time() + ttl, data_url)
    resp: dict[str, Any] = {"url": url, "data_url": data_url}
    if fetch_error:
        resp["error"] = fetch_error
    return resp
# ===========================================================================
# Signal lanes — Hyperliquid trades (public info API, zero keys), opt-in.
# 2026-09-17 build.
# ===========================================================================

_HL_INFO = "https://api.hyperliquid.xyz/info"
# Spot coins that are USD-pegged — valued 1:1 rather than priced off the book.
_HL_STABLES = {"USDC", "USDT", "USDT0", "USDE", "USDH", "DAI"}
_HL_TIMEOUT = 10.0
_hl_state_lock = threading.Lock()  # settings commit and cache publication; never held across await
_hl_cache: dict[str, Any] = {}
_WATCH_CACHE: dict[str, Any] = {"key": None, "re": None}

# Per-coin conviction floor shown next to open positions (a static heuristic;
# no local trading state is read).
_TOKEN_FLOOR = {"BTC": 70, "ETH": 68, "SOL": 55, "HYPE": 40}


def _watch_regex(conn: sqlite3.Connection):
    """Compiled regex over the watchlist setting (word-boundary, case-insensitive).

    Result is cached keyed on the serialized watchlist; None when empty so the
    cheap path stays a falsy check.
    """
    key = json.dumps(get_setting(conn, "watchlist"), sort_keys=True)
    if _WATCH_CACHE["key"] == key:
        return _WATCH_CACHE["re"]
    try:
        words = [str(w).strip() for w in (get_setting(conn, "watchlist") or []) if str(w).strip()]
        r = re.compile(r"\b(" + "|".join(re.escape(w) for w in words) + r")\b", re.IGNORECASE) if words else None
    except Exception:
        r = None
    _WATCH_CACHE.update({"key": key, "re": r})
    return r


def _fmt(v: Any, nd: int = 2) -> float | None:
    if v is None:
        return None
    try:
        return round(float(v), nd)
    except (TypeError, ValueError):
        return None


async def _hl_post(payload: dict[str, Any]) -> Any:
    """POST to the Hyperliquid public info endpoint through the shared SSRF
    seam (validate → pin → connect), so the lane obeys the same gate and
    pinned-IP transport as every feed fetch."""
    out = await _http_post_json(_HL_INFO, payload)
    if out.status != 200:
        raise RuntimeError(f"hyperliquid HTTP {out.status} posting to {_HL_INFO}")
    return json.loads(out.body.decode("utf-8", "replace"))


async def _hl_spot_prices() -> dict[str, float]:
    """{coin: usd} for USDC-quoted spot pairs, from spotMeta + allMids.

    spotMeta.universe entries carry their own mids key in ``name`` ("@1" for
    most pairs, "PURR/USDC" for the legacy one) and name their tokens by index
    (``tokens[0]`` base, ``tokens[1]`` quote). The quote must be USDC; the base
    token's name is the balance coin. Only called when a NON-stable spot
    balance exists — a wallet holding just USDC should not pay two extra API
    calls to learn that $1 == $1.
    """
    out: dict[str, float] = {}
    try:
        meta = await _hl_post({"type": "spotMeta"})
        mids = await _hl_post({"type": "allMids"})
    except Exception:
        return out
    tokens = [t for t in ((meta or {}).get("tokens") or []) if isinstance(t, dict)]
    by_index = {t.get("index"): t for t in tokens}
    usdc_idx = next((i for i, t in by_index.items()
                     if str(t.get("name") or "").upper() == "USDC"), None)
    if usdc_idx is None:
        usdc_idx = next((tokens.index(t) for t in tokens
                         if str(t.get("name") or "").upper() == "USDC"), None)
    for u in ((meta or {}).get("universe") or []):
        if not isinstance(u, dict):
            continue
        pair_tokens = u.get("tokens") or []
        if len(pair_tokens) != 2 or pair_tokens[1] != usdc_idx:
            continue
        base = by_index.get(pair_tokens[0]) or {}
        coin = str(base.get("name") or "").upper()
        px = _fmt((mids or {}).get(str(u.get("name") or "")), 8)
        if coin and px:
            out[coin] = px
    return out


def _hl_position_row(p: dict[str, Any], dex: str | None) -> dict[str, Any] | None:
    try:
        szi = float(p.get("szi") or 0)
    except (TypeError, ValueError):
        return None
    if abs(szi) < 1e-12:
        return None
    entry = float(p.get("entryPx") or 0)
    upnl = float(p.get("unrealizedPnl") or 0)
    mark = float(p.get("positionValue") or 0) / abs(szi) if abs(szi) > 1e-12 else 0.0
    upnl_pct = (upnl / (abs(szi) * entry)) * 100 if entry else 0.0
    liq = float(p.get("liquidationPx") or 0)
    liq_pct = (abs(mark - liq) / mark) * 100 if mark else None
    lev = p.get("leverage")
    if isinstance(lev, dict):
        lev = lev.get("value")
    return {
        "coin": p.get("coin"),
        "dex": dex,
        "side": "LONG" if szi > 0 else "SHORT",
        "size": abs(szi),
        "entry_px": _fmt(entry),
        "mark_px": _fmt(mark, 4),
        "upnl": _fmt(upnl),
        "upnl_pct": _fmt(upnl_pct),
        "liq_px": _fmt(liq),
        "liq_pct": _fmt(liq_pct),
        "lev": _fmt(lev),
        "margin_used": _fmt(p.get("marginUsed")),
    }


def _hl_identity(settings: dict[str, Any]) -> tuple[str, int]:
    addr = str(settings.get("hl_address") or "").strip()
    return (addr.lower() if re.fullmatch(r"0x[0-9a-fA-F]{40}", addr) else "",
            settings[_HL_ADDRESS_REVISION])


def _hl_empty(error: str) -> dict[str, Any]:
    return {"ok": False, "error": error, "positions": [], "spot": [], "fills": [],
            "account_value": None, "withdrawable": None, "fetched_at": _now_iso()}


async def _hl_fetch(addr: str) -> dict[str, Any]:
    try:
        chs = await _hl_post({"type": "clearinghouseState", "user": addr, "dex": ""})
        positions = [_hl_position_row(p.get("position") or {}, None)
                     for p in (chs.get("assetPositions") or [])]
        positions = [p for p in positions if p]
        warnings: list[str] = []

        # HIP-3 builder DEXs margin independently (TradeXYZ, Felix, Ventuals,
        # Kinetiq, Paragon...) — merge every clearinghouse so a held builder
        # position never silently vanishes from the lane. Partial failures are
        # surfaced in ``warnings`` instead of disappearing.
        try:
            dexes = await _hl_post({"type": "perpDexs"})
        except Exception as exc:  # noqa: BLE001 — lane still renders
            dexes = []
            warnings.append(f"perpDexs: {type(exc).__name__}: {exc}"[:200])
        for d in (dexes or []):
            if not isinstance(d, dict):
                continue
            dex = d.get("name")
            if not dex:
                continue
            try:
                dchs = await _hl_post({"type": "clearinghouseState", "user": addr, "dex": dex})
            except Exception as exc:  # noqa: BLE001
                warnings.append(f"dex {dex}: {type(exc).__name__}: {exc}"[:200])
                continue
            for p in (dchs.get("assetPositions") or []):
                row = _hl_position_row(p.get("position") or {}, dex)
                if row:
                    positions.append(row)

        ms = chs.get("marginSummary") or {}
        account_value = _fmt(ms.get("accountValue"))
        withdrawable = _fmt(ms.get("withdrawable"))

        spot_bal: list[dict[str, Any]] = []
        try:
            spot = await _hl_post({"type": "spotClearinghouseState", "user": addr})
            for b in (spot.get("balances") or []):
                try:
                    total = float(b.get("total") or 0)
                except (TypeError, ValueError):
                    continue
                if total > 0:
                    spot_bal.append({"coin": b.get("coin"), "total": _fmt(total, 6)})
        except Exception as exc:  # noqa: BLE001
            warnings.append(f"spot state: {type(exc).__name__}: {exc}"[:200])

        # Cross-ledger total. Hyperliquid keeps perp margin and spot cash in TWO ledgers:
        # `marginSummary.accountValue` is perp equity only and reads $0 on a funded-but-flat
        # account, so the lane needs the spot leg valued and added — otherwise the ticker
        # shows "$0" for an account that plainly holds cash.
        spot_rows: list[dict[str, Any]] = []
        spot_value = 0.0
        prices: dict[str, float] = {}
        if any(str(b.get("coin") or "").upper() not in _HL_STABLES for b in spot_bal):
            prices = await _hl_spot_prices()
            if not prices:
                warnings.append("spot prices unavailable; non-stable spot balances are unpriced")
        for b in spot_bal:
            coin = str(b.get("coin") or "")
            amt = float(b.get("total") or 0)
            px = 1.0 if coin.upper() in _HL_STABLES else prices.get(coin)
            usd = round(amt * px, 2) if px else None          # unpriced coin: reported, not zeroed silently
            if usd is not None:
                spot_value += usd
            spot_rows.append({"coin": coin, "total": b.get("total"), "usd": usd, "priced": px is not None})

        fill_rows: list[dict[str, Any]] = []
        try:
            fills = await _hl_post({"type": "userFills", "user": addr})
            for f in (fills or [])[:5]:
                fill_rows.append({
                    "coin": f.get("coin"), "dir": f.get("dir"),
                    "sz": _fmt(f.get("sz"), 6), "px": _fmt(f.get("px"), 4),
                    "time": f.get("time"),
                })
        except Exception as exc:  # noqa: BLE001
            warnings.append(f"fills: {type(exc).__name__}: {exc}"[:200])

        # Conviction is a static per-coin floor; no private position-monitor
        # state is read from disk.
        for p in positions:
            coin = p.get("coin") or ""
            p["conviction"] = _TOKEN_FLOOR.get(coin)

        return {
            "ok": True, "error": None,
            "fetched_at": _now_iso(),
            "account_value": account_value,            # perp leg only (kept for compatibility)
            "spot_value": round(spot_value, 2),        # spot leg in USD
            "total_value": round((account_value or 0.0) + spot_value, 2),   # what the lane shows
            "withdrawable": withdrawable,
            "positions": positions,
            "spot": spot_rows or spot_bal,
            "fills": fill_rows,
            "warnings": warnings,
        }
    except Exception as exc:  # noqa: BLE001 — lane never fails the page
        return _hl_empty(str(exc)[:300])


@router.get("/trades")
async def trades_lane() -> dict[str, Any]:
    with _hl_state_lock:
        with _db() as conn:
            settings = all_settings(conn)
        identity = _hl_identity(settings)
        addr, revision = identity
        scope = {"address": addr, "address_revision": revision}
        if _hl_cache.get("identity") != identity:
            _hl_cache.clear()
        if not addr:
            return {**_hl_empty("no_hl_address"), **scope}
        interval = max(15, int(settings["hl_poll_interval"] or 60))
        if _hl_cache and datetime.now(timezone.utc).timestamp() - _hl_cache["fetched_at"] < interval:
            return _hl_cache["snapshot"]

    result = await _hl_fetch(addr)
    with _hl_state_lock:
        with _db() as conn:
            current = _hl_identity(all_settings(conn))
        # Address alone is insufficient: A → B → A invalidates the first A.
        if current != identity:
            return {**_hl_empty("hl_address_changed"), **scope}
        if result["ok"]:
            snapshot = {**result, **scope}
            _hl_cache.update(identity=identity, snapshot=snapshot, fetched_at=datetime.now(timezone.utc).timestamp())
            return snapshot
        if _hl_cache.get("identity") == identity:
            return {**_hl_cache["snapshot"], "ok": False, "error": result["error"]}
        return {**result, **scope}


# ===========================================================================
# Telegram channel sources (kind='telegram') — free t.me/s preview scrape.
# Public channel preview page (https://t.me/s/<username>) renders recent posts
# as HTML WITHOUT login: each message carries data-post="<user>/<id>",
# <time datetime="ISO">, and a .tgme_widget_message_text block. Zero creds,
# zero cost, no X API. Refresh branch in refresh_source().
# ===========================================================================
_TG_PREVIEW_NAME = "Telegram Channel"   # feed.get("format") label


def _tg_username(feed_url: str) -> str:
    return urlsplit(feed_url).path.rstrip("/").split("/")[-1] or ""


def _parse_telegram_preview(username: str, body: bytes) -> list[dict[str, Any]]:
    """Parse a t.me/s/<username> preview page into plugin entry dicts.

    Message boundaries come from consecutive ``data-post`` markers so each
    block reliably holds that message's own ``<time datetime>`` (a naive
    fixed-width window misses it on long posts and silently yields NULL).
    """
    txt = body.decode("utf-8", "replace")
    markers = list(re.finditer(r'data-post="([^"/]+)/(\d+)"', txt))
    entries: dict[str, dict[str, Any]] = {}
    for i, m in enumerate(markers):
        chan, mid = m.group(1), m.group(2)
        start = m.start()
        end = markers[i + 1].start() if i + 1 < len(markers) else min(len(txt), start + 16000)
        block = txt[start:end]
        pub = None
        tm = re.search(r"<time datetime=\"([^\"]+)\"", block)
        if tm:
            pub = tm.group(1).replace("Z", "+00:00")
        text = ""
        tmm = re.search(r"tgme_widget_message_text[^>]*>(.*?)</div>", block, re.S)
        if tmm:
            text = strip_html(tmm.group(1))
        text = _WS_RE.sub(" ", text).strip()
        # Skip pure media / sticker noise and non-post wrappers.
        if not text or text.startswith(("t.me/", "Join Channel")):
            continue
        guid = f"tg-{chan.lower()}-{mid}"
        entries[guid] = {
            "guid": guid,
            "link": f"https://t.me/{chan}/{mid}",
            "title": text[:180] or "(telegram message)",
            "summary": text[:2000],
            "author": username,
            "published": pub,
        }
    return sorted(entries.values(), key=lambda e: int(e["guid"].rsplit("-", 1)[-1]), reverse=True)


async def _refresh_telegram_source(source_id: int, row: sqlite3.Row) -> dict[str, Any]:
    """Fetch t.me/s preview, parse posts, insert via the shared dedup ladder."""
    username = _tg_username(row["feed_url"])
    now = _now_iso()

    def _fail(msg: str) -> dict[str, Any]:
        with _db() as conn:
            conn.execute(
                "UPDATE sources SET last_checked_at=?, last_error=?, error_count=error_count+1, updated_at=? WHERE id=?",
                (now, msg[:500], now, source_id),
            )
        return {"source_id": source_id, "ok": False, "error": msg[:500]}

    if not username:
        return _fail("telegram source needs feed_url like https://t.me/s/<username>")
    try:
        outcome = await _http_fetch(row["feed_url"], headers={"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36"})
    except Exception as exc:
        return _fail(f"fetch failed: {exc}")
    if outcome.status != 200:
        return _fail(f"HTTP {outcome.status} fetching {row['feed_url']}")

    entries = _parse_telegram_preview(username, outcome.body)
    added = _insert_articles(source_id, row["feed_url"], {"title": row["name"] or username, "entries": entries})
    with _db() as conn:
        if added:
            conn.execute("UPDATE sources SET articles_ever = articles_ever + ? WHERE id=?", (added, source_id))
        conn.execute(
            """UPDATE sources SET last_checked_at=?, last_success_at=?, last_error=NULL,
               error_count=0, updated_at=? WHERE id=?""",
            (now, now, now, source_id),
        )
        _apply_retention(conn)
    return {
        "source_id": source_id,
        "ok": True,
        "added": added,
        "format": "telegram",
        "preview_posts": len(entries),
    }
