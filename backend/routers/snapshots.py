"""Monthly net-worth snapshot routes."""
import json

from fastapi import APIRouter, Form, HTTPException

from backend.db import get_db_connection

router = APIRouter()

# --- Snapshots Router ---
@router.get("/api/snapshots")
def get_snapshots():
    conn = get_db_connection()
    cursor = conn.cursor()
    try:
        cursor.execute("SELECT * FROM snapshots ORDER BY month ASC")
        return [dict(row) for row in cursor.fetchall()]
    finally:
        conn.close()

@router.post("/api/snapshots")
def create_snapshot(month: str = Form(...), snapshot_data_str: str = Form(...)):
    """
    Saves a monthly snapshot. The frontend submits a snapshot month YYYY-MM
    and a JSON representation of all current financial objects.
    """
    conn = get_db_connection()
    cursor = conn.cursor()
    try:
        data = json.loads(snapshot_data_str)
        
        # Calculate summary metrics for snapshot
        total_liquid = sum(float(a.get("current_balance") if a.get("current_balance") is not None else 0.0) for a in data.get("accounts", []))
        total_assets_val = sum(float(a.get("current_value") if a.get("current_value") is not None else 0.0) for a in data.get("assets", []))
        total_debt = sum(float(l.get("outstanding") if l.get("outstanding") is not None else 0.0) for l in data.get("liabilities", []))
        
        total_assets = total_liquid + total_assets_val
        net_worth = total_assets - total_debt
        
        cursor.execute(
            """INSERT INTO snapshots (month, net_worth, liquid_funds, total_assets, total_liabilities, snapshot_data)
               VALUES (?, ?, ?, ?, ?, ?)
               ON CONFLICT(month) DO UPDATE SET
               net_worth=excluded.net_worth,
               liquid_funds=excluded.liquid_funds,
               total_assets=excluded.total_assets,
               total_liabilities=excluded.total_liabilities,
               snapshot_data=excluded.snapshot_data""",
            (month, net_worth, total_liquid, total_assets, total_debt, snapshot_data_str)
        )
        conn.commit()
        return {"status": "success", "net_worth": net_worth}
    except Exception as e:
        conn.rollback()
        raise HTTPException(status_code=400, detail=str(e))
    finally:
        conn.close()

