# RX Balance · Gemini Gateway Flight Deck

**Gemini-first · Local-first · Explainable gateway experiments**

RX Balance is an independent, noncommercial derivative of [Gemini Balance](https://github.com/snailyp/gemini-balance) by snailyp. This branch keeps the original attribution, CC BY-NC 4.0 license and upstream API implementation. The fork's main branch remains an upstream mirror.

## Try the dashboard without a key

```sh
python flightdeck.py
# Open http://127.0.0.1:8766 in your browser
```

Python 3.11+; no third-party packages, credentials, model calls or external assets. The dashboard is **an offline simulator using synthetic events**, not live provider telemetry. Explore success, rate limit, service unavailable, authentication failure and interrupted streams; switch between English and Chinese. The simulator never rotates credentials, sends a provider request or automatically retries.

## Gateway reliability

The branch adds explicit blank-token rejection and constant-time credential comparison, and separates startup readiness from process liveness. `/health` reports core initialization and scheduler status; `/health/live` reports process liveness without provider traffic.

The gateway now reports provider HTTP failures using sanitized error messages, preserves valid Retry-After headers, and sends one attempt per generation request instead of automatically switching credentials. If a stream fails after its first frame, it emits a terminal error frame instead of replaying the request. The four chat adapter stream paths are covered by deterministic fake-provider tests.

```sh
# Offline simulator only
python -m unittest tests.test_flightdeck -v
# With FastAPI and httpx for isolated gateway regression tests
python -m unittest tests.test_rx_security tests.test_rx_readiness tests.test_rx_delivery -v
```

## What comes next

The upstream proxy data plane is not represented as production-hardened. Remaining work includes authentic resource ownership, safe secret storage and redaction across logs and persistence, strict outbound URL policy, and comprehensive protocol, cancellation, and persistence verification. These are release gates before exposing the real gateway publicly. An optional read-only diagnostic MCP interface or agent-based explanation layer will be considered only when it adds value beyond deterministic diagnostics. Provider quotas and access rules must be respected.

基于 Gemini Balance 的非商业特色分支。双语离线演练无需密钥，不会访问模型供应商，不会自动重试或切换凭据。实际生产网关的安全改造与完整协议兼容验证仍需逐步完成；请勿把合成演练统计当作真实请求数据。

License: [CC BY-NC 4.0](LICENSE). Original upstream and contributors retain attribution.
