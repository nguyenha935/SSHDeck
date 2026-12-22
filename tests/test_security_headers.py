"""The page policy, and the templates that have to live with it."""
import re
from pathlib import Path

import pytest

from tests.test_user_lifecycle import _create_user, _login

ROOT = Path(__file__).resolve().parent.parent
TEMPLATES = sorted((ROOT / 'templates').glob('*.html'))


def directives(response):
    policy = response.headers['Content-Security-Policy']
    return dict(part.strip().split(' ', 1) for part in policy.split(';') if part.strip())


@pytest.mark.parametrize('path', ['/login', '/register', '/'])
def test_no_page_may_run_inline_script_or_talk_elsewhere(app, client, path):
    if path == '/':
        _create_user('reader')
        _login(client, 'reader')
    response = client.get(path)
    assert response.status_code == 200
    policy = directives(response)
    assert policy['script-src'] == "'self'"
    assert policy['object-src'] == "'none'"
    assert policy['base-uri'] == "'none'"
    assert policy['form-action'] == "'self'"
    assert policy['connect-src'] == "'self' ws://localhost wss://localhost"
    assert policy['img-src'] == "'self' data: blob:"


@pytest.mark.parametrize('template', TEMPLATES, ids=lambda path: path.name)
def test_no_template_carries_inline_script(template):
    html = re.sub(r'<!--.*?-->', '', template.read_text(encoding='utf-8'), flags=re.S)
    inline = [tag for tag in re.findall(r'<script\b[^>]*>', html)
              if 'src=' not in tag and 'type="application/json"' not in tag]
    assert inline == []
    assert re.findall(r'<[^>]*\son[a-z]+\s*=', html) == []


def test_a_flashed_message_reaches_the_page_as_data(app, client):
    client.post('/register', data={
        'username': 'newcomer', 'password': 'password123', 'confirm_password': 'password123'})
    page = client.get('/').get_data(as_text=True)
    assert ('<script type="application/json" id="flashedMessages">'
            '[["success", "Account created successfully!"]]</script>') in page
