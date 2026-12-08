from pathlib import Path
import os
from playwright.sync_api import sync_playwright
ROOT=Path(__file__).resolve().parents[1]
os.environ['PLAYWRIGHT_BROWSERS_PATH']=str(ROOT/'.tools/playwright')
output=ROOT/'.private/screenshots';output.mkdir(parents=True,exist_ok=True)
with sync_playwright() as p:
    browser=p.chromium.launch(headless=True)
    context=browser.new_context(viewport={'width':390,'height':844},device_scale_factor=1)
    page=context.new_page();errors=[]
    page.on('pageerror',lambda error:errors.append(str(error)))
    page.goto('http://127.0.0.1:8766',wait_until='networkidle',timeout=60000)
    assert page.locator('#loginForm').count()==1
    assert page.locator('#registrationCompany').count()==1
    assert page.evaluate('typeof window.planosNative.bridge')=='function'
    assert page.evaluate('document.documentElement.scrollWidth <= window.innerWidth+2')
    page.screenshot(path=str(output/'android-local-mobile.png'),full_page=True)
    print('JavaScript errors:',errors)
    assert not errors
    page.set_viewport_size({'width':1365,'height':900})
    page.screenshot(path=str(output/'android-local-desktop.png'),full_page=True)
    print('PASS: same HTML/CSS at mobile and desktop widths, native adapter loaded, no JavaScript exceptions.')
    browser.close()
