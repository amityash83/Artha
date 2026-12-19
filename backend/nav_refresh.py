"""
Opt-in Mutual Fund NAV refresh from AMFI's public NAVAll.txt feed.

No API key, no login, and NEVER invoked automatically on startup or refresh —
only when the user explicitly triggers POST /api/assets/refresh-navs.
"""
import json
import logging
from typing import Dict, Optional, Tuple

import requests

logger = logging.getLogger(__name__)

AMFI_NAV_URL = "https://www.amfiindia.com/spages/NAVAll.txt"


class NavRefreshError(Exception):
    def __init__(self, message: str, status_code: int = 502):
        super().__init__(message)
        self.status_code = status_code


def parse_amfi_nav_text(text: str) -> Dict[str, Tuple[float, str, str]]:
    """Parses AMFI NAVAll.txt lines into {scheme_code: (nav, nav_date, scheme_name)}.

    Format: Scheme Code;ISIN Div Payout/ISIN Growth;ISIN Div Reinvestment;Scheme Name;Net Asset Value;Date
    Blank lines, header rows, and AMC/category headings are skipped cleanly.
    """
    navs: Dict[str, Tuple[float, str, str]] = {}
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or ";" not in line:
            continue
        parts = [p.strip() for p in line.split(";")]
        if len(parts) < 6:
            continue
        code, scheme_name, nav_str, nav_date = parts[0], parts[3], parts[4], parts[5]
        if not code.isdigit():
            continue
        try:
            nav = float(nav_str)
        except ValueError:
            continue
        if nav <= 0:
            continue
        navs[code] = (nav, nav_date, scheme_name)
    return navs


def fetch_amfi_navs(timeout: int = 15) -> Dict[str, Tuple[float, str, str]]:
    """Downloads and parses AMFI's public NAVAll.txt feed."""
    try:
        resp = requests.get(AMFI_NAV_URL, timeout=timeout, headers={"User-Agent": "Artha/1.0"})
        resp.raise_for_status()
    except requests.RequestException as e:
        raise NavRefreshError(f"Could not reach AMFI NAV feed: {e}", status_code=502)
    navs = parse_amfi_nav_text(resp.text)
    if not navs:
        raise NavRefreshError("AMFI NAV feed returned no valid NAV entries.", status_code=502)
    return navs


def _holding_units(cursor, asset_id: int, fallback_quantity: Optional[float]) -> float:
    row = cursor.execute(
        "SELECT COALESCE(SUM(quantity), 0.0) AS qty, COUNT(*) AS cnt FROM holding_lots WHERE asset_id = ?",
        (asset_id,),
    ).fetchone()
    if row and int(row["cnt"] or 0) > 0:
        return float(row["qty"] or 0.0)
    return float(fallback_quantity or 0.0)


def refresh_mutual_fund_navs(
    conn,
    asset_id: Optional[int] = None,
    nav_map: Optional[Dict[str, Tuple[float, str, str]]] = None,
) -> dict:
    """Updates Mutual Fund assets that have metadata_json.amfi_scheme_code set.

    When nav_map is None, fetches live data from AMFI's public feed.
    Recomputes current_value = round(units * nav, 2) using holding_lots sum when
    lots exist, else assets.quantity. Stores last_nav and last_nav_date in
    metadata_json.
    """
    cursor = conn.cursor()
    query = """
        SELECT a.id, a.name, a.quantity, a.current_value, a.metadata_json
        FROM assets a
        JOIN categories c ON c.id = a.category_id
        WHERE c.name = 'Mutual Fund'
    """
    params: Tuple = ()
    if asset_id is not None:
        query += " AND a.id = ?"
        params = (asset_id,)
    rows = cursor.execute(query, params).fetchall()

    # Collect eligible rows first so we don't make a network call when nothing has a code.
    targets = []
    skipped = []
    for r in rows:
        try:
            meta = json.loads(r["metadata_json"] or "{}")
            if not isinstance(meta, dict):
                meta = {}
        except ValueError:
            meta = {}
        code = str(meta.get("amfi_scheme_code") or "").strip()
        if not code:
            skipped.append({"id": r["id"], "name": r["name"], "reason": "no amfi_scheme_code set"})
            continue
        if not code.isdigit():
            skipped.append({"id": r["id"], "name": r["name"], "reason": f"invalid amfi_scheme_code '{code}'"})
            continue
        units = _holding_units(cursor, r["id"], r["quantity"])
        if units <= 0:
            skipped.append({"id": r["id"], "name": r["name"], "reason": "no units recorded"})
            continue
        targets.append((r, meta, code, units))

    if not targets:
        return {"status": "success", "updated": [], "skipped": skipped, "nav_count": 0}

    feed = nav_map if nav_map is not None else fetch_amfi_navs()
    updated = []
    for r, meta, code, units in targets:
        entry = feed.get(code)
        if entry is None:
            skipped.append({"id": r["id"], "name": r["name"], "reason": f"scheme code {code} not found in AMFI feed"})
            continue
        nav, nav_date, scheme_name = entry
        old_value = float(r["current_value"] or 0.0)
        new_value = round(units * nav, 2)
        meta["last_nav"] = nav
        meta["last_nav_date"] = nav_date
        cursor.execute(
            "UPDATE assets SET current_value = ?, metadata_json = ? WHERE id = ?",
            (new_value, json.dumps(meta), r["id"]),
        )
        updated.append({
            "id": r["id"],
            "name": r["name"],
            "scheme_code": code,
            "scheme_name": scheme_name,
            "units": round(units, 4),
            "nav": nav,
            "nav_date": nav_date,
            "old_value": round(old_value, 2),
            "new_value": new_value,
        })

    if updated:
        conn.commit()
        logger.info(f"[NAV] Updated {len(updated)} mutual fund(s) from AMFI feed ({len(skipped)} skipped).")
    return {"status": "success", "updated": updated, "skipped": skipped, "nav_count": len(feed)}
