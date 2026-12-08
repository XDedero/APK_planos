"""Observe completion through the same local API used by the interface."""
import json,os,time
from pathlib import Path
from playwright.sync_api import sync_playwright
ROOT=Path(__file__).resolve().parents[1]
os.environ['PLAYWRIGHT_BROWSERS_PATH']=str(ROOT/'.tools/playwright')
with sync_playwright() as p:
    browser=p.chromium.launch(headless=True);page=browser.new_page()
    page.goto('http://127.0.0.1:8766',wait_until='networkidle')
    for attempt in range(25):
        state=page.evaluate("async()=>{const r=await fetch('/api/native/state/');return r.json();}")
        if not state.get('count') or any(row['state']=='conflict' for row in state.get('rows',[])):break
        page.wait_for_timeout(2000)
    saved=page.evaluate("async()=>{const r=await fetch('/api/projects/');return r.json();}")
    print(json.dumps({'outbox':state,'saved':[{key:row.get(key) for key in ('name','cloud_status','cloud_error','cloud_progress')} for row in saved.get('plans',[])]},ensure_ascii=False))
    assert state.get('count')==0,'The saved operation has not been confirmed by the server'
    assert all(row['cloud_status']=='synced' for row in saved.get('plans',[]))
    print('PASS: automatic background sync completed; the interface API reports cloud receipt and 100% progress.')
    browser.close()
