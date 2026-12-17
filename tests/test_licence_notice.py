"""The licence and copyright notice has to be visible on a RUNNING deployment.

SSHDeck is under the GNU AGPL v3.0 only. A notice that only exists in a file
inside a container proves nothing about a deployment you can see only from
outside, so the licence, the copyright line and the address of the source are
published on three surfaces that an operator cannot serve the product without
-- and each of them is pinned here, because "nobody removed it" is not
something a reader can check by looking at the source.

These tests also pin every statement of the licence against the others: the
LICENSE text, NOTICE.md, app/version.py, package.json and the image labels. One
copy is governing and the others are duplicates; if they drift, the duplicates
are what a reader is shown, so drift is the failure mode worth catching.
"""
import json
from pathlib import Path

from app.version import (COPYRIGHT_NOTICE, LICENSE_ID, LICENSE_NAME,
                         PROJECT_NAME, SOURCE_URL, VERSION, notice_payload)

ROOT = Path(__file__).resolve().parent.parent
PUBLIC_AUTH_PAGES = ('/login', '/register')


def test_the_licence_is_the_one_the_project_claims():
    """LICENSE is the AGPL v3 text itself, unprefixed, so tools read it right."""
    licence = (ROOT / 'LICENSE').read_text(encoding='utf-8')
    assert licence.splitlines()[0].strip() == 'GNU AFFERO GENERAL PUBLIC LICENSE'
    assert licence.splitlines()[1].strip() == 'Version 3, 19 November 2007'
    # Section 13 is what makes it the AGPL rather than the GPL: if it ever
    # leaves the file, the terms changed.
    assert '13. Remote Network Interaction; Use with the GNU General Public License.' in licence
    assert 'END OF TERMS AND CONDITIONS' in licence


def test_every_statement_of_the_licence_agrees():
    assert LICENSE_ID == 'AGPL-3.0-only'
    package = json.loads((ROOT / 'package.json').read_text(encoding='utf-8'))
    assert package['license'] == LICENSE_ID
    lock = json.loads((ROOT / 'package-lock.json').read_text(encoding='utf-8'))
    assert lock['packages']['']['license'] == LICENSE_ID
    dockerfile = (ROOT / 'Dockerfile').read_text(encoding='utf-8')
    assert f'LABEL org.opencontainers.image.licenses={LICENSE_ID}\n' in dockerfile
    # The published image takes its labels from CI's metadata step, which
    # would otherwise put GitHub's detected licence over the Dockerfile's.
    ci = (ROOT / '.github' / 'workflows' / 'ci.yml').read_text(encoding='utf-8')
    assert f'org.opencontainers.image.licenses={LICENSE_ID}\n' in ci


def test_the_copyright_notice_matches_notice_md():
    """NOTICE.md is the governing copy. app/version.py must quote it exactly,
    and it must say which licence and that it is version 3 only."""
    notice = (ROOT / 'NOTICE.md').read_text(encoding='utf-8')
    assert COPYRIGHT_NOTICE in notice.splitlines()
    assert SOURCE_URL in COPYRIGHT_NOTICE
    assert 'GNU Affero General Public License' in notice
    assert 'version 3 only' in notice


def test_the_upstream_notice_is_still_carried():
    """MIT's one condition. Dropping it would be infringement by us."""
    upstream = (ROOT / 'UPSTREAM-MIT-LICENSE.txt').read_text(encoding='utf-8')
    assert 'MIT License' in upstream
    assert 'H31mdall' in upstream
    assert 'The above copyright notice and this permission notice' in upstream
    notice = (ROOT / 'NOTICE.md').read_text(encoding='utf-8')
    assert 'UPSTREAM-MIT-LICENSE.txt' in notice
    assert 'Copyright (c) 2026 H31mdall' in notice


def test_every_third_party_notice_is_present_and_not_empty():
    """static/vendor/ once shipped four libraries with their notices stripped,
    which MIT and BSD both forbid. This is the tripwire for that recurring."""
    for rel in ('NOTICE.md',
                'static/vendor/xterm/LICENSE',
                'static/vendor/highlight/LICENSE',
                'static/vendor/socketio/LICENSE',
                'static/vendor/material-icons/LICENSE'):
        body = (ROOT / rel).read_text(encoding='utf-8')
        assert len(body) > 200, rel
    notice = (ROOT / 'NOTICE.md').read_text(encoding='utf-8')
    # Paramiko is the one copyleft dependency; the right to replace it is a
    # right the LGPL gives the user and one our licence must not erode.
    assert 'LGPL-2.1' in notice
    assert 'You may replace it.' in notice


def test_pro_has_its_own_licence_and_a_way_to_ask_for_more():
    """'Organisations need a licence' is an empty sentence without a way to
    ask for one, and pro/ must say plainly that it is not under the AGPL."""
    licence = (ROOT / 'pro' / 'LICENSE').read_text(encoding='utf-8')
    assert licence.startswith('SSHDeck Pro License 1.0\n')
    assert 'Copyright 2026 Nguyen Thanh Ha' in licence
    commercial = (ROOT / 'pro' / 'COMMERCIAL.md').read_text(encoding='utf-8')
    assert 'nguyenthanhha935@gmail.com' in commercial
    notice = (ROOT / 'NOTICE.md').read_text(encoding='utf-8')
    assert 'pro/LICENSE' in notice
    assert not (ROOT / 'COMMERCIAL.md').exists()


def test_the_image_leaves_pro_out():
    """The image is the AGPL build; files under another licence stay out."""
    ignored = (ROOT / '.dockerignore').read_text(encoding='utf-8').splitlines()
    assert 'pro/' in ignored


def test_api_version_answers_without_an_account(client):
    """A notice nobody can read without signing in is not a notice."""
    response = client.get('/api/version')
    assert response.status_code == 200
    body = response.get_json()
    assert body == notice_payload()
    assert body['copyright_notice'] == COPYRIGHT_NOTICE
    assert body['name'] == PROJECT_NAME
    assert body['version'] == VERSION
    assert body['license'] == LICENSE_ID
    assert body['source'] == SOURCE_URL


def test_api_version_tells_nothing_about_the_deployment(client):
    """It describes the software, not the machine running it."""
    body = client.get('/api/version').get_json()
    assert set(body) == {
        'name', 'version', 'license', 'license_name', 'license_url',
        'copyright_notice', 'source',
    }


def test_the_notice_rides_every_response(client):
    for path in ('/api/version', '/login', '/register', '/nope-404'):
        response = client.get(path)
        assert response.headers.get('X-SSHDeck-Notice') == COPYRIGHT_NOTICE, path


def test_the_sign_in_pages_show_the_notice(client):
    """The one page a hosted SSHDeck must show the public."""
    for path in PUBLIC_AUTH_PAGES:
        page = client.get(path).get_data(as_text=True)
        assert COPYRIGHT_NOTICE in page, path
        assert LICENSE_NAME in page, path
        assert f'{PROJECT_NAME} {VERSION}' in page, path


def test_the_notice_is_plain_text_at_rest(client):
    """Not a link, not a hover state, not a dialog.

    auth_pages_v5.mjs holds every `a[href]` to a 44px target at every touch
    viewport, which an 11px citation cannot honestly meet -- and a notice does
    not need to be clickable to be read, copied or screenshotted.
    """
    page = client.get('/login').get_data(as_text=True)
    start = page.index('a5-notice')
    block = page[start:page.index('</p>', start)]
    assert '<a ' not in block
    assert 'href' not in block


def test_one_partial_feeds_both_sign_in_pages():
    """So a change that drops the notice is a diff against one obvious file.
    (The third page, change_password.html, is gone: Settings → Account.)"""
    partial = ROOT / 'templates' / '_notice_footer.html'
    assert 'notice.copyright_notice' in partial.read_text(encoding='utf-8')
    for page in ('login.html', 'register.html'):
        body = (ROOT / 'templates' / page).read_text(encoding='utf-8')
        assert "{% include '_notice_footer.html' %}" in body, page
