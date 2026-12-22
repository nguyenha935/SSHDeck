"""The account a test opens a connection for."""
import config
from app.ssh_target import Account, revocation_count


def account(user_id=1, **rights):
    """An administrator unless `rights` says otherwise: the hosts tests connect
    to are on this machine, which is not open to every account."""
    return Account(user_id, **{'username': f'user{user_id}', 'is_admin': True,
                               'revocations': revocation_count(user_id), **rights})


def give_folders(data_dir, monkeypatch, *user_ids):
    """Make `data_dir` the data folder and these accounts' folders in it, where
    their host keys go; registering an account makes the real one."""
    monkeypatch.setattr(config, 'DATA_DIR', data_dir)
    for user_id in user_ids:
        Account(user_id).known_hosts.parent.mkdir(parents=True)
