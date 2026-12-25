# RX Balance · Gemini Gateway Flight Deck

**Gemini-first · Local-first · Explainable gateway experiments**

RX Balance is a local-first, noncommercial gateway experiment with a bilingual interactive Flight Deck. See [credits and source provenance](README.md#credits-and-license).

## Try the dashboard without a key

```sh
python flightdeck.py
# Open http://127.0.0.1:8766 in your browser
```

Python 3.11+; no third-party packages, credentials, model calls or external assets. The dashboard is **an offline simulator using synthetic events**, not live provider telemetry. Explore success, rate limit, service unavailable, authentication failure and interrupted streams; switch between English and Chinese. The simulator never rotates credentials, sends a provider request or automatically retries.

## Gateway reliability

The branch separates administrator and client credentials, rejects blank or shared administrator credentials, and provides expiring server-side administration sessions with same-origin mutations. See [administrator and client API](README.md#administrator-and-client-api). It also separates startup readiness from process liveness. `/health` reports core initialization and scheduler status; `/health/live` reports process liveness without provider traffic.

The gateway now reports provider HTTP failures using sanitized error messages, preserves valid Retry-After headers, and sends one attempt per generation request instead of automatically switching credentials. If a stream fails after its first frame, it emits a terminal error frame instead of replaying the request. The four chat adapter stream paths are covered by deterministic fake-provider tests. Credential selection is bounded and pool-specific; confirmed HTTP 401 quarantines the selected credential, while 429/403 do not. Blank and unavailable pools fail before transport. Native Gemini completion and OpenAI-compatible DONE markers are validated; early EOF is a failure, and disconnect closes a prefetched stream. There are no scheduled key probes.

```sh
# Offline simulator only
python -m unittest tests.test_flightdeck -v
# With FastAPI, httpx and python-multipart for isolated gateway regression tests
python -m unittest tests.test_rx_security tests.test_rx_readiness tests.test_rx_delivery tests.test_rx_access_logs tests.test_rx_image_boundary tests.test_rx_file_access tests.test_rx_admin_boundary tests.test_rx_log_privacy tests.test_key_redaction -v
```

## Inline image boundary

The OpenAI-to-Gemini message converter uses inline PNG, JPEG or WebP base64 data URLs (up to 12 MiB per image). Structured or image-mode markdown remote image URLs return a clear 400 instead of being downloaded by the gateway. Oversized data returns 413. Ordinary text remains text. Media signatures are checked but are not full image decoding. Other outbound request paths still require review.

## What comes next

The gateway console uses the same RX brand with responsive navigation, local Chart.js and icon assets, and no startup update requests. Its local startup with a fresh SQLite database, admin login/logout and no-provider 503 was verified with networking blocked. The proxy data plane is not represented as production-hardened. Native Gemini file ownership and resumable upload isolation have targeted regression tests. New diagnostic records store credential references and status metadata only; old rows are projected without exposing historical request or error text. A disposable SQLite and real template rendering regression verify this boundary. Remaining work includes protection of operational and historical database secrets, remaining outbound URL policy, and complete live provider/SDK, MySQL, protocol and end-to-end cancellation verification. These are release gates before exposing the real gateway publicly. An optional read-only diagnostic MCP interface or agent-based explanation layer will be considered only when it adds value beyond deterministic diagnostics. Provider quotas and access rules must be respected.

RX Balance 是一个非商业网关特色项目。双语离线演练无需密钥，不会访问模型供应商，不会自动重试或切换凭据。实际生产网关的安全改造与完整协议兼容验证仍需逐步完成；请勿把合成演练统计当作真实请求数据。

License: [CC BY-NC 4.0](LICENSE). Original upstream and contributors retain attribution.
