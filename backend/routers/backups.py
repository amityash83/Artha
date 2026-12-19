"""Database backup, mirror, and restore routes (logic lives in backend/backups.py)."""
from typing import Optional

from fastapi import APIRouter, Form, HTTPException
from pydantic import BaseModel

import backend.backups as backups

router = APIRouter()


def _backup_call(fn, *args):
    try:
        return fn(*args)
    except backups.BackupError as e:
        raise HTTPException(status_code=e.status_code, detail=str(e))


@router.post("/api/backup/create")
def create_backup():
    made = _backup_call(backups.create_backup, "manual")
    return {"status": "success", **made}


@router.post("/api/backup/restore")
def restore_backup(backup_name: str = Form(...), passphrase: str = Form(default="")):
    return _backup_call(backups.restore_backup, backup_name, passphrase or None)


@router.get("/api/backup/list")
def list_backups():
    # Names only, newest first (Settings.tsx); details at /api/backup/details.
    try:
        return [b["name"] for b in backups.list_backups()]
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/api/backup/details")
def list_backup_details():
    try:
        return {"folder": backups.backup_dir(), "backups": backups.list_backups(), "mirror": backups.mirror_status()}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


class BackupMirrorRequest(BaseModel):
    folder: Optional[str] = None
    encrypt: Optional[bool] = None


@router.post("/api/settings/backup-mirror")
def set_backup_mirror(req: BackupMirrorRequest):
    # A second folder off this machine (cloud-synced folder, external disk); "" turns it off.
    return _backup_call(backups.set_mirror_folder, req.folder, req.encrypt)


@router.post("/api/backup/mirror")
def run_backup_mirror():
    out = backups.mirror_backups()
    if out is None:
        raise HTTPException(status_code=400, detail="No second backup folder is set.")
    return {**out, **backups.mirror_status()}


@router.api_route("/api/backup/auto-run", methods=["GET", "POST"])
def auto_run_backup(trigger: str = "open"):
    # Called by Electron while the window closes: report failures in the body (200), never
    # as an error status, so quitting is never held up by a failed backup.
    try:
        return backups.auto_backup(trigger)
    except Exception as e:
        return {"status": "error", "message": str(e)}
