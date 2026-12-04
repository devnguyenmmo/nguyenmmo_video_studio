"""Run: python tools/check_ui.py. Local templates/assets, mocked API; no real account actions."""
import json
from pathlib import Path
from jinja2 import Environment, FileSystemLoader
from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parent.parent
USER = dict(id=1, username='UI test', role='admin', remaining=10, reserved=0, used=0)
CONFIG = dict(accounts=[], workers=1, videos_per_muse=1, count=1, size=320, columns=0, prompt='')
env = Environment(loader=FileSystemLoader(ROOT / 'templates'), autoescape=True)
env.globals.update(url_for=lambda endpoint, filename: '/static/' + filename, can_use=lambda feature: True)
html = env.get_template('index.html').render(current_user=USER, csrf_token='ui-test')


def run():
    with sync_playwright() as p:
        browser = p.chromium.launch()
        page = browser.new_page(viewport={'width': 1440, 'height': 1000})
        errors = []
        page.on('pageerror', lambda error: errors.append(str(error)))
        def route(request):
            path = request.request.url.split('ui.test', 1)[1].split('?', 1)[0]
            if path == '/':
                request.fulfill(body=html, content_type='text/html')
            elif path.startswith('/static/'):
                file = ROOT / path.lstrip('/')
                request.fulfill(body=file.read_bytes(), content_type='text/css' if file.suffix == '.css' else 'application/javascript')
            elif path == '/api/jobs':
                request.fulfill(json=dict(jobs=[], config=CONFIG, user=USER, workflow_multi_prompt=True))
            elif path == '/api/config':
                request.fulfill(json=CONFIG)
            elif path == '/api/workflows/rules':
                request.fulfill(json={'image': '', 'video': ''})
            elif path.startswith('/api/'):
                request.fulfill(json=dict(jobs=[], voices=[], rules={}, ok=True))
            else:
                request.fulfill(status=404)
        page.route('**/*', route)
        page.goto('http://ui.test/')
        page.wait_for_timeout(700)
        print('ERRORS', errors)
        for width in (1440, 390, 320):
            page.set_viewport_size({'width': width, 'height': 900})
            for panel in ('workspace', 'workflow-panel', 'image-workspace', 'prompt-workspace', 'audio-workspace', 'image-edit-workspace', 'history-panel', 'accounts-panel'):
                page.evaluate('(panel) => selectTab(document.querySelector(`[aria-controls="${panel}"][role="tab"]`))', panel)
                page.wait_for_timeout(400)
                result = page.evaluate('''() => ({width: innerWidth, scroll: document.documentElement.scrollWidth,
                    overflow: [...document.querySelectorAll('body *')].filter(e => {
                        const r=e.getBoundingClientRect(); return r.width && r.right>innerWidth+2 && getComputedStyle(e).position!=='fixed';
                    }).slice(0,8).map(e=>e.id || e.className)})''')
                assert result['scroll'] <= width, (panel, result)
        page.set_viewport_size({'width': 1440, 'height': 1000})
        page.evaluate("selectTab(document.getElementById('accounts-tab'))")
        calls = []
        def login_route(route):
            body = route.request.post_data_json
            calls.append((route.request.url, body))
            if body.get('email') == 'fail@example.com':
                route.fulfill(status=400, json={'error': 'Test failure'})
            else:
                route.fulfill(status=202, json={'status': 'otp_required', 'message': 'Test OTP'})
        page.route('**/api/accounts/login-email', login_route)
        page.locator('#login-email-list').fill('first@example.com\nfail@example.com\nFIRST@example.com')
        page.locator('#send-otp-btn').click()
        page.wait_for_function("!document.getElementById('send-otp-btn').disabled")
        assert len(calls) == 2
        assert page.locator('#login-email-list').input_value() == 'fail@example.com'
        row = page.locator('#otp-queue tr').first
        row.locator('button').click()
        row.locator('input').fill('abc123')
        row.locator('button').click()
        assert len(calls) == 2, 'Invalid OTP sent request'
        page.evaluate("otpQueueRow('existing@example.com', 'existing-id')")
        page.route('**/api/accounts/existing-id/login', login_route)
        existing = page.locator('#otp-queue tr').last
        existing.locator('input').fill('123456')
        existing.locator('button').click()
        page.wait_for_function("!document.querySelector('#otp-queue tr:last-child button').disabled")
        assert calls[-1][0].endswith('/existing-id/login')
        assert calls[-1][1] == {'otp': '123456'}
        assert existing.locator('button').inner_text() == 'Gửi'
        page.evaluate("document.querySelector('#otp-queue').closest('.table-wrap').scrollLeft = 0")
        page.wait_for_timeout(500)
        assert page.locator('#otp-queue-table').evaluate('(e) => e.clientWidth <= e.parentElement.clientWidth + 1')
        page.screenshot(path=str(ROOT / 'docs' / 'assets' / 'ui-desktop.png'), full_page=True)
        page.set_viewport_size({'width': 390, 'height': 844})
        page.locator('#sidebar-toggle').click()
        page.locator('#workflow-tab').click()
        assert page.locator('#workflow-panel').is_visible()
        assert 'sidebar-open' not in page.locator('body').get_attribute('class')
        page.wait_for_timeout(500)
        page.screenshot(path=str(ROOT / 'docs' / 'assets' / 'ui-mobile.png'), full_page=True)
        assert not errors, errors
        print('PASS: layouts, navigation, bulk email retention, OTP validation and account routing')
        browser.close()


if __name__ == '__main__':
    run()
