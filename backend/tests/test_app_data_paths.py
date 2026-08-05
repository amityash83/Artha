import logging
import os

from fastapi.testclient import TestClient

import backend.db as db


# --- get_backups_dir() resolution ---

def test_get_backups_dir_defaults_to_sibling_of_db_dir(test_db_path, isolated_settings):
    backups_dir = db.get_backups_dir()

    assert backups_dir == os.path.join(db.get_db_dir(), "backups")
    assert os.path.isdir(backups_dir)


def test_get_backups_dir_honors_custom_backup_dir_setting(test_db_path, isolated_settings, tmp_path):
    custom_dir = str(tmp_path / "my_custom_backups")
    isolated_settings["custom_backup_dir"] = custom_dir

    backups_dir = db.get_backups_dir()

    assert backups_dir == custom_dir
    assert os.path.isdir(custom_dir)


# --- Backup route consistency (regression test for the create/list/restore vs.
# auto-run divergence: before get_backups_dir() existed, only auto_run_backup
# honored custom_backup_dir, so a backup created there was invisible to the
# manual list/restore routes) ---

def test_list_backups_returns_clean_500_when_custom_dir_unreachable(test_db_path, isolated_settings):
    # get_backups_dir() isn't a pure path join once custom_backup_dir is set —
    # it calls os.makedirs(custom_dir), which raises for an unreachable path
    # (disconnected drive, revoked permissions). list_backups() previously had
    # no try/except (harmless before the get_backups_dir() consolidation,
    # since it only ever touched the always-creatable default path), so this
    # is a regression test for that gap: it must return a normal
    # HTTPException-shaped 500, not let the exception propagate unhandled.
    isolated_settings["custom_backup_dir"] = "Z:\\nonexistent_drive_path\\backups"

    from backend.main import app

    with TestClient(app) as client:
        resp = client.get("/api/backup/list")

    assert resp.status_code == 500
    assert "detail" in resp.json()


def test_manual_backup_routes_agree_with_custom_backup_dir(test_db_path, isolated_settings, tmp_path):
    custom_dir = str(tmp_path / "custom_backups")
    isolated_settings["custom_backup_dir"] = custom_dir

    from backend.main import app

    with TestClient(app) as client:
        create_resp = client.post("/api/backup/create")
        assert create_resp.status_code == 200
        backup_file = create_resp.json()["backup_file"]

        # The file create_backup() reports actually landed in custom_dir, not
        # the default <db_dir>/backups.
        assert os.path.dirname(backup_file) == custom_dir

        list_resp = client.get("/api/backup/list")
        assert list_resp.status_code == 200
        listed = list_resp.json()
        assert os.path.basename(backup_file) in listed

        restore_resp = client.post(
            "/api/backup/restore", data={"backup_name": os.path.basename(backup_file)}
        )
        assert restore_resp.status_code == 200
        assert restore_resp.json()["status"] == "success"


# --- setup_logging() ---

def test_setup_logging_creates_log_file_and_writes_records(test_db_path):
    from backend.logging_config import setup_logging

    setup_logging()

    log_path = os.path.join(db.get_logs_dir(), "artha.log")
    assert os.path.exists(log_path)

    marker = "test_setup_logging_creates_log_file_and_writes_records marker"
    logging.getLogger("backend.tests").info(marker)

    # Flush handlers so the write is visible without waiting on buffering/rotation.
    for handler in logging.getLogger().handlers:
        handler.flush()

    with open(log_path, encoding="utf-8") as f:
        contents = f.read()
    assert marker in contents


def test_setup_logging_reconfigures_for_each_isolated_db_dir(test_db_path, tmp_path, monkeypatch):
    """
    Regression test: an earlier "configure once, ignore later calls" version
    of setup_logging() meant every TestClient(app) after the first kept
    logging into the FIRST test's (by-then torn-down) temp directory instead
    of its own. setup_logging() must re-point at get_logs_dir()'s current
    resolution on every call.
    """
    from backend.logging_config import setup_logging

    setup_logging()
    first_log_path = os.path.join(db.get_logs_dir(), "artha.log")
    assert os.path.exists(first_log_path)

    # Simulate a second, differently-isolated "test" by repointing get_db_path
    # at a brand new temp dir and calling setup_logging() again.
    second_db_path = str(tmp_path / "second_isolated" / "finance.db")
    monkeypatch.setattr(db, "get_db_path", lambda: second_db_path)
    setup_logging()

    second_log_path = os.path.join(db.get_logs_dir(), "artha.log")
    assert second_log_path != first_log_path
    assert os.path.exists(second_log_path)

    marker = "test_setup_logging_reconfigures_for_each_isolated_db_dir marker"
    logging.getLogger("backend.tests").info(marker)
    for handler in logging.getLogger().handlers:
        handler.flush()

    with open(second_log_path, encoding="utf-8") as f:
        assert marker in f.read()
