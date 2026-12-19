# Configuration Architecture

Config model, metadata-driven forms, feature flags, versioning.

---

## Config Model

Three distinct configuration surfaces exist, and they're easy to conflate:

1. **`financial_rules` table** — user-editable financial policy
   thresholds (see `06-Business-Rules-Engine.md` for the full list).
   Read/write via `GET /api/metadata/financial_rules` and
   `PUT /api/rules`. Each row: `rule_key`, `rule_name`, `description`,
   `value`, `category`, `is_enabled`. Disabling a rule (`is_enabled = 0`)
   makes `decision_engine.py` fall back to its hardcoded default, not
   skip the check entirely.
2. **`~/.financeos/settings.json`** — application/environment
   configuration, not financial policy: `active_db_path`,
   `recent_databases` (capped at 5, most-recent-first),
   `backup_on_open`/`backup_on_close`/`backup_count_limit`/
   `custom_backup_dir`, `mirror_backup_dir` (second backup folder) and its
   `mirror_last_copied_at`/`mirror_last_error` status. Read/written by `backend/db.py`'s
   `load_settings()`/`save_settings()`, exposed via
   `/api/settings/database` and `/api/settings/backup`.
   `custom_backup_dir`, when set, is resolved uniformly by
   `backend/db.py`'s `get_backups_dir()` — every backup route
   (create/restore/list/auto-run) goes through it, so they can't disagree
   on which directory is authoritative (see `05-Database-Architecture.md`'s
   "App-data folder layout" for the sibling `documents/`/`backups/`/`logs/`
   folders this and `get_documents_dir()`/`get_logs_dir()` create next to
   the active database file). GUI-driven (Settings screen) — this is the
   surface an end user touches.
3. **A git-ignored repo-root `.env`** — env/script-level config for dev,
   scripts, and Docker/CI, not for end users (there's no GUI for it).
   Documented in the committed `.env.example`. Covers `ARTHA_BACKEND_PORT`/
   `ARTHA_FRONTEND_PORT`/`ARTHA_ALLOWED_ORIGINS` (already-existing env vars,
   now also settable via file) and `FINANCE_DB_DIR` (the data/documents/
   backups/logs directory override — see `05-Database-Architecture.md`'s
   "App-data folder layout"). Loaded independently, `setdefault`-only (an
   already-exported env var always wins), by `backend/db.py`'s
   `_load_dotenv_defaults()`, `electron/main.js`, `artha.ps1`, and
   `artha.sh` — Docker Compose loads it natively, no code needed there.
   `FINANCE_DB_DIR` from `.env` is only ever consulted as a *fallback* below
   `settings.json`'s `active_db_path` — once Switch Database has been used
   once, surface #2 wins from then on regardless of `.env`.

Don't confuse the three: a financial threshold belongs in `financial_rules`
(DB-backed, versioned with the user's data, portable with the `.db` file);
an environment/app-behavior setting a user changed via the GUI belongs in
`settings.json` (machine-local, not portable, not part of the user's
financial data); a dev/ops-level default that should apply *before* the app
has even resolved a database yet belongs in `.env` (also machine-local, git-
ignored, but edited by hand rather than through the UI).

## Metadata-Driven Forms

`categories.fields_definition` (JSON array of `{name, type, label}`) is
what lets the frontend render category-specific form fields without a
frontend code change for every new category. `DynamicForm.tsx` resolves
a field set per category:
- **Base fields per `entityType`** (assets vs. liabilities vs. goals
  etc.) are still hardcoded per-type in `DynamicForm.tsx` — this part is
  not itself metadata-driven, only the *extra* fields on top are.
- Three categories (Credit Card, Insurance, Stock/Mutual Fund) opted out
  of `fields_definition` entirely in favor of a dedicated satellite
  table with reactive, category-specific field rendering (Insurance's
  `policy_type` selector swaps visible fields; see
  `Domains/Insurance.md`).
- Credit Cards additionally has an entirely separate, non-generic screen
  (`CreditCards.tsx`) that doesn't go through `DynamicForm` at all. It
  still persists through the same `credit_card_details` satellite route
  as the generic tab — see `Domains/Credit-Cards.md`.

`EntityGrid.tsx`'s column rendering follows the same pattern: common
columns per `entityType`, plus category-specific columns appended when
a single category tab is active (not shown in the "All Categories" mixed
view).

## Feature Flags

None exist. There is no feature-flag system, no environment-based
feature toggling beyond the two deployment paths themselves (desktop vs.
web/Docker), which differ only in process supervision and
`API_BASE_URL` resolution, not in enabled/disabled features.

## Versioning

- `package.json`'s `version` field (currently `1.0.4`) drives the
  portable exe's filename (`Artha 1.0.4.exe`) and is the only version
  identifier in the system.
- No API versioning (`/api/v1/...`) — see `08-Technology-Architecture.md`.
- No schema version table — schema evolution is tracked implicitly by
  `init_db()`'s migration guards (column-existence checks, table-rename
  patterns), not an explicit `schema_version` row. This means there's no
  single query to answer "what schema version is this database on" —
  you'd have to inspect which columns/tables exist to infer it, the same
  way the migrations themselves do.
