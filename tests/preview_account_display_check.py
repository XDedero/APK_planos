"""Read-only check through the user's normally authenticated local preview."""
from pathlib import Path
import os
from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parents[1]
os.environ['PLAYWRIGHT_BROWSERS_PATH'] = str(ROOT / '.tools/playwright')
with sync_playwright() as p:
    browser = p.chromium.launch(headless=True)
    page = browser.new_page(viewport={'width': 1365, 'height': 900})
    errors = []
    page.on('pageerror', lambda exc: errors.append(str(exc)))
    page.goto('http://127.0.0.1:8766/administracion/', wait_until='networkidle')
    page.locator('[data-tab="users"]').wait_for()
    result = page.evaluate('''async () => {
      const response = await fetch('/api/administration/');
      const data = await response.json();
      return {status: response.status, error: data.error,
        users: (data.users || []).map(u => ({name: u.name, first_name: u.first_name,
          last_name: u.last_name, username: u.username}))};
    }''')
    assert result['status'] == 200, result
    assert result['users'], 'Expected registered users in the active company'
    for user in result['users']:
        expected = (' '.join([user['first_name'] or '', user['last_name'] or ''])).strip()
        assert user['name'] == (expected or user['username']), user
    page.locator('[data-tab="users"]').click()
    page.wait_for_function("document.querySelectorAll('#userRows strong').length > 0")
    headings = page.locator('#userRows strong').all_text_contents()
    assert headings == [u['name'] for u in result['users']], (headings, result)
    assert page.get_by_role('button', name='Este dispositivo', exact=True).count() == 0
    assert not errors, errors
    print('PASS: user headings match real names; no extra device launcher; no JavaScript exceptions.')
    print('Names displayed:', ', '.join(headings))
    browser.close()
