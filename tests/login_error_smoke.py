from pathlib import Path
import os,json
from playwright.sync_api import sync_playwright
ROOT=Path(__file__).resolve().parents[1]
os.environ['PLAYWRIGHT_BROWSERS_PATH']=str(ROOT/'.tools/playwright')
with sync_playwright() as p:
    browser=p.chromium.launch(headless=True)
    page=browser.new_page()
    page.goto('http://127.0.0.1:8766',wait_until='networkidle')
    result=page.evaluate('''async()=>{const r=await fetch('/api/auth/login/',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({username:'android-nonexistent-test',password:'not-a-real-password'})});return {status:r.status,type:r.headers.get('Content-Type'),body:(await r.text()).slice(0,500)}}''')
    print(json.dumps(result,ensure_ascii=False))
    assert result['status']==401 and 'application/json' in result['type']
    browser.close()
