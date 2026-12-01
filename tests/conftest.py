"""Shared fixtures for the Usher test suite."""
from __future__ import annotations

import sys
from pathlib import Path

import pytest
from cryptography.fernet import Fernet

# Make the project root importable so `from settings import ...` works
# regardless of where pytest is invoked from.
ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))


@pytest.fixture(autouse=True)
def _clear_restart_pending():
    """procutil's restart-pending flag is process-wide: a test that schedules
    a restart must not make later tests' panel saves answer 503."""
    import procutil
    procutil.reset_restart_pending()
    yield
    procutil.reset_restart_pending()


@pytest.fixture(autouse=True)
def _clear_global_login_throttle():
    """webui's global failed-login counter, password-change throttle and
    revoked-session map are process-wide: what one test records must not lock
    the next test's logins out or sign its sessions out."""
    import sys
    mod = sys.modules.get("webui")
    if mod is not None:
        mod._global_throttle._failures.clear()
        mod._password_change_throttle._failures.clear()
        mod._revoked_sessions.clear()
    yield
    mod = sys.modules.get("webui")
    if mod is not None:
        mod._global_throttle._failures.clear()
        mod._password_change_throttle._failures.clear()
        mod._revoked_sessions.clear()


@pytest.fixture
def tmp_settings_path(tmp_path: Path) -> Path:
    return tmp_path / "settings.json"


@pytest.fixture
def tmp_db_path(tmp_path: Path) -> Path:
    return tmp_path / "mappings.sqlite"


@pytest.fixture
def fresh_fernet_key(monkeypatch) -> str:
    """Set USHER_ENCRYPTION_KEY to a fresh key for the duration of the test."""
    key = Fernet.generate_key().decode()
    monkeypatch.setenv("USHER_ENCRYPTION_KEY", key)
    return key


@pytest.fixture
def fresh_token_crypto(tmp_path: Path, fresh_fernet_key: str):
    """A TokenCrypto bound to a tmp key file and the env key."""
    from store import TokenCrypto
    return TokenCrypto(key_path=tmp_path / "encryption.key")


@pytest.fixture
async def fresh_store(tmp_db_path: Path, fresh_token_crypto):
    """A UserStore on a fresh tmp DB with a fresh key. Schema is initialized."""
    from store import UserStore
    return UserStore(tmp_db_path, crypto=fresh_token_crypto)


@pytest.fixture(autouse=True)
def _no_network_test_on_save(request, monkeypatch):
    """A panel save now Tests its connection. Tests that save a URL and key
    must not reach out: stub the save-time Test to do nothing, unless the
    test asks for the real one with the `real_test_on_save` marker."""
    if request.node.get_closest_marker("real_test_on_save"):
        yield
        return
    mod = __import__("webui")

    async def _skip(store, key):
        return None

    monkeypatch.setattr(mod, "_test_saved", _skip)
    yield
