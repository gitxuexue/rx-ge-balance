# RX Balance

<img src="app/static/icons/rx-mark.svg" width="68" height="68" alt="RX Balance" />

**Gemini Gateway Flight Deck — make API behavior visible before you deploy.**

[中文](README_ZH.md) · [Flight Deck guide](README-FLIGHT-DECK.md) · [License](LICENSE)

A local-first, noncommercial gateway experiment for Gemini and OpenAI-compatible applications. RX Balance brings a bilingual, interactive failure lab and explicit request-delivery behavior to the gateway experience.

![RX Balance Flight Deck displaying a simulated rate-limit event](files/rx-flight-deck-preview-en.png)

## Try it in 30 seconds

```sh
git clone --branch rx-flight-deck https://github.com/gitxuexue/rx-ge-balance.git
cd rx-ge-balance
python flightdeck.py
```

Open **http://127.0.0.1:8766**. Python 3.11+ is enough; no dependencies, account, API key or model request. Switch between English and Chinese and explore five scenarios: normal response, 429 rate limit, 503 unavailable, authentication failure and interrupted stream.

The Flight Deck shows **synthetic**, repeatable events rather than real provider traffic. It is a learning and diagnostic surface, not a live dashboard.

## Gateway console

![RX Balance console with illustrative request counts and trend chart](files/rx-console-desktop.png)

*Actual management template, populated with synthetic test data. [Sign-in](files/rx-console-login.png) · [Mobile](files/rx-console-mobile.png) · [Diagnostics](files/rx-console-diagnostics.png) · [Configuration](files/rx-console-config.png).*

The management console has its own RX identity, a responsive navigation rail, request trends, credential status, metadata-only diagnostics and grouped configuration. Chart and icon assets are bundled locally; system fonts require no CDN. Development preview `0.1.0.dev1`.

To try the real gateway locally (development only), use an isolated virtual environment and a new SQLite database. Set separate random administrator and client tokens, keep provider pools empty until you explicitly configure your own authorized credentials, then run:

```sh
python -m venv .venv
# Activate the new virtual environment for your shell.
pip install -r requirements.txt
cp .env.example .env
# Edit .env: DATABASE_TYPE=sqlite, SQLITE_DATABASE=rx-local.db,
# AUTH_TOKEN and ALLOWED_TOKENS (JSON array) must be different,
# API_KEYS=[] and VERTEX_API_KEYS=[] for a provider-free startup.
python -m uvicorn app.main:app --host 127.0.0.1 --port 8000 --no-access-log
```

Open `http://127.0.0.1:8000` for admin sign-in. No upstream model should be called until you explicitly send an authorized request. For MySQL, the Compose definition builds this checkout locally (not an upstream image); supply your own database credentials. A full application startup, new SQLite database, management login, logout and empty-pool 503 have been tested with network access blocked. MySQL and real provider routes have not yet been end-to-end validated.

## What makes RX Balance different?

| Layer | What it provides |
| --- | --- |
| Flight Deck | Interactive, bilingual failure scenarios and an explainable response timeline |
| Gateway boundary | Sanitized provider status; valid `Retry-After` is retained |
| Request delivery | Separate Gemini, Vertex and paid-image credential selection; one attempt, no automatic substitution after failure |
| Streaming | Explicit provider completion; truncation or malformed frames fail without replay; client cancellation closes the stream |
| Inline media | Chat conversion accepts bounded PNG, JPEG, and WebP data URLs; does not fetch remote image URLs |
| Files | Mandatory per-client ownership on native Gemini file routes and references; opaque resumable sessions |
| Administration | Separate client and administrator credentials, expiring server-side sessions, same-origin mutations |
| Diagnostics | Credential references and normalized status metadata; no durable request bodies |
| Startup | Separate process liveness and initialization readiness checks |
| Protocols | Inherited Gemini, OpenAI-compatible and Vertex Express chat adapters; targeted regression checks |

The design keeps ordinary gateway execution deterministic. Agent frameworks may eventually assist with optional diagnostic explanations, not control credentials or reissue failed generation requests.

An empty or quarantined credential pool returns 503 without sending a provider request. Confirmed 401 failures quarantine the affected credential in memory; rate limits and temporary/resource-level failures do not. Manual administrator reset re-enables it; configuration refresh preserves failures for unchanged keys. No scheduled key probes. Vertex Express dynamic model discovery currently returns 501 rather than using the wrong provider credential. Native Gemini streams require explicit candidate completion (or prompt blocking); OpenAI-compatible streams require the upstream `[DONE]` marker. A broken stream returns a terminal error, not a fabricated completion.

Native Files requests authenticate with the same gateway client credential on every start, chunk, status, metadata, listing, deletion and chat reference. The returned upload URL contains only a local session ID; send the credential again in `x-goog-api-key` (or `key`). Sessions expire in one hour and cannot be replayed after finalization. Multiple file references must belong to the same client and provider credential; unknown, expired or foreign references do not fall back to another credential. Unbound records must be uploaded again. New file ownership records store a credential fingerprint; old token-bound records remain readable by their original client. This is not encrypted provider-key storage.

## Administrator and client API

For the real gateway, configure different strong random values in `AUTH_TOKEN` (administrator only) and `ALLOWED_TOKENS` (client API only). Empty or shared admin credentials do not permit administration. Existing installations with a blank or shared database admin can recover by setting a distinct startup `AUTH_TOKEN`; existing distinct database admin settings retain priority. Use the login page on the same origin. A bounded server-side session expires, is revoked on logout, and is refreshed when the admin credential changes. The admin credential is write-only in configuration responses. Native key maintenance requires that session and uses JSON bodies for individual verify/reset operations, not credential-bearing URLs. Cookie-authenticated mutations require same-origin requests; CORS is disabled by default (optional exact startup-environment `API_CORS_ORIGINS`, no credentialed CORS). Use a single gateway process and HTTPS/trusted proxy configuration for non-local deployments. Gateway credentials and historical database records still need protected storage.

## Minimal diagnostic records

New request and error records store stable SHA-256 credential references (`rx-key-v1:…`), bounded model/operation labels, status and timing, not reusable provider keys, raw errors or request bodies. The error list and details project legacy records into that same metadata view without selecting their old prompt/error text or rewriting the database. Search by the full credential reference; an old raw-key record can be correlated when the key is still configured. Administrative key operations and stats accept references (or currently configured keys in private JSON bodies); no raw key is placed in a stats or delete URL. The attention list copies a reference, not a credential. Database errors are shown as unavailable, not zero activity. Historical database rows and operational provider secrets still require protected storage; references are not encryption.

## Engineering

```
Flight Deck (offline)         Gateway (FastAPI)
  synthetic scenarios         router / auth
  deterministic decisions        ↓
  bilingual UI                delivery boundary
                                 ↓
                               provider adapter
```

Local targeted tests with FastAPI, HTTPX and python-multipart. SQLAlchemy, databases and aiosqlite enable the disposable SQLite contract; Jinja2 enables template rendering tests:

```sh
python -m unittest discover -s tests -q
```

Optional real Chromium console regression: install Playwright, use its Chromium or set `RX_CHROME_PATH`, and run `PYTHONPATH=. python tests/manual/rx_console_browser.py`. Synthetic data only; no external requests. Once the gateway dependencies are installed, `python tests/manual/rx_gateway_smoke.py` verifies the actual application using a disposable SQLite database and blocked networking.

The gateway is under active development. Remaining outbound URL paths, legacy and provider-secret storage, actual provider/SDK integration, end-to-end disconnect behavior and full protocol compatibility remain release gates. The simulator can be used independently today. See the [current Flight Deck scope](README-FLIGHT-DECK.md) for what is implemented and what remains.

## Credits and license

RX Balance is an independently maintained **derivative** of [Gemini Balance](https://github.com/snailyp/gemini-balance) by snailyp and its contributors. It incorporates and modifies the upstream gateway; the original source, Git history and attribution are retained. Upstream baseline: [v2.2.8 source](https://github.com/snailyp/gemini-balance/tree/5512f7ff218a85970ecb643e2d04e44e7de96efd). For inherited installation and configuration details, see the [original upstream documentation](https://github.com/snailyp/gemini-balance/blob/5512f7ff218a85970ecb643e2d04e44e7de96efd/README.md).

Licensed under [CC BY-NC 4.0](LICENSE). Noncommercial use only. This project is not affiliated with or endorsed by Google or the original maintainers.
