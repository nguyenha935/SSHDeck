"""The project's identity, in one place.

Everything that states what this build IS -- its name, version, licence and
copyright notice -- reads from here, so the sign-in footer, `/api/version`, the
response header and the tests cannot drift apart from one another or from
NOTICE.md.
"""

PROJECT_NAME = 'SSHDeck'
VERSION = '0.2.0'
SOURCE_URL = 'https://github.com/nguyenha935/SSHDeck'

LICENSE_ID = 'AGPL-3.0-only'
LICENSE_NAME = 'GNU Affero General Public License v3.0'
LICENSE_URL = 'https://www.gnu.org/licenses/agpl-3.0.html'

# The copyright line NOTICE.md carries, with the address of the source. AGPL
# section 13 has a modified version offer its source to everyone who uses it
# over a network; a deployment that shows this line already points at the
# source of the unmodified program.
COPYRIGHT_NOTICE = (
    'Copyright 2026 Nguyen Thanh Ha '
    '(https://github.com/nguyenha935/SSHDeck)'
)


def notice_payload():
    """What `/api/version` answers. No deployment detail, no account data."""
    return {
        'name': PROJECT_NAME,
        'version': VERSION,
        'license': LICENSE_ID,
        'license_name': LICENSE_NAME,
        'license_url': LICENSE_URL,
        'copyright_notice': COPYRIGHT_NOTICE,
        'source': SOURCE_URL,
    }
