"""Authorization policy for the optional shared-identity Tailscale SSH mode."""

import config

from .audit_logger import log_tailscale_ssh_usage
from .ssh_target import ErrorText, TargetRefused
from .user_tailscale import may_have


def user_can_use_tailscale_ssh(user):
    """Return whether an SSHDeck user may use the node's Tailscale identity."""
    if not config.TAILSCALE_SSH_ENABLED or not user:
        return False
    return bool(
        getattr(user, 'is_admin', False)
        or getattr(user, 'username', None) in config.TAILSCALE_SSH_ALLOWED_SSHDECK_USERS
    )


def validate_tailscale_ssh_access(user, host, remote_username):
    """Return an error message when the shared Tailscale identity is denied."""
    if not user_can_use_tailscale_ssh(user):
        return 'Tailscale SSH is not enabled for this account'

    allowed_targets = config.TAILSCALE_SSH_ALLOWED_TARGETS
    if allowed_targets and (host or '').strip().lower() not in allowed_targets:
        return 'Tailscale SSH target is not allowed'

    allowed_remote_users = config.TAILSCALE_SSH_ALLOWED_REMOTE_USERS
    if allowed_remote_users and (remote_username or '').strip() not in allowed_remote_users:
        return 'Tailscale SSH remote username is not allowed'

    return None


def profile_is_authorized_for_launch(user, profile):
    """Return whether a saved profile is still allowed by current policy."""
    if not isinstance(profile, dict) or profile.get('auth_type') != 'tailscale':
        return True
    if may_have(user.id, str(profile.get('host'))):
        return True
    return validate_tailscale_ssh_access(
        user,
        profile.get('host'),
        profile.get('username'),
    ) is None


def is_tailscale_ssh(server_version):
    """Whether an SSH server's version line is Tailscale's."""
    return str(server_version).lower().startswith('ssh-2.0-tailscale')


def check_shared_identity(account, host, port, remote_username, server_version):
    """Stop a password or key login the shared identity would answer for.

    Tailscale SSH looks at neither the password nor the key: it lets in the
    MACHINE the connection comes from, and that is this server. Such a login is
    a Tailscale login whatever the form said, so the same rule decides it.
    """
    if not is_tailscale_ssh(server_version):
        return
    error = validate_tailscale_ssh_access(account, host, remote_username)
    log_tailscale_ssh_usage(account.username, host, port, remote_username, None,
                            allowed=error is None, error=error)
    if error:
        raise TargetRefused(ErrorText(
            f'{host} uses Tailscale SSH, which ignores your password or key and '
            f'would let you in as the SSHDeck server. {error}.',
            code='tailscale_identity', host=host))
