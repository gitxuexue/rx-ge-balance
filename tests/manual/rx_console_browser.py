"""Actual app templates and route fixture, synthetic-only. Local loopback."""
import os, sys, threading, time, json
from datetime import datetime, timedelta, timezone
from contextlib import ExitStack
from pathlib import Path
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from playwright.sync_api import sync_playwright
from unittest.mock import AsyncMock
import uvicorn
from tests.test_rx_admin_boundary import AdminFixture, ADMIN
from app.core.log_privacy import credential_ref
ROOT=Path(__file__).resolve().parents[2]
CHROME=os.getenv("RX_CHROME_PATH")
OUT=Path(os.getenv("RX_CONSOLE_SCREENSHOTS", str(ROOT/"files"))).resolve()
OUT.mkdir(parents=True,exist_ok=True)
port=int(os.getenv("RX_CONSOLE_TEST_PORT","18766"))
base=f"http://127.0.0.1:{port}"
with ExitStack() as stack:
    templates=Jinja2Templates(directory=str(ROOT/"app/templates"))
    templates.env.globals["static_url"]=lambda path:"/static/"+path
    fixture=AdminFixture(stack,templates=templates)
    fixture.app.mount("/static",StaticFiles(directory=str(ROOT/"app/static")),name="static")
    fixture.key_manager.get_keys_by_status.return_value={"valid_keys": {"synthetic-alpha":0,"synthetic-beta":0,"synthetic-gamma":0},"invalid_keys":{"synthetic-delta":3}}
    fixture.stats.get_api_usage_stats.return_value={period:{"total":total,"success":success,"failure":total-success} for period,total,success in (("calls_1m",4,4),("calls_1h",72,67),("calls_24h",248,225),("calls_month",1684,1592))}
    now=datetime.now(timezone.utc)
    fixture.stats.get_api_call_details.side_effect=lambda period:[{"timestamp":(now-timedelta(minutes=54-idx*5)).isoformat(),"status":"success" if j%5!=0 else "failure","model":"gemini-demo","key":credential_ref("synthetic-alpha"),"status_code":200 if j%5!=0 else 429,"latency_ms":180+j*7} for idx,n in enumerate([3,5,4,8,6,8,5,4,9,7,4,3]) for j in range(n)]
    fixture.stats.get_attention_keys_last_24h.return_value=[{"key":credential_ref("synthetic-alpha"),"status_code":429,"count":5}]
    config=uvicorn.Config(fixture.app,host="127.0.0.1",port=port,log_level="error",access_log=False)
    server=uvicorn.Server(config)
    t=threading.Thread(target=server.run,daemon=True);t.start()
    for _ in range(100):
        if server.started:break
        time.sleep(.05)
    assert server.started
    with sync_playwright() as p:
        browser=p.chromium.launch(executable_path=CHROME,headless=True,args=["--no-sandbox"])
        results=[]
        for width,height in [(1440,900),(390,844)]:
            ctx=browser.new_context(viewport={"width":width,"height":height},device_scale_factor=1,locale="zh-CN")
            external=[]; errors=[]; failures=[]; calls=[]
            def route(r):
                if not r.request.url.startswith(base+"/"):
                    external.append(r.request.url);r.abort()
                else:r.continue_()
            ctx.route("**/*",route)
            page=ctx.new_page()
            page.on("pageerror",lambda e:errors.append(str(e)))
            page.on("response",lambda r:failures.append(f"{r.status} {r.url.split(base)[-1]}") if r.status>=400 and r.url.startswith(base) else None)
            page.on("request",lambda r:calls.append((r.method,r.url.split(base)[-1])))
            page.goto(base+"/");page.locator("#auth-token").wait_for()
            page.wait_for_timeout(450)
            assert page.title()=="管理员登录 · RX Balance"
            assert page.evaluate("document.documentElement.scrollWidth <= innerWidth"),"login overflow"
            if width==1440:page.screenshot(path=str(OUT/"rx-console-login.png"))
            page.locator("#auth-token").fill(ADMIN);page.locator("#auth-form button").click();page.wait_for_url(base+"/keys")
            page.wait_for_function("typeof Chart === 'function' && Chart.getChart(document.getElementById('apiStatsChart'))")
            page.wait_for_timeout(600)
            for path, label in [("/keys","监控总览"),("/logs","诊断日志"),("/config","网关配置")]:
                if path!="/keys":
                    page.locator(f'.rx-nav a[href="{path}"]').click();page.wait_for_url(base+path);page.wait_for_timeout(500)
                assert page.locator('[aria-current="page"]').inner_text().strip()==label
                assert page.locator("h1").inner_text().strip()==label
                overflow=page.evaluate("({scroll:document.documentElement.scrollWidth,width:innerWidth})")
                results.append({"width":width,"path":path,"overflow":overflow["scroll"]-overflow["width"]})
                if path=="/keys":
                    page.locator("#chartBtn8h").click()
                    page.wait_for_timeout(250)
                    assert page.evaluate("!!Chart.getChart(document.getElementById('apiStatsChart'))")
                    page.locator("#chartBtn1h").click();page.wait_for_timeout(850)
                    assert page.locator(".stat-value").first.inner_text()=="4"
                    if width==1440:page.screenshot(path=str(OUT/"rx-console-desktop.png"))
                    else:page.screenshot(path=str(OUT/"rx-console-mobile.png"))
                if path=="/logs":
                    page.locator("#errorCodeSearch").fill("429")
                    page.locator("#searchBtn").click();page.wait_for_timeout(250)
                    if width==1440:page.screenshot(path=str(OUT/"rx-console-diagnostics.png"))
                if path=="/config":
                    page.locator('[data-tab="model"]').click();page.wait_for_timeout(250)
                    assert page.locator('[data-tab="model"]').evaluate("el=>el.classList.contains('active')")
                    if width==1440:
                        page.wait_for_timeout(3100);page.screenshot(path=str(OUT/"rx-console-config.png"))
            page.locator(".rx-logout").click();page.wait_for_url(base+"/")
            assert not failures,failures
            assert all(r["overflow"]==0 for r in results),results
            assert not external,external
            assert not errors,errors
            assert not any("/api/version/check" in u for _,u in calls),calls
            print(json.dumps({"width":width,"local_response_errors":failures,"page_errors":errors,"external":external,"chart":True,"logout":True},ensure_ascii=False))
            ctx.close()
        browser.close()
        print("LAYOUTS",json.dumps(results,ensure_ascii=False))
    server.should_exit=True
    t.join(5)
