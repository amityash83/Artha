import pytest

import backend.db as db


@pytest.fixture
def test_db_path(tmp_path, monkeypatch):
    """
    Points backend.db.get_db_path() at an isolated temp-file SQLite DB for the
    duration of one test. Patches get_db_path directly rather than setting
    FINANCE_DB_DIR, because get_db_path() checks ~/.financeos/settings.json's
    active_db_path FIRST — if that file already has an active_db_path set
    (e.g. from prior manual testing on a dev machine), FINANCE_DB_DIR alone
    would be silently ignored. Patching get_db_path itself is correct
    regardless of settings.json's contents and never touches the real
    developer database.
    """
    fake_path = str(tmp_path / "test_finance.db")
    monkeypatch.setattr(db, "get_db_path", lambda: fake_path)
    # Settings (backup options, custom backup folder) too: a test must never read or write
    # the developer's real ~/.financeos/settings.json.
    monkeypatch.setattr(db, "SETTINGS_PATH", str(tmp_path / "settings.json"))
    return fake_path


@pytest.fixture
def initialized_db(test_db_path):
    """Runs init_db() once against the isolated DB and yields a live connection."""
    db.init_db()
    conn = db.get_db_connection()
    yield conn
    conn.close()


@pytest.fixture
def isolated_settings(monkeypatch):
    """
    Isolates backend.db.load_settings()/save_settings() behind an in-memory
    dict for one test. get_backups_dir() (and anything else keying off
    settings.json, e.g. custom_backup_dir) reads via load_settings() directly
    rather than through get_db_path() — test_db_path's monkeypatch doesn't
    cover that call, so a test that sets custom_backup_dir without this
    fixture would read/write the real ~/.financeos/settings.json on whatever
    machine runs the suite.
    """
    store = {}
    monkeypatch.setattr(db, "load_settings", lambda: dict(store))

    def _save(settings):
        store.clear()
        store.update(settings)

    monkeypatch.setattr(db, "save_settings", _save)
    return store
