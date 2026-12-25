"""RX Flight Deck: deterministic, local-only Gemini gateway decision lab.

Only synthetic records are used. No provider traffic, environment variables,
credentials, request bodies, live telemetry, automatic retries or key rotation.
Requires Python 3.11+ standard library. Run: python flightdeck.py
"""
from __future__ import annotations

import argparse
import json
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit


@dataclass(frozen=True)
class Scenario:
    id: str
    title: tuple[str, str]
    finding: tuple[str, str]
    policy: tuple[str, str]
    status: str
    outcome: str
    latency_ms: int
    retry_after_s: int | None
    retry_budget: int
    events: tuple[tuple[int, str, str], ...]

    def payload(self) -> dict:
        return {
            "id": self.id,
            "title": {"en": self.title[0], "zh": self.title[1]},
            "finding": {"en": self.finding[0], "zh": self.finding[1]},
            "policy": {"en": self.policy[0], "zh": self.policy[1]},
            "status": self.status, "outcome": self.outcome,
            "latency_ms": self.latency_ms,
            "retry_after_s": self.retry_after_s,
            "manual_retry_budget": self.retry_budget,
            "attempts": 1, "automatic_retries": 0, "key_changes": 0,
            "trace": [{"at_ms": at, "en": en, "zh": zh} for at, en, zh in self.events],
        }


SCENARIOS = (
    Scenario(
        "healthy", ("Healthy request", "正常请求"),
        ("200 · Completed", "200 · 正常完成"),
        ("Return the response. No retry or key change.",
         "直接返回响应，无需重试或切换密钥。"),
        "200", "complete", 186, None, 0,
        ((0, "Accept synthetic request", "接收合成请求"),
         (12, "Policy permits one attempt", "策略允许一次调用"),
         (186, "Complete · response delivered", "完成 · 已返回响应")),
    ),
    Scenario(
        "rate_limit", ("Rate limited", "触发限额"),
        ("429 · Retry-After: 60 s", "429 · Retry-After：60 秒"),
        ("Stop now; honor the simulated 60-second Retry-After. A later caller "
         "may retry only after the cooldown and within authorized project limits. "
         "Never switch keys or projects to bypass the limit.",
         "立即停止，遵守模拟 Retry-After 的 60 秒冷却时间。冷却结束且符合已授权项目限额后，"
         "才可由调用方再次发起请求；不切换密钥或项目绕过限额。"),
        "429", "wait", 92, 60, 0,
        ((0, "Accept synthetic request", "接收合成请求"),
         (12, "One attempt in authorized scope", "授权范围内仅一次调用"),
         (92, "429 received · stop", "收到 429 · 停止"),
         (92, "Cooldown instruction: 60 s", "冷却指令：60 秒")),
    ),
    Scenario(
        "server_error", ("Upstream unavailable", "上游服务异常"),
        ("503 · Service unavailable", "503 · 服务不可用"),
        ("Stop this attempt. If no output was emitted and the caller explicitly "
         "approves, at most one later retry may be considered after backoff within "
         "the same authorized scope. No automatic retry is executed.",
         "停止本次调用。如果尚未输出任何内容且调用方明确批准，可在退避后于同一授权范围内"
         "考虑至多一次后续重试。本演练不执行自动重试。"),
        "503", "review", 410, None, 1,
        ((0, "Accept synthetic request", "接收合成请求"),
         (12, "Attempt permitted", "允许一次调用"),
         (410, "503 received · stop", "收到 503 · 停止"),
         (410, "Bounded manual review required", "要求有限的人工重试审核")),
    ),
    Scenario(
        "invalid_auth", ("Invalid authorization", "授权无效"),
        ("401 · Authentication failed", "401 · 认证失败"),
        ("Stop without a retry. Check the intended authorization locally; do not "
         "expose secrets or probe other accounts.",
         "立即停止，不重试。在本地核对预期授权，不展示秘密或探测其他账号。"),
        "401", "stop", 44, None, 0,
        ((0, "Accept synthetic request", "接收合成请求"),
         (44, "Invalid authorization · terminate", "授权无效 · 终止"),
         (44, "No further attempts", "不进行额外尝试")),
    ),
    Scenario(
        "stream_partial", ("Interrupted stream", "流式响应中断"),
        ("200 · Partial output, then disconnect", "200 · 部分输出后发生断开"),
        ("Mark the result incomplete. Never replay a stream once output has "
         "been emitted; doing so could duplicate content or charges.",
         "标记结果为不完整。一旦流已输出内容便不重播，以避免重复内容或费用。"),
        "200", "partial", 780, None, 0,
        ((0, "Accept synthetic request", "接收合成请求"),
         (140, "First output delivered", "已交付首段输出"),
         (780, "Stream interrupted", "流式响应中断"),
         (780, "Mark incomplete · do not replay", "标记不完整 · 不重播")),
    ),
)


def snapshot() -> dict:
    rows = [s.payload() for s in SCENARIOS]
    outcomes = {r["outcome"]: 0 for r in rows}
    for row in rows:
        outcomes[row["outcome"]] += 1
    return {
        "source": "synthetic", "scenarios": rows,
        "aggregate": {
            "scenarios": len(rows), "attempts": sum(r["attempts"] for r in rows),
            "automatic_retries": sum(r["automatic_retries"] for r in rows),
            "key_changes": sum(r["key_changes"] for r in rows),
            "outcomes": outcomes,
        },
    }


PAGE = r"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><meta name="color-scheme" content="dark"><title>RX Flight Deck — Decision Lab</title>
<style>
:root{--bg:#0c1420;--panel:#13202e;--line:#2a3a4c;--text:#e9f2fa;--muted:#a5b7c9;--cyan:#70e5d5;--amber:#ffca79;--red:#ff9a9f;--blue:#94b8ff;--radius:22px}*{box-sizing:border-box}body{margin:0;background:radial-gradient(1000px 550px at 0 0,#1b3444 0,transparent 70%),var(--bg);font:15px/1.6 system-ui,-apple-system,BlinkMacSystemFont,"Segoe UI",sans-serif;color:var(--text)}main{max-width:1130px;padding:30px 26px 46px;margin:auto}header{display:flex;align-items:center;justify-content:space-between;gap:16px}.brand{display:flex;align-items:center;gap:11px;font-weight:800;letter-spacing:.02em}.logo{width:34px;height:34px;display:grid;place-items:center;border-radius:11px;background:#1b4e52;color:var(--cyan);border:1px solid #437774;font-size:18px}.locale{background:var(--panel);border:1px solid var(--line);border-radius:10px;padding:3px;display:flex}.locale button{font:inherit;cursor:pointer;color:var(--muted);border:0;background:transparent;padding:6px 11px;border-radius:7px}.locale button[aria-pressed=true]{background:#2e4858;color:white}.hero{padding:49px 0 27px;max-width:790px}.eyebrow{color:var(--cyan);font-size:12px;font-weight:800;letter-spacing:.14em;text-transform:uppercase}.hero h1{font-size:clamp(34px,5.5vw,59px);line-height:1.1;margin:10px 0 13px;letter-spacing:-.04em}.hero p{font-size:17px;max-width:690px;color:var(--muted);margin:0}.note{color:var(--muted);border:1px solid var(--line);background:#111e29;border-radius:12px;padding:11px 15px;display:flex;align-items:center;gap:10px;margin-bottom:24px;font-size:13px}.note b{color:var(--cyan)}.signal{height:9px;width:9px;border-radius:50%;background:var(--cyan);box-shadow:0 0 9px #70e5d570;flex-shrink:0}.metrics{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:13px;margin-bottom:26px}.metric{background:var(--panel);border:1px solid var(--line);border-radius:17px;padding:15px 17px}.metric strong{display:block;font-size:30px;line-height:1.3;letter-spacing:-.04em;font-variant-numeric:tabular-nums}.metric span{color:var(--muted);font-size:12px}.metric:last-child strong,.metric:nth-child(3) strong{color:var(--cyan)}.layout{display:grid;grid-template-columns:310px 1fr;gap:17px;align-items:start}.panel{border:1px solid var(--line);background:var(--panel);border-radius:var(--radius);padding:21px}.section-label{font-size:11px;letter-spacing:.12em;font-weight:800;color:var(--muted);text-transform:uppercase;margin:0 0 13px}.scenario{width:100%;text-align:left;border:1px solid transparent;background:transparent;cursor:pointer;color:var(--text);border-radius:12px;padding:11px 10px;display:flex;align-items:flex-start;gap:11px;font:inherit;margin:0 0 4px;min-height:66px}.scenario:hover{background:#172d3c}.scenario[aria-pressed=true]{border-color:#457b80;background:#1c3540}.status{min-width:47px;text-align:center;background:#263749;color:var(--blue);border-radius:8px;padding:4px 8px;font:bold 12px/1.5 ui-monospace,monospace}.status.complete{color:var(--cyan);background:#1a3c3d}.status.wait,.status.review{color:var(--amber);background:#453322}.status.stop,.status.partial{color:var(--red);background:#42323e}.sc-title{font-weight:700;display:block;font-size:14px}.sc-sub{font-size:11px;color:var(--muted);display:block;overflow-wrap:anywhere}.detail h2{font-size:26px;margin:0 0 7px;line-height:1.25}.detail-meta{display:flex;gap:9px;flex-wrap:wrap;align-items:center;color:var(--muted);font-size:12px;margin-bottom:17px}.pill{border:1px solid #355162;background:#192e3b;color:var(--cyan);border-radius:100px;font-weight:700;padding:3px 10px}.pill.wait,.pill.review{color:var(--amber);background:#382d25;border-color:#67503a}.pill.stop,.pill.partial{color:var(--red);background:#39303c;border-color:#68434d}.policy{padding:18px 20px;background:#101b26;border:1px solid var(--line);border-radius:15px;margin-bottom:20px}.policy h3{font-size:16px;margin:0 0 7px;color:var(--text)}.policy p{margin:0;color:var(--muted)}.detail-grid{display:grid;grid-template-columns:repeat(3,1fr);gap:10px;margin-bottom:21px}.stat{border:1px solid var(--line);border-radius:12px;padding:10px 11px;min-width:0}.stat strong{display:block;font-size:21px;font-variant-numeric:tabular-nums}.stat span{color:var(--muted);display:block;font-size:11px}.trace{margin:0;padding:0;list-style:none}.trace li{display:grid;grid-template-columns:15px 68px 1fr;align-items:start;gap:10px;position:relative;min-height:48px}.trace li:before{content:"";background:#589a9c;width:9px;height:9px;border:2px solid #9df0e5;border-radius:50%;margin-top:7px;z-index:1}.trace li:not(:last-child):after{position:absolute;content:"";left:6px;top:17px;height:calc(100% - 10px);border-left:1px dashed #42606c}.trace time{font:600 12px/2.1 ui-monospace,monospace;color:var(--cyan)}.trace span{font-size:14px;overflow-wrap:anywhere}.foot{margin-top:21px;color:var(--muted);font-size:12px}button:focus-visible{outline:2px solid var(--cyan);outline-offset:2px}#error{color:var(--red)}@media(max-width:800px){main{padding:21px 15px 32px}.hero{padding-top:36px}.layout{grid-template-columns:1fr}.metrics{grid-template-columns:repeat(2,minmax(0,1fr))}.panel{padding:16px}.scenario{min-height:59px}.detail-grid{gap:6px}.stat{padding:8px}.stat strong{font-size:18px}.trace li{grid-template-columns:15px 58px 1fr}.locale button{padding:6px 9px}}@media(prefers-reduced-motion:reduce){*{scroll-behavior:auto!important}}
</style></head>
<body><main><header><div class="brand"><div aria-hidden="true" class="logo"><svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 128 128" width="34" height="34"><rect width="128" height="128" rx="30" fill="#101f2d"/><path d="M25 91V37h27c13 0 21 7 21 18S65 73 52 73H40l23 18" fill="none" stroke="#e5f1f4" stroke-width="10" stroke-linecap="round" stroke-linejoin="round"/><path d="m80 41 24 46m0-46L80 87" stroke="#70e5d5" stroke-width="9" stroke-linecap="round"/><circle cx="105" cy="25" r="5" fill="#ffca79"/></svg></div> RX Balance · Flight Deck</div><div class="locale" role="group" aria-label="Language"><button type="button" id="en" aria-pressed="true">EN</button><button type="button" id="zh" aria-pressed="false">中文</button></div></header>
<section class="hero"><div id="eyebrow" class="eyebrow"></div><h1 id="hero"></h1><p id="lead"></p></section><div class="note"><div class="signal"></div><span id="note"></span></div><div id="error" role="status"></div><section class="metrics" id="metrics" aria-label="Synthetic aggregate"></section><div class="layout"><nav class="panel"><h2 id="scenario-label" class="section-label"></h2><div id="scenarios"></div></nav><section id="detail" aria-label="Decision details" class="panel detail" aria-live="polite"><div id="case-label" class="section-label"></div><h2 id="finding"></h2><div class="detail-meta"><span id="outcome" class="pill"></span><span id="meta"></span></div><div class="policy"><h3 id="policy-label"></h3><p id="policy"></p></div><div id="case-metrics" class="detail-grid"></div><h3 id="trace-label" class="section-label"></h3><ol id="trace" class="trace"></ol></section></div><footer id="foot" class="foot"></footer></main>
<script>
'use strict';
const lex={
  en:{eyebrow:'LOCAL DECISION LAB / SYNTHETIC DATA',hero:'Understand every gateway decision.',lead:'Walk through five request outcomes and see when to complete, wait, review or stop. An offline teaching dashboard, not a live control plane.',note:'Offline simulation · No provider calls, credentials, or real request data.',scenario:'Choose a scenario',case:'Policy inspection',policy:'What should happen',trace:'Explainable event timeline',cases:'Synthetic cases',attempts:'Simulated attempts',retries:'Automatic retries',changes:'Key changes',retryAfter:'Retry-After',budget:'Manual retry budget',foot:'All timings and outcomes are illustrative fixtures. This is not operational telemetry and does not execute any retry or countdown.',auth:'Decision: ',complete:'Complete',wait:'Wait',review:'Manual review',stop:'Stop',partial:'Incomplete',error:'Unable to load synthetic fixtures.'},
  zh:{eyebrow:'本地决策实验室 / 合成数据',hero:'读懂网关的每一次决策。',lead:'演练五类请求结果，理解何时完成、等待、审核或终止。这是一座离线教学控制台，而非实时控制平面。',note:'离线模拟 · 无供应商调用、凭据或真实请求数据。',scenario:'选择故障情景',case:'策略检查',policy:'应当如何处理',trace:'可解释事件时间轴',cases:'合成情景',attempts:'模拟调用次数',retries:'自动重试',changes:'密钥切换',retryAfter:'Retry-After 冷却',budget:'人工重试建议上限',foot:'所有时长和结果均为示例数据，不是运行遥测；本工具不会实际重试或执行冷却倒计时。',auth:'决策：',complete:'完成',wait:'等待',review:'人工审核',stop:'终止',partial:'不完整',error:'无法加载合成情景。'}
};
let language='en', selected='healthy', model=null;
const by=id=>document.getElementById(id);
const el=(tag,cls,txt)=>{const n=document.createElement(tag);if(cls)n.className=cls;if(txt!==undefined)n.textContent=txt;return n;};
const stat=(cls,val,label)=>{const n=el('div',cls);n.append(el('strong','',val),el('span','',label));return n};
function render(){
  const l=lex[language];
  document.documentElement.lang=language==='zh'?'zh-Hans':'en';
  by('en').setAttribute('aria-pressed',String(language==='en'));
  by('zh').setAttribute('aria-pressed',String(language==='zh'));
  ['eyebrow','hero','lead','note','foot'].forEach(k=>by(k).textContent=l[k]);
  ['scenario','case','policy','trace'].forEach(k=>by(k+'-label').textContent=l[k]);
  if(!model)return;
  const a=model.aggregate, row=model.scenarios.find(x=>x.id===selected);
  by('metrics').replaceChildren(stat('metric',a.scenarios,l.cases),stat('metric',a.attempts,l.attempts),stat('metric',a.automatic_retries,l.retries),stat('metric',a.key_changes,l.changes));
  const nav=model.scenarios.map(s=>{const b=el('button','scenario');b.type='button';b.setAttribute('aria-pressed',String(s.id===selected));b.dataset.id=s.id;const desc=el('span','');desc.append(el('span','sc-title',s.title[language]),el('span','sc-sub',l[s.outcome]+' · '+s.latency_ms+' ms'));b.append(el('span','status '+s.outcome,s.status),desc);b.addEventListener('click',()=>{selected=s.id;render();const active=by('scenarios').querySelector('[data-id="'+s.id+'"]');active.focus({preventScroll:true});});return b;});
  by('scenarios').replaceChildren(...nav);
  by('finding').textContent=row.finding[language];by('policy').textContent=row.policy[language];
  by('outcome').className='pill '+row.outcome;by('outcome').textContent=l.auth+l[row.outcome];by('meta').textContent=row.latency_ms+' ms';
  by('case-metrics').replaceChildren(stat('stat',row.attempts,l.attempts),stat('stat',row.retry_after_s===null?'—':row.retry_after_s+' s',l.retryAfter),stat('stat',row.manual_retry_budget,l.budget));
  const events=row.trace.map(x=>{const li=el('li','');li.append(el('time','',x.at_ms+' ms'),el('span','',x[language]));return li;});by('trace').replaceChildren(...events);
}
by('en').onclick=()=>{language='en';render();};by('zh').onclick=()=>{language='zh';render();};
render();fetch('/api/scenarios',{cache:'no-store',credentials:'omit',redirect:'error'}).then(r=>{if(!r.ok)throw Error('fixtures');return r.json();}).then(data=>{if(data.source!=='synthetic')throw Error('fixtures');model=data;render();}).catch(()=>{by('error').textContent=lex[language].error;});
</script></body></html>"""


class Handler(BaseHTTPRequestHandler):
    """GET-only service; no request/URL logging or data retention."""

    server_version = "RXFlightDeck/1.0"
    sys_version = ""

    def log_message(self, fmt, *args):
        return

    def _send(self, code: int, content_type: str, body: bytes):
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy",
                         "default-src 'none'; script-src 'unsafe-inline'; "
                         "style-src 'unsafe-inline'; connect-src 'self'; "
                         "base-uri 'none'; frame-ancestors 'none'; form-action 'none'")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _route(self):
        try:
            url = urlsplit(self.path)
        except ValueError:
            return self._send(400, "text/plain; charset=utf-8", b"Invalid request")
        if url.scheme or url.netloc or url.query or url.fragment:
            return self._send(400, "text/plain; charset=utf-8", b"Invalid request")
        if url.path == "/":
            return self._send(200, "text/html; charset=utf-8", PAGE.encode())
        if url.path == "/api/scenarios":
            return self._send(200, "application/json; charset=utf-8",
                              json.dumps(snapshot(), ensure_ascii=False).encode())
        return self._send(404, "text/plain; charset=utf-8", b"Not found")

    do_GET = _route
    do_HEAD = _route

    def do_POST(self):
        self._send(405, "text/plain; charset=utf-8", b"Read-only simulation")


def create_server(port: int = 8766) -> ThreadingHTTPServer:
    """Bind loopback only; a test may pass port 0 for an ephemeral listener."""
    return ThreadingHTTPServer(("127.0.0.1", port), Handler)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=8766, help="local HTTP port")
    args = parser.parse_args()
    with create_server(args.port) as server:
        print(f"RX Flight Deck (synthetic) — http://127.0.0.1:{server.server_port}")
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass


if __name__ == "__main__":
    main()
