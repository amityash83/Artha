"""Opt-in AMFI Mutual Fund NAV refresh (all tests use mock data, zero network calls)."""
import json

from fastapi.testclient import TestClient

import backend.nav_refresh as nav_refresh

SAMPLE_AMFI_TEXT = """Scheme Code;ISIN Div Payout/ ISIN Growth;ISIN Div Reinvestment;Scheme Name;Net Asset Value;Date

Open Ended Schemes(Equity Scheme - Flexi Cap Fund)

Parag Parikh Mutual Fund
122639;INF879O01027;-;Parag Parikh Flexi Cap Fund - Direct Plan - Growth;85.1234;18-Dec-2026
120503;INF846K01EW2;-;Axis ELSS Tax Saver Fund - Direct Plan - Growth;92.50;18-Dec-2026
999999;INF000000000;-;Zero Nav Fund;N.A.;18-Dec-2026
"""


def _cat_id(conn, name):
    return conn.execute("SELECT id FROM categories WHERE name = ?", (name,)).fetchone()["id"]


def _seed_fund(conn, name, meta, quantity=0.0, current_value=0.0, lots=None):
    conn.execute("INSERT OR IGNORE INTO people (id, name, role) VALUES (1, 'Asha', 'Primary Owner')")
    aid = conn.execute(
        "INSERT INTO assets (name, category_id, owner_id, quantity, current_value, metadata_json) VALUES (?, ?, 1, ?, ?, ?)",
        (name, _cat_id(conn, "Mutual Fund"), quantity, current_value, json.dumps(meta)),
    ).lastrowid
    for qty, price, pdate in (lots or []):
        conn.execute(
            "INSERT INTO holding_lots (asset_id, purchase_date, quantity, price_per_unit) VALUES (?, ?, ?, ?)",
            (aid, pdate, qty, price),
        )
    conn.commit()
    return aid


def test_parse_amfi_nav_text_skips_headers_and_invalid_rows():
    navs = nav_refresh.parse_amfi_nav_text(SAMPLE_AMFI_TEXT)
    assert set(navs.keys()) == {"122639", "120503"}
    assert navs["122639"] == (85.1234, "18-Dec-2026", "Parag Parikh Flexi Cap Fund - Direct Plan - Growth")
    assert navs["120503"][0] == 92.5


def test_refresh_updates_value_from_lots_and_persists_last_nav(initialized_db):
    aid = _seed_fund(
        initialized_db,
        "PPFAS Flexi Cap",
        {"amfi_scheme_code": "122639", "fund_type": "Equity"},
        current_value=50000.0,
        lots=[(100.0, 50.0, "2024-01-01"), (50.0, 60.0, "2025-01-01")],
    )
    nav_map = nav_refresh.parse_amfi_nav_text(SAMPLE_AMFI_TEXT)
    out = nav_refresh.refresh_mutual_fund_navs(initialized_db, nav_map=nav_map)
    assert len(out["updated"]) == 1
    assert out["skipped"] == []
    assert out["updated"][0]["units"] == 150.0
    assert out["updated"][0]["new_value"] == round(150.0 * 85.1234, 2)

    row = initialized_db.execute("SELECT current_value, metadata_json FROM assets WHERE id = ?", (aid,)).fetchone()
    assert row["current_value"] == round(150.0 * 85.1234, 2)
    meta = json.loads(row["metadata_json"])
    assert meta["last_nav"] == 85.1234
    assert meta["last_nav_date"] == "18-Dec-2026"
    assert meta["fund_type"] == "Equity"  # existing metadata preserved


def test_refresh_skips_funds_without_code_units_or_match(initialized_db):
    _seed_fund(initialized_db, "No code", {}, quantity=10.0)
    _seed_fund(initialized_db, "Bad code", {"amfi_scheme_code": "ABC"}, quantity=10.0)
    _seed_fund(initialized_db, "No units", {"amfi_scheme_code": "122639"}, quantity=0.0)
    _seed_fund(initialized_db, "Unknown scheme", {"amfi_scheme_code": "777777"}, quantity=10.0)
    nav_map = nav_refresh.parse_amfi_nav_text(SAMPLE_AMFI_TEXT)
    out = nav_refresh.refresh_mutual_fund_navs(initialized_db, nav_map=nav_map)
    assert out["updated"] == []
    assert len(out["skipped"]) == 4


def test_refresh_does_not_fetch_network_when_no_funds_have_scheme_code(initialized_db, monkeypatch):
    _seed_fund(initialized_db, "Manual Fund", {}, quantity=10.0)
    called = False

    def fail_if_called():
        nonlocal called
        called = True
        raise AssertionError("fetch_amfi_navs must not be called when no funds have a scheme code")

    monkeypatch.setattr(nav_refresh, "fetch_amfi_navs", fail_if_called)
    out = nav_refresh.refresh_mutual_fund_navs(initialized_db)
    assert not called and out["updated"] == [] and len(out["skipped"]) == 1


def test_refresh_navs_route(initialized_db, monkeypatch):
    from backend.main import app

    aid = _seed_fund(initialized_db, "Axis ELSS", {"amfi_scheme_code": "120503"}, quantity=20.0, current_value=1000.0)
    monkeypatch.setattr(nav_refresh, "fetch_amfi_navs", lambda: nav_refresh.parse_amfi_nav_text(SAMPLE_AMFI_TEXT))
    with TestClient(app) as client:
        res = client.post("/api/assets/refresh-navs", json={"asset_id": aid})
    assert res.status_code == 200
    body = res.json()
    assert len(body["updated"]) == 1
    assert body["updated"][0]["new_value"] == 1850.0
