import logging
import re
import subprocess
from pathlib import Path

import pytest

from conftest import CONNECT, DISCONNECT, STATUS, connect, status
from fake_xero import CLIENT_SECRET

ROOT = Path(__file__).resolve().parents[1]


def test_no_secrets_in_logs_or_responses(client, xero, caplog, capfd):
    caplog.set_level(logging.DEBUG)
    responses = [client.get(CONNECT)]
    xero.expires_in = 0
    connect(client, xero)
    responses.append(client.get(STATUS))                  # success, with refresh
    xero.fail["token"] = 500
    responses.append(client.get(STATUS))                  # error path
    xero.fail.clear()
    responses.append(client.post(DISCONNECT))
    connect(client, xero)
    xero.revoke_everything()
    responses.append(client.get(STATUS))                  # invalid_grant path

    out, err = capfd.readouterr()
    logged = "\n".join([out, err, *(f"{r.getMessage()} {r.exc_text or ''}"
                                    for r in caplog.records)])
    returned = "\n".join(f"{r.headers} {r.text}" for r in responses)
    assert xero.issued
    for secret in [CLIENT_SECRET, *xero.issued]:
        # Plain booleans, so a failure does not print the secret itself.
        assert not (secret in logged), "a secret reached the logs"
        assert not (secret in returned), "a secret reached the browser"


def git(*args):
    result = subprocess.run(["git", "-C", str(ROOT), *args], stdin=subprocess.DEVNULL,
                            capture_output=True, text=True, errors="replace")
    if result.returncode:
        pytest.skip("not a git repository with history")
    return result.stdout


PATTERNS = {
    "JWT (Xero access token)": r"eyJ[\w-]{10,}\.[\w-]{10,}\.[\w-]{10,}",
    "literal client secret": r"""(?i)client_secret["']?[ \t]*[:=][ \t]*["']?[A-Za-z0-9_-]{32,}""",
    "literal refresh token": r"""(?i)refresh_token["']?[ \t]*[:=][ \t]*["'][A-Za-z0-9_-]{32,}""",
}


@pytest.mark.parametrize("name", PATTERNS)
def test_no_secrets_in_git_history(name):
    history = git("log", "--all", "-p", "--no-color", "--", ".", ":(exclude)tests/fake_xero.py")
    assert not re.search(PATTERNS[name], history), f"{name} found in git history"


def test_env_file_is_ignored_and_untracked():
    tracked = git("ls-files").splitlines()
    assert not [f for f in tracked
                if Path(f).name.startswith(".env") and not f.endswith(".example")]
    ignored = subprocess.run(["git", "-C", str(ROOT), "check-ignore", "-q", ".env"],
                             stdin=subprocess.DEVNULL, capture_output=True)
    assert ignored.returncode == 0, ".env is not in .gitignore"
