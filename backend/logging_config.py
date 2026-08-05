import logging
import sys
from logging.handlers import RotatingFileHandler

from backend.db import get_logs_dir


def setup_logging():
    """
    Configures the root logger. Called from backend/main.py's
    startup_event() — deliberately NOT at module import time, for the same
    reason init_db() also lives there rather than at module level:
    get_logs_dir() resolves through the same settings.json path backend.tests'
    test_db_path fixture monkeypatches, and that monkeypatch is only active
    once a test has actually run its fixture setup, not merely imported this
    module. Calling this at import time would risk creating a log file
    against a real user's data directory the moment some test imports
    backend.main before patching the path, rather than the isolated temp
    path the test actually intends.

    Every print() call across backend/db.py and backend/main.py has been
    converted to a logger.info()/.warning()/.error() call — this is what
    actually makes those messages land somewhere persistent, instead of only
    ever reaching whatever terminal happened to be watching stdout at the time.

    Two handlers:
    - RotatingFileHandler at <db_dir>/logs/artha.log (5MB x 5 backups) — the
      new, always-present, always-rotated log file this feature introduces.
    - StreamHandler(sys.stdout) — preserves today's console-visible behavior
      for dev (`python run.py`, `uvicorn --reload`) and Docker (`docker logs`
      already captures container stdout on its own; this handler is what
      actually produces that stdout in the first place).

    Re-entrant, NOT "configure once and ignore later calls": every call tears
    down and closes whatever handlers a previous call installed, then adds
    fresh ones pointed at get_logs_dir()'s CURRENT resolution. This matters
    because startup_event() (and therefore this function) fires once per
    TestClient(app) block — i.e. once per test — and each test's
    test_db_path fixture points get_db_path()/get_logs_dir() at its OWN
    isolated temp directory. An earlier "configure only the first time"
    version of this function meant every test after the first silently kept
    logging into the first test's now-torn-down temp directory instead of
    its own. In real usage (Electron/uvicorn/Docker) startup_event() runs
    exactly once per process, so reconfiguring here is a no-op cost-wise.
    """
    root_logger = logging.getLogger()
    root_logger.setLevel(logging.INFO)

    for handler in root_logger.handlers[:]:
        root_logger.removeHandler(handler)
        handler.close()

    formatter = logging.Formatter(
        fmt="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )

    file_handler = RotatingFileHandler(
        f"{get_logs_dir()}/artha.log", maxBytes=5 * 1024 * 1024, backupCount=5, encoding="utf-8",
    )
    file_handler.setFormatter(formatter)
    root_logger.addHandler(file_handler)

    stream_handler = logging.StreamHandler(sys.stdout)
    stream_handler.setFormatter(formatter)
    root_logger.addHandler(stream_handler)
