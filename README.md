![Hermes Newswire](docs/banner.png)

# Hermes Newswire

[Newswire hero illustration](assets/hermes-newswire-hero.webp)

[![](https://img.shields.io/badge/X-%40tonysimons_-1DA1F2?style=for-the-badge&logo=x&logoColor=white)](https://x.com/tonysimons_)
[![Support the Project](https://img.shields.io/badge/Support_the_Project-X%20Money-black?style=for-the-badge&logo=x&logoColor=white)](https://x.com/tonysimons_)
[![](https://img.shields.io/badge/tonysimons.dev-111827?style=for-the-badge&logo=googlechrome&logoColor=white)](https://tonysimons.dev)
[![License: MIT](https://img.shields.io/badge/license-MIT-6c63ff?style=for-the-badge)](LICENSE)
[![Tests](https://img.shields.io/badge/tests-179%20passed-brightgreen?style=for-the-badge)](#test--verify)
[![Zero API keys](https://img.shields.io/badge/zero-API%20keys-00d26a?style=for-the-badge)](#security)
[![No LLM tokens](https://img.shields.io/badge/routine%20ops-no%20model%20tokens-00d26a?style=for-the-badge)](#security)

A breaking-news ticker plugin for [Hermes Desktop](https://hermes-agent.nousresearch.com) — a thin, continuously scrolling newswire strip docked just above the statusbar, backed by a model-free RSS/Atom/JSON-Feed engine.

```
NEWSWIRE ◆ Hacker News: Why is Google still serving dodgy ads? · 56m ◆ The Verge: Apple is reportedly working on… · 14m ◆ …
```

## What it is

- **Bottom ticker strip** — a 28–40px pane docked to the workspace's bottom edge (above the statusbar, never covering it). Continuous marquee, hover-pause, clickable headlines that open in your default browser, source + relative age per story, reduced-motion fallback (static rotating headline), keyboard accessible.
- **Newswire page** (`/newswire`, sidebar row, ⌘K commands) — Latest list with search/filter/unread/mark-read, Sources management with feed discovery (paste `https://www.theverge.com`, get its feed), Settings.
- **Zero LLM usage** — feed retrieval, parsing, dedup, storage, and rendering consume no model tokens and need no API keys.
- **Offline-friendly** — SQLite cache keeps the ticker alive when the network is down; refresh resumes silently on reconnect.

## Install (unified plugin)

Newswire v0.1.1 requires Hermes Agent 1.1.2 or newer for the Python SDK entry point.

```bash
git clone https://github.com/tony-simons-aiowa/hermes-newswire ~/.hermes/plugins/hermes-newswire/
# enable the backend (plugins.enabled must be a real YAML list):
#   edit ~/.hermes/config.yaml → plugins: enabled: [- hermes-newswire]
# restart the desktop's serve child (or restart Hermes Desktop) so the
# backend mounts; the renderer half is lifted automatically:
#   ~/.hermes/desktop-plugins/hermes-newswire/plugin.js
```

Verify: `Mounted plugin API routes: /api/plugins/hermes-newswire/` in `~/.hermes/logs/agent.log`.

### Install & security scan (FAQ)

`hermes plugins install` runs a security scan. This plugin installs with a
**caution** verdict: the scan deliberately inspects test files (hostile
fixtures prove the SSRF gate rejects `file://` and loopback URLs — see
`tests/test_engine.py`, `tests/test_http.py`) and README install commands
(`git clone`, `~/.hermes/config.yaml`). None of it is runtime behavior.

- **CLI:** the installer prints the findings and asks `Install anyway?
  [y/N]` — answer `y` (or run `hermes plugins install <repo> --force`).
  `dangerous` verdicts are never installable; caution is a confirm gate.
- **Desktop/dashboard Plugins page:** the GUI has **no review prompt** —
  the install endpoint accepts no decision callback, so a caution verdict
  is refused outright with the full findings list. Use the CLI for the
  interactive confirm (upstream gap; see TROUBLESHOOTING).

## Troubleshooting

**"Settings does nothing" / "clicking a starter feed does nothing"**
The page needs the plugin backend. Checks, in order:
1. Is the plugin in `plugins.enabled` in `~/.hermes/config.yaml`?
2. Did the serve child restart *after* install? (`hermes gateway restart`,
   or restart Hermes Desktop). The ticker can render from cache while the
   management API 404s.
3. Open Settings or Sources: a red banner now names the exact failure and
   the fix. Starter-feed clicks surface the backend's error inline
   (e.g. `VentureBeat AI could not be added: HTTP 429 fetching …` — some
   publishers bot-block the first fetch; try again or use Discover).

**Installing reports `Security scan blocked plugin install`** — see the
install FAQ above; confirm through the CLI prompt.

## Layout

```
plugin.yaml         unified plugin manifest
__init__.py         empty Python SDK Plugin (no core agent capabilities)
dashboard/          backend  (FastAPI router → /api/plugins/hermes-newswire/)
  manifest.json     name/label/version/api pointer
  plugin_api.py     feed engine, SQLite store, refresh loop, routes
desktop/            renderer (plain ESM plugin.js, loaded uncompiled)
tests/              pytest suite (fixtures only — no live sites)
```

## Supported formats & discovery

RSS 2.0, RSS 1.0/RDF, Atom, JSON Feed. Discovery: `<link rel="alternate">` tags first, then well-known paths (`/feed`, `/rss.xml`, `/atom.xml`, …). Direct feed URLs skip discovery.

## Security

Source URLs are untrusted by default: HTTP(S) only, no non-public addresses (including literal and legacy IP spellings and DNS answers), and redirects are validated per hop (max 3). Requests have a 5s connect / 15s total timeout and a 5 MB body cap. Feed HTML is stripped before storage, and OPML import validates each feed URL.

For self-hosted feeds, list exact `host:port` entries in `<Hermes root>/state/newswire/trusted_endpoints.txt` (shared across profiles; see [`trusted_endpoints.txt.example`](trusted_endpoints.txt.example)). A portless entry matches only the URL scheme's default port. A fetch or discovery started from an allowlisted URL may use the local exception on a redirect hop or discovered feed candidate **only if that target also matches the allowlist**. A request started from an unlisted URL cannot gain the exception through a redirect or discovery. Targets not eligible for the exception must pass the normal public-IP checks. When the exception applies, all resolved IPs must be loopback or in the supported IPv4 private / IPv6 unique-local ranges; link-local and metadata addresses remain blocked. Connections still use validated-IP pinning. No telemetry or secrets required.

**Favicons are proxied** (`GET /icon.json?url=…`): the backend fetches icons
through the public-IP SSRF gate (no trusted-endpoint exception on icon fetches)
with validated-IP pinning and returns a
base64 data URL (image content-type allowlist, 64 KB cap, 24 h TTL cache,
failures return `data_url: null` plus an `error` reason — never raw bytes).
The renderer's `<img>` tags therefore never resolve attacker-controlled
hostnames directly; the desktop SDK exposes no raw-byte door a plugin could
use to fetch binaries itself (upstream seam gap worth closing generically).

## Settings

Ticker enabled · scroll speed · **text size 9–20px** (strip height follows) · pause on hover · show source · relative time · only-unread · max article age · max headlines · refresh interval (30s–24h, default 5min). Conditional GETs (ETag/Last-Modified → 304) keep polling cheap.

## State storage

The newswire database and settings live at `<Hermes root>/state/newswire/newswire.db`, shared across profiles (Hermes sets `HERMES_HOME` to a profile directory in agent/cron sessions; the plugin resolves the shared root instead so the ticker does not go blank when the profile changes). A database created by an earlier build inside a profile directory is not migrated automatically — copy it to the shared path if you want that history.

## Signal lanes (2026-09-17 desktop build)

The ticker has two lanes: **news** (on by default) and **trades** (off by default — enable it after entering your own Hyperliquid address). Lane toggles, watchlist, HL address, notification and pin settings live in Settings → Signal lanes / Signals.

- **Trades lane (opt-in)** — Hyperliquid snapshot via the public info API (zero keys): open positions with uPnL/lev/liq-distance, or *Flat · acct $X · last fill* when flat. Includes HIP-3 builder clearinghouses (`perpDexs` merge). Set `hl_address` and turn on the trades lane to see it in the ticker. The open **Trades tab** can poll even when the ticker trades lane is off. With an address set, either view polls the same backend query every 45s while active; neither polls for trades without an address. `hl_poll_interval` is the backend's snapshot freshness window (default 60s), not a timer for outbound requests. The tab's Refresh button rechecks the backend and may still receive a fresh cached snapshot. Changing or clearing the address clears the previous snapshot; a failed refresh can show the last successful snapshot only if the wallet selection is unchanged. Requests use the same SSRF gate and pinned-IP transport as feeds.
- **Alert pins** — high-severity items (watchlist matches) pin as a `⚠ n` chip instead of scrolling past.
- **Watchlist lens** — keyword watchlist (empty by default): matched headlines are accent-highlighted in the strip, listed in the Watchlist tab, and can fire a desktop notification when `notify_on_watch` is enabled.
- **Ask Hermes (bonus)** — ⌘K *Newswire: Ask Hermes About Last Item*, plus right-click / long-press on any lane item: sends a context-aware prompt to the focused chat (`prompt.submit`).

### New backend routes

| Route | Purpose |
|---|---|
| `GET /trades` | Cached HL snapshot (positions across dexes, spot, fills) |
| `GET /articles?watch=1` / `?severity=high` | Watchlist / severity filters; every article gains `watch` + `severity` |

### New settings

`ticker_lanes {news,trades}` (default: news on, trades off) · `hl_address` (0x + 40 hex; empty by default) · `hl_poll_interval` (15–3600s) · `watchlist` (string list; empty by default) · `notify_on_watch` (bool; default false) · `pins_enabled` (bool; default true)

## Telegram channel sources (v0.3.0-dev, 2026-09-17)

Free X alternative: public Telegram channels via their **`t.me/s/<username>` preview page** — no credentials, no API cost (X's API went pay-per-use, $0.005/post read). Channels render recent posts as HTML with `data-post` IDs + ISO timestamps; the backend scrapes + parses them into normal articles, so everything the ticker supports (read state, watchlist highlight, pins, Ask-Hermes) works on TG posts.

- **Add one in the UI**: Settings → Latest/Sources → paste `https://t.me/<user>` or `https://t.me/s/<user>` — instant add (kind auto-detected). Or `POST /sources {kind: "telegram", feed_url: "https://t.me/s/<user>"}`.
- Works for channels that expose the public preview widget. If a channel has preview disabled the page returns no posts and the source stays quiet — pick a different channel.
- Per-source `refresh_interval` default 900s to be polite to t.me; first refresh ingests ~10–20 recent posts, dedup holds thereafter (stale posts older than `max_article_age_hours` are pruned by retention as usual).

## Test & verify

```bash
env -u PYTHONPATH ~/.hermes/hermes-agent/venv/bin/python -m pytest tests/ -q
node --check desktop/plugin.js
node tests/ui/esm-render.mjs        # stateless render smoke (26 checks)
node tests/ui/interaction.mjs       # stateful interaction tests (46 checks)
```

## Agent-friendly development

Coding agents (Hermes, Codex, Claude Code, Cursor, …) start with the root
[`AGENTS.md`](AGENTS.md) — architecture map, critical invariants, exact
verification commands, and a definition of done. The deep reference is
[`docs/AGENT_GUIDE.md`](docs/AGENT_GUIDE.md) (data flow, security model,
safe-change recipes).

Quick gates before any PR: `env -u PYTHONPATH <hermes-venv>/bin/python -m pytest tests/ -q` ·
`node --check desktop/plugin.js` · `hermes plugins manifest . --check` ·
`hermes plugins validate . --require-sdk --json`.

## Status

v0.1.1 replaces the legacy Python registration stub with a Python SDK entry point. The dashboard API (apart from the reported version), stored data, and Desktop renderer are unchanged.
