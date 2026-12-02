import sqlite3
from typing import List, Dict, Any, Optional


def _add_column_if_missing(cur: sqlite3.Cursor, table: str, column: str, col_type: str) -> None:
    cur.execute(f"PRAGMA table_info({table});")
    cols = [row["name"] for row in cur.fetchall()]
    if column not in cols:
        cur.execute(f"ALTER TABLE {table} ADD COLUMN {column} {col_type};")

def get_connection(db_path: str) -> sqlite3.Connection:
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    return conn


def init_sales_records_table(db_path: str) -> None:
    """
    Create sales_records table if it doesn't exist.
    """
    conn = get_connection(db_path)
    cur = conn.cursor()

    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS sales_records (
            id INTEGER PRIMARY KEY AUTOINCREMENT,

            part_number TEXT NOT NULL,
            part_description TEXT,
            quantity_sold INTEGER NOT NULL,
            sale_date TEXT NOT NULL,
            unit_price REAL NOT NULL,
            customer_id TEXT,
            location TEXT,

            -- good audit fields
            source_filename TEXT NOT NULL,
            inserted_datetime TEXT NOT NULL,

            -- NEW: upload batch id (links to upload_history.id)
            batch_id INTEGER
        );
        """
    )

    # migration for older DBs
    _add_column_if_missing(cur, "sales_records", "batch_id", "INTEGER")

    conn.commit()
    conn.close()


def insert_sales_records(db_path: str, rows: List[Dict[str, Any]]) -> int:
    """
    Insert many rows into sales_records.
    Returns number of inserted rows.
    """
    if not rows:
        return 0

    conn = get_connection(db_path)
    cur = conn.cursor()

    cur.executemany(
        """
        INSERT INTO sales_records (
            part_number, part_description, quantity_sold, sale_date, unit_price,
            customer_id, location, source_filename, inserted_datetime, batch_id
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
        """,
        [
            (
                r["part_number"],
                r["part_description"],
                r["quantity_sold"],
                r["sale_date"],
                r["unit_price"],
                r["customer_id"],
                r["location"],
                r["source_filename"],
                r["inserted_datetime"],
                r.get("batch_id"),
            )
            for r in rows
        ],
    )

    conn.commit()
    inserted = cur.rowcount
    conn.close()
    return inserted



def init_upload_history_table(db_path: str) -> None:
    """
    Create upload_history table if it doesn't exist.
    """
    conn = get_connection(db_path)
    cur = conn.cursor()

    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS upload_history (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            filename TEXT NOT NULL,
            upload_datetime TEXT NOT NULL,
            status TEXT NOT NULL,          -- 'Processing' / 'Success' / 'Failed' / 'Cancelled'
            remarks TEXT,

            -- NEW: duplicate control + batch metadata
            file_hash TEXT,
            upload_type TEXT,
            records_inserted INTEGER NOT NULL DEFAULT 0,

            -- NEW: validation summary (business-grade upload)
            total_rows INTEGER NOT NULL DEFAULT 0,
            failed_rows INTEGER NOT NULL DEFAULT 0,
            error_summary_json TEXT,
            error_file_path TEXT
        );
        """
    )

    # migration for older DBs
    _add_column_if_missing(cur, "upload_history", "file_hash", "TEXT")
    _add_column_if_missing(cur, "upload_history", "upload_type", "TEXT")
    _add_column_if_missing(cur, "upload_history", "records_inserted", "INTEGER NOT NULL DEFAULT 0")
    _add_column_if_missing(cur, "upload_history", "total_rows", "INTEGER NOT NULL DEFAULT 0")
    _add_column_if_missing(cur, "upload_history", "failed_rows", "INTEGER NOT NULL DEFAULT 0")
    _add_column_if_missing(cur, "upload_history", "error_summary_json", "TEXT")
    _add_column_if_missing(cur, "upload_history", "error_file_path", "TEXT")

    conn.commit()
    conn.close()


def insert_upload_history(
    db_path: str,
    filename: str,
    upload_datetime: str,
    status: str,
    remarks: str,
    file_hash: Optional[str] = None,
    upload_type: Optional[str] = None,
    records_inserted: int = 0,
    total_rows: int = 0,
    failed_rows: int = 0,
    error_summary_json: Optional[str] = None,
    error_file_path: Optional[str] = None,
) -> None:
    """
    Insert one upload history record.
    """
    conn = get_connection(db_path)
    cur = conn.cursor()

    cur.execute(
        """
        INSERT INTO upload_history (filename, upload_datetime, status, remarks, file_hash, upload_type, records_inserted, total_rows, failed_rows, error_summary_json, error_file_path)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
        """,
        (filename, upload_datetime, status, remarks, file_hash, upload_type, records_inserted, total_rows, failed_rows, error_summary_json, error_file_path),
    )

    conn.commit()
    conn.close()


def fetch_upload_history(db_path: str, limit: int = 50) -> List[Dict[str, Any]]:
    """
    Return recent upload history rows (latest first).
    """
    conn = get_connection(db_path)
    cur = conn.cursor()

    cur.execute(
        """
        SELECT id, filename, upload_datetime, status, remarks, file_hash, upload_type, records_inserted, total_rows, failed_rows, error_summary_json, error_file_path
        FROM upload_history
        ORDER BY id DESC
        LIMIT ?;
        """,
        (limit,),
    )

    rows = cur.fetchall()
    conn.close()

    return [dict(r) for r in rows]



def get_upload_history_by_id(db_path: str, record_id: int) -> Optional[Dict[str, Any]]:
    conn = get_connection(db_path)
    cur = conn.cursor()
    cur.execute(
        """
        SELECT id, filename, upload_datetime, status, remarks, file_hash, upload_type, records_inserted,
               total_rows, failed_rows, error_summary_json, error_file_path
        FROM upload_history
        WHERE id = ?;
        """,
        (record_id,),
    )
    row = cur.fetchone()
    conn.close()
    return dict(row) if row else None


def delete_upload_history(db_path: str, record_id: int) -> None:
    """
    Delete a history record by ID.
    """
    conn = get_connection(db_path)
    cur = conn.cursor()

    cur.execute("DELETE FROM upload_history WHERE id = ?;", (record_id,))
    conn.commit()
    conn.close()


# ----------------------------
# Upload batch helpers (upload_history is the batch registry)
# ----------------------------
def create_upload_batch(db_path: str, filename: str, upload_datetime: str, upload_type: str, file_hash: str) -> int:
    """Create a Processing batch and return its id (used as batch_id in data tables)."""
    conn = get_connection(db_path)
    cur = conn.cursor()
    cur.execute(
        """
        INSERT INTO upload_history (filename, upload_datetime, status, remarks, file_hash, upload_type, records_inserted, total_rows, failed_rows, error_summary_json, error_file_path)
        VALUES (?, ?, 'Processing', '', ?, ?, 0, 0, 0, NULL, NULL);
        """,
        (filename, upload_datetime, file_hash, upload_type),
    )
    conn.commit()
    batch_id = cur.lastrowid
    conn.close()
    return batch_id


def update_upload_batch(db_path: str, batch_id: int, status: str, remarks: str, records_inserted: int,
                      total_rows: Optional[int] = None,
                      failed_rows: Optional[int] = None,
                      error_summary_json: Optional[str] = None,
                      error_file_path: Optional[str] = None) -> None:
    conn = get_connection(db_path)
    cur = conn.cursor()

    fields = ["status=?", "remarks=?", "records_inserted=?"]
    params: List[Any] = [status, remarks, int(records_inserted)]

    if total_rows is not None:
        fields.append("total_rows=?")
        params.append(int(total_rows))
    if failed_rows is not None:
        fields.append("failed_rows=?")
        params.append(int(failed_rows))
    if error_summary_json is not None:
        fields.append("error_summary_json=?")
        params.append(error_summary_json)
    if error_file_path is not None:
        fields.append("error_file_path=?")
        params.append(error_file_path)

    params.append(int(batch_id))

    cur.execute(
        f"UPDATE upload_history SET {', '.join(fields)} WHERE id=?;",
        tuple(params),
    )

    conn.commit()
    conn.close()


def find_latest_success_batch_by_hash(db_path: str, file_hash: str, upload_type: str) -> Optional[Dict[str, Any]]:
    conn = get_connection(db_path)
    cur = conn.cursor()
    cur.execute(
        """
        SELECT id, filename, upload_datetime
        FROM upload_history
        WHERE file_hash = ? AND upload_type = ? AND status = 'Success'
        ORDER BY id DESC
        LIMIT 1;
        """,
        (file_hash, upload_type),
    )
    row = cur.fetchone()
    conn.close()
    return dict(row) if row else None


def delete_batch_data(db_path: str, batch_id: int) -> None:
    """Delete data rows linked to batch_id, then remove the batch record."""
    conn = get_connection(db_path)
    cur = conn.cursor()

    cur.execute("SELECT upload_type FROM upload_history WHERE id=?;", (batch_id,))
    r = cur.fetchone()
    upload_type = r["upload_type"] if r else None

    if upload_type == "sales":
        cur.execute("DELETE FROM sales_records WHERE batch_id = ?;", (batch_id,))
    elif upload_type == "products":
        cur.execute("DELETE FROM products WHERE batch_id = ?;", (batch_id,))
    elif upload_type == "inventory":
        cur.execute("DELETE FROM inventory WHERE batch_id = ?;", (batch_id,))

    cur.execute("DELETE FROM upload_history WHERE id=?;", (batch_id,))
    conn.commit()
    conn.close()




# ----------------------------
# Helpers
# ----------------------------
def get_all_product_part_numbers(db_path: str) -> set[str]:
    conn = get_connection(db_path)
    cur = conn.cursor()
    cur.execute("SELECT part_number FROM products;")
    rows = cur.fetchall()
    conn.close()
    return {str(r["part_number"]).strip() for r in rows if r["part_number"] is not None}
# ----------------------------
# NEW: Products (Product Master)
# ----------------------------
def init_products_table(db_path: str) -> None:
    """
    Create products table if it doesn't exist.
    """
    conn = get_connection(db_path)
    cur = conn.cursor()

    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS products (
            part_number TEXT PRIMARY KEY,
            part_name TEXT,
            category TEXT,
            unit_cost REAL,
            source_filename TEXT NOT NULL,
            inserted_datetime TEXT NOT NULL,
            batch_id INTEGER
        );
        """
    )

    _add_column_if_missing(cur, "products", "batch_id", "INTEGER")

    conn.commit()
    conn.close()


def upsert_products(db_path: str, rows: List[Dict[str, Any]]) -> int:
    """
    Insert/update rows into products (by part_number).
    Returns number of processed rows.
    """
    if not rows:
        return 0

    conn = get_connection(db_path)
    cur = conn.cursor()

    cur.executemany(
        """
        INSERT INTO products (
            part_number, part_name, category, unit_cost,
            source_filename, inserted_datetime, batch_id
        )
        VALUES (?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(part_number) DO UPDATE SET
            part_name=excluded.part_name,
            category=excluded.category,
            unit_cost=excluded.unit_cost,
            source_filename=excluded.source_filename,
            inserted_datetime=excluded.inserted_datetime,
            batch_id=excluded.batch_id;
        """,
        [
            (
                r["part_number"],
                r.get("part_name", ""),
                r.get("category", ""),
                r.get("unit_cost", None),
                r["source_filename"],
                r["inserted_datetime"],
                r.get("batch_id"),
            )
            for r in rows
        ],
    )

    conn.commit()
    processed = cur.rowcount
    conn.close()
    return processed


# ----------------------------
# NEW: Inventory (Current Stock + Start Date)
# ----------------------------
def init_inventory_table(db_path: str) -> None:
    """
    Create inventory table if it doesn't exist.
    Also ensures schema is upgraded (e.g., reorder_level column).
    """
    conn = get_connection(db_path)
    cur = conn.cursor()

    # Base table (new installs)
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS inventory (
            part_number TEXT PRIMARY KEY,
            current_stock_qty INTEGER NOT NULL,
            stock_start_date TEXT NOT NULL,
            reorder_level INTEGER NOT NULL DEFAULT 0,
            source_filename TEXT NOT NULL,
            inserted_datetime TEXT NOT NULL,
            batch_id INTEGER
        );
        """
    )

    # Lightweight migration for older DBs (add reorder_level if missing)
    cur.execute("PRAGMA table_info(inventory);")
    cols = [row["name"] for row in cur.fetchall()]
    if "reorder_level" not in cols:
        cur.execute("ALTER TABLE inventory ADD COLUMN reorder_level INTEGER NOT NULL DEFAULT 0;")

    _add_column_if_missing(cur, "inventory", "batch_id", "INTEGER")

    conn.commit()
    conn.close()


def upsert_inventory(db_path: str, rows: List[Dict[str, Any]]) -> int:
    """
    Insert/update rows into inventory (by part_number).
    Returns number of processed rows.
    """
    if not rows:
        return 0

    conn = get_connection(db_path)
    cur = conn.cursor()

    cur.executemany(
        """
        INSERT INTO inventory (
            part_number, current_stock_qty, stock_start_date,
            source_filename, inserted_datetime, batch_id
        )
        VALUES (?, ?, ?, ?, ?, ?)
        ON CONFLICT(part_number) DO UPDATE SET
            current_stock_qty=excluded.current_stock_qty,
            stock_start_date=excluded.stock_start_date,
            source_filename=excluded.source_filename,
            inserted_datetime=excluded.inserted_datetime,
            batch_id=excluded.batch_id;
        """,
        [
            (
                r["part_number"],
                r["current_stock_qty"],
                r["stock_start_date"],
                r["source_filename"],
                r["inserted_datetime"],
                r.get("batch_id"),
            )
            for r in rows
        ],
    )

    conn.commit()
    processed = cur.rowcount
    conn.close()
    return processed


# ----------------------------
# Monthly Sales Report
# ----------------------------

def get_monthly_sales_report(db_path: str, month: int, year: int) -> List[Dict[str, Any]]:
    """
    Monthly Sales Report

    Returns rows like:
    - part_number
    - part_name
    - category
    - total_qty
    - unit_cost
    - total_value

    Notes:
    - Assumes sale_date is stored like 'YYYY-MM-DD' (TEXT).
    - Joins with products table on part_number to get part_name/category/unit_cost.
    """
    # Ensure month is 2 digits (e.g., 1 -> '01')
    month_str = str(month).zfill(2)
    year_str = str(year)

    conn = get_connection(db_path)
    cur = conn.cursor()

    # We LEFT JOIN so the report still shows sales rows even if product master is missing.
    # If product master missing, unit_cost becomes 0 and part_name/category fallback.
    cur.execute(
        """
        SELECT
            s.part_number AS part_number,
            COALESCE(p.part_name, s.part_description, '') AS part_name,
            COALESCE(p.category, '') AS category,

            SUM(CAST(s.quantity_sold AS INTEGER)) AS total_qty,

            COALESCE(CAST(p.unit_cost AS REAL), 0) AS unit_cost,

            ROUND(
                SUM(CAST(s.quantity_sold AS INTEGER)) * COALESCE(CAST(p.unit_cost AS REAL), 0),
                2
            ) AS total_value

        FROM sales_records s
        LEFT JOIN products p
            ON p.part_number = s.part_number

        WHERE substr(s.sale_date, 1, 4) = ?
          AND substr(s.sale_date, 6, 2) = ?

        GROUP BY
            s.part_number,
            COALESCE(p.part_name, s.part_description, ''),
            COALESCE(p.category, ''),
            COALESCE(CAST(p.unit_cost AS REAL), 0)

        ORDER BY total_value DESC;
        """,
        (year_str, month_str),
    )

    rows = cur.fetchall()
    conn.close()

    return [dict(r) for r in rows]


# ----------------------------
# Stock Aging Report
# ----------------------------

def get_stock_aging_report(
    db_path: str,
    status_filter: str,
    year: int
) -> List[Dict[str, Any]]:
    """
    Stock Aging Report

    Uses:
    - inventory(part_number, current_stock_qty, stock_start_date)
    - products(part_number, part_name, category, unit_cost)
    - sales_records(part_number, sale_date)

    Returns:
    - part_number, part_name, category
    - current_stock_qty, unit_cost, stock_value
    - stock_start_date, days_in_stock
    - last_sale_date, days_since_last_sale
    - status (Normal / Slow Moving / Obsolete)

    Status Rules:
    - Slow Moving: days_since_last_sale >= 90 OR (no sale AND days_in_stock >= 90)
    - Obsolete:    days_since_last_sale >= 180 OR (no sale AND days_in_stock >= 180)
    """

    status_filter = (status_filter or "show_all").strip().lower()

    # Use end-of-year date for stable reporting:
    # e.g., year=2024 => ref_date=2024-12-31
    ref_date = f"{int(year)}-12-31"

    conn = get_connection(db_path)
    cur = conn.cursor()

    cur.execute(
        """
        WITH last_sales AS (
            SELECT
                part_number,
                MAX(sale_date) AS last_sale_date
            FROM sales_records
            WHERE sale_date <= ?
            GROUP BY part_number
        )
        SELECT
            i.part_number AS part_number,

            COALESCE(p.part_name, '') AS part_name,
            COALESCE(p.category, '') AS category,

            CAST(i.current_stock_qty AS INTEGER) AS current_stock_qty,
            COALESCE(CAST(p.unit_cost AS REAL), 0) AS unit_cost,

            ROUND(CAST(i.current_stock_qty AS REAL) * COALESCE(CAST(p.unit_cost AS REAL), 0), 2) AS stock_value,

            i.stock_start_date AS stock_start_date,

            CAST(ROUND(julianday(?) - julianday(i.stock_start_date), 0) AS INTEGER) AS days_in_stock,

            ls.last_sale_date AS last_sale_date,

            CASE
                WHEN ls.last_sale_date IS NULL THEN NULL
                ELSE CAST(ROUND(julianday(?) - julianday(ls.last_sale_date), 0) AS INTEGER)
            END AS days_since_last_sale,

            CASE
                WHEN (
                    (ls.last_sale_date IS NULL AND (julianday(?) - julianday(i.stock_start_date)) >= 180)
                    OR
                    (ls.last_sale_date IS NOT NULL AND (julianday(?) - julianday(ls.last_sale_date)) >= 180)
                ) THEN 'Obsolete'
                WHEN (
                    (ls.last_sale_date IS NULL AND (julianday(?) - julianday(i.stock_start_date)) >= 90)
                    OR
                    (ls.last_sale_date IS NOT NULL AND (julianday(?) - julianday(ls.last_sale_date)) >= 90)
                ) THEN 'Slow Moving'
                ELSE 'Normal'
            END AS status

        FROM inventory i
        LEFT JOIN products p
            ON p.part_number = i.part_number
        LEFT JOIN last_sales ls
            ON ls.part_number = i.part_number

        WHERE i.stock_start_date IS NOT NULL
          AND i.stock_start_date <= ?

        ORDER BY status DESC, days_since_last_sale DESC, days_in_stock DESC;
        """,
        (
            ref_date,   # last_sales filter
            ref_date,   # days_in_stock reference
            ref_date,   # days_since_last_sale reference

            ref_date, ref_date,  # obsolete checks
            ref_date, ref_date,  # slow checks

            ref_date,   # stock_start_date <= ref_date
        )
    )

    rows = [dict(r) for r in cur.fetchall()]
    conn.close()

    # Apply status_filter in Python (simple & clear)
    if status_filter in ("slow_moving", "slow", "slow-moving"):
        rows = [r for r in rows if r.get("status") == "Slow Moving"]
    elif status_filter in ("obsolete",):
        rows = [r for r in rows if r.get("status") == "Obsolete"]
    # else show_all -> no filtering

    return rows



# ----------------------------
# Dashboard (KPIs + Charts)
# ----------------------------

def get_total_products(db_path: str) -> int:
    """
    KPI: Total Products (unique SKUs)
    Requirement says: products table
    """
    conn = get_connection(db_path)
    cur = conn.cursor()

    cur.execute("SELECT COUNT(*) AS cnt FROM products;")
    row = cur.fetchone()
    conn.close()

    return int(row["cnt"] or 0)


def get_total_sales_current_month(db_path: str) -> int:
    """
    KPI: Total Sales (Current Month) -> total quantity sold in current month
    Uses sales_records.sale_date stored as 'YYYY-MM-DD'
    """
    conn = get_connection(db_path)
    cur = conn.cursor()

    cur.execute(
        """
        SELECT COALESCE(SUM(CAST(quantity_sold AS INTEGER)), 0) AS total_qty
        FROM sales_records
        WHERE substr(sale_date, 1, 7) = substr(date('now'), 1, 7);
        """
    )
    row = cur.fetchone()
    conn.close()

    return int(row["total_qty"] or 0)


def get_slow_moving_parts(db_path: str, threshold_days: int = 90) -> int:
    """
    KPI: Slow-Moving Parts (count of SKUs)
    Suggested rule:
    - days_since_last_sale >= 90
      OR
    - (no sale AND days_in_stock >= 90)

    We treat INVENTORY as the base list of SKUs (inventory health).
    """
    conn = get_connection(db_path)
    cur = conn.cursor()

    cur.execute(
        """
        WITH last_sales AS (
            SELECT part_number, MAX(sale_date) AS last_sale_date
            FROM sales_records
            GROUP BY part_number
        )
        SELECT COUNT(DISTINCT i.part_number) AS cnt
        FROM inventory i
        LEFT JOIN last_sales ls
            ON ls.part_number = i.part_number
        WHERE
            (
                ls.last_sale_date IS NOT NULL
                AND (julianday(date('now')) - julianday(ls.last_sale_date)) >= ?
            )
            OR
            (
                ls.last_sale_date IS NULL
                AND (julianday(date('now')) - julianday(i.stock_start_date)) >= ?
            );
        """,
        (threshold_days, threshold_days),
    )
    row = cur.fetchone()
    conn.close()

    return int(row["cnt"] or 0)


def get_obsolete_parts(db_path: str, threshold_days: int = 180) -> int:
    """
    KPI: Obsolete Parts (count of SKUs)
    Suggested rule:
    - days_since_last_sale >= 180
      OR
    - (no sale AND days_in_stock >= 180)
    """
    conn = get_connection(db_path)
    cur = conn.cursor()

    cur.execute(
        """
        WITH last_sales AS (
            SELECT part_number, MAX(sale_date) AS last_sale_date
            FROM sales_records
            GROUP BY part_number
        )
        SELECT COUNT(DISTINCT i.part_number) AS cnt
        FROM inventory i
        LEFT JOIN last_sales ls
            ON ls.part_number = i.part_number
        WHERE
            (
                ls.last_sale_date IS NOT NULL
                AND (julianday(date('now')) - julianday(ls.last_sale_date)) >= ?
            )
            OR
            (
                ls.last_sale_date IS NULL
                AND (julianday(date('now')) - julianday(i.stock_start_date)) >= ?
            );
        """,
        (threshold_days, threshold_days),
    )
    row = cur.fetchone()
    conn.close()

    return int(row["cnt"] or 0)


def get_sales_trend_last_6_months(db_path: str) -> List[Dict[str, Any]]:
    """
    Chart: Sales Trend (last 6 months)
    Returns:
      [{"month": "2025-08", "qty": 120}, ...]
    """
    conn = get_connection(db_path)
    cur = conn.cursor()

    # Start from the first day of the month, 5 months ago (inclusive => 6 months total incl current)
    cur.execute(
        """
        SELECT
            substr(sale_date, 1, 7) AS month,
            COALESCE(SUM(CAST(quantity_sold AS INTEGER)), 0) AS qty
        FROM sales_records
        WHERE date(sale_date) >= date('now', 'start of month', '-5 months')
        GROUP BY substr(sale_date, 1, 7)
        ORDER BY month ASC;
        """
    )

    rows = cur.fetchall()
    conn.close()
    return [{"month": r["month"], "qty": int(r["qty"] or 0)} for r in rows]


def get_top_5_products_current_month(db_path: str) -> List[Dict[str, Any]]:
    """
    Chart: Top 5 Products by qty (current month)
    Returns:
      [{"sku": "PN-003", "name": "Brake Pad Front", "qty": 45}, ...]
    """
    conn = get_connection(db_path)
    cur = conn.cursor()

    cur.execute(
        """
        SELECT
            s.part_number AS sku,
            COALESCE(p.part_name, '') AS name,
            COALESCE(SUM(CAST(s.quantity_sold AS INTEGER)), 0) AS qty
        FROM sales_records s
        LEFT JOIN products p
            ON p.part_number = s.part_number
        WHERE substr(s.sale_date, 1, 7) = substr(date('now'), 1, 7)
        GROUP BY s.part_number, p.part_name
        ORDER BY qty DESC
        LIMIT 5;
        """
    )

    rows = cur.fetchall()
    conn.close()

    result = []
    for r in rows:
        result.append({
            "sku": r["sku"],
            "name": (r["name"] or "").strip() or "Unknown Part",
            "qty": int(r["qty"] or 0)
        })

    return result
# ----------------------------
# Inventory & SKU Management
# ----------------------------

def get_inventory_items(db_path: str) -> List[Dict[str, Any]]:
    """
    Returns inventory rows joined with products where possible.
    """
    conn = get_connection(db_path)
    cur = conn.cursor()
    cur.execute(
        """
        SELECT
            i.part_number AS part_number,
            COALESCE(p.part_name, '') AS part_name,
            COALESCE(p.category, '') AS category,
            COALESCE(CAST(p.unit_cost AS REAL), 0) AS unit_cost,
            CAST(i.current_stock_qty AS INTEGER) AS current_stock_qty,
            i.stock_start_date AS stock_start_date,
            CAST(COALESCE(i.reorder_level, 0) AS INTEGER) AS reorder_level
        FROM inventory i
        LEFT JOIN products p
            ON p.part_number = i.part_number
        ORDER BY i.part_number ASC;
        """
    )
    rows = [dict(r) for r in cur.fetchall()]
    conn.close()
    return rows


def add_or_update_sku(
    db_path: str,
    part_number: str,
    part_name: str,
    category: str,
    unit_cost: Optional[float],
    current_stock_qty: int,
    stock_start_date: str,
    reorder_level: int,
    source_filename: str,
    inserted_datetime: str
) -> None:
    """
    Creates/updates both product master and inventory in one call.
    """
    # Upsert product (if name/category/cost provided)
    if part_name or category or unit_cost is not None:
        upsert_products(db_path, [{
            "part_number": part_number,
            "part_name": part_name or "",
            "category": category or "",
            "unit_cost": unit_cost,
            "source_filename": source_filename,
            "inserted_datetime": inserted_datetime,
        }])

    conn = get_connection(db_path)
    cur = conn.cursor()
    cur.execute(
        """
        INSERT INTO inventory (
            part_number, current_stock_qty, stock_start_date, reorder_level,
            source_filename, inserted_datetime
        )
        VALUES (?, ?, ?, ?, ?, ?)
        ON CONFLICT(part_number) DO UPDATE SET
            current_stock_qty=excluded.current_stock_qty,
            stock_start_date=excluded.stock_start_date,
            reorder_level=excluded.reorder_level,
            source_filename=excluded.source_filename,
            inserted_datetime=excluded.inserted_datetime;
        """,
        (
            part_number,
            int(current_stock_qty),
            stock_start_date,
            int(reorder_level),
            source_filename,
            inserted_datetime,
        )
    )
    conn.commit()
    conn.close()


def update_inventory_fields(
    db_path: str,
    part_number: str,
    current_stock_qty: int,
    reorder_level: int,
    stock_start_date: Optional[str] = None
) -> None:
    conn = get_connection(db_path)
    cur = conn.cursor()
    if stock_start_date:
        cur.execute(
            """
            UPDATE inventory
            SET current_stock_qty = ?,
                reorder_level = ?,
                stock_start_date = ?
            WHERE part_number = ?;
            """,
            (int(current_stock_qty), int(reorder_level), stock_start_date, part_number)
        )
    else:
        cur.execute(
            """
            UPDATE inventory
            SET current_stock_qty = ?,
                reorder_level = ?
            WHERE part_number = ?;
            """,
            (int(current_stock_qty), int(reorder_level), part_number)
        )
    conn.commit()
    conn.close()


def delete_inventory_sku(db_path: str, part_number: str) -> None:
    """Deletes only the inventory row (keeps product master + sales history)."""
    conn = get_connection(db_path)
    cur = conn.cursor()
    cur.execute("DELETE FROM inventory WHERE part_number = ?;", (part_number,))
    conn.commit()
    conn.close()


# ----------------------------
# Forecasting + Alerts
# ----------------------------

def get_forecast_data(db_path: str, horizon_days: int = 7, lookback_days: int = 30) -> List[Dict[str, Any]]:
    """
    Simple, explainable forecasting:
    - avg_daily_demand = total_qty_sold_last_N_days / lookback_days
    - forecast = avg_daily_demand * horizon_days
    - suggested_reorder = max(forecast - current_stock_qty, 0)
    """
    conn = get_connection(db_path)
    cur = conn.cursor()

    # Sum sales per SKU over last N days
    cur.execute(
        """
        WITH recent_sales AS (
            SELECT
                part_number,
                SUM(CAST(quantity_sold AS INTEGER)) AS total_qty
            FROM sales_records
            WHERE date(sale_date) >= date('now', ?)
            GROUP BY part_number
        )
        SELECT
            i.part_number AS part_number,
            COALESCE(p.part_name, '') AS part_name,
            CAST(i.current_stock_qty AS INTEGER) AS current_stock_qty,
            CAST(COALESCE(i.reorder_level, 0) AS INTEGER) AS reorder_level,
            COALESCE(rs.total_qty, 0) AS total_qty
        FROM inventory i
        LEFT JOIN products p ON p.part_number = i.part_number
        LEFT JOIN recent_sales rs ON rs.part_number = i.part_number
        ORDER BY i.part_number ASC;
        """,
        (f'-{int(lookback_days)} day',)
    )

    rows = cur.fetchall()
    conn.close()

    result = []
    for r in rows:
        total_qty = int(r["total_qty"] or 0)
        avg_daily = total_qty / float(lookback_days) if lookback_days else 0.0
        forecast = avg_daily * float(horizon_days)

        # Fallback: if no sales at all, use reorder_level as a proxy (never 0)
        if total_qty == 0:
            avg_daily = max(int(r["reorder_level"] or 0) / 10.0, 1.0)
            forecast = avg_daily * float(horizon_days)

        suggested = max(int(round(forecast)) - int(r["current_stock_qty"] or 0), 0)

        result.append({
            "part_number": r["part_number"],
            "part_name": (r["part_name"] or "").strip() or "Unknown Part",
            "current_stock_qty": int(r["current_stock_qty"] or 0),
            "avg_daily_demand": round(avg_daily, 2),
            "forecast_horizon_qty": int(round(forecast)),
            "suggested_reorder": int(suggested),
        })

    return result


def get_alerts(db_path: str, slow_days: int = 90) -> Dict[str, List[Dict[str, Any]]]:
    """
    Returns:
    - out_of_stock: stock == 0
    - low_stock:    0 < stock <= reorder_level
    - slow_moving:  last sale >= slow_days OR no sale and days_in_stock >= slow_days
    """
    conn = get_connection(db_path)
    cur = conn.cursor()

    cur.execute(
        """
        WITH last_sales AS (
            SELECT part_number, MAX(sale_date) AS last_sale_date
            FROM sales_records
            GROUP BY part_number
        )
        SELECT
            i.part_number AS part_number,
            COALESCE(p.part_name, '') AS part_name,
            CAST(i.current_stock_qty AS INTEGER) AS current_stock_qty,
            CAST(COALESCE(i.reorder_level, 0) AS INTEGER) AS reorder_level,
            i.stock_start_date AS stock_start_date,
            ls.last_sale_date AS last_sale_date,
            CAST(ROUND(julianday('now') - julianday(i.stock_start_date), 0) AS INTEGER) AS days_in_stock,
            CASE
                WHEN ls.last_sale_date IS NULL THEN NULL
                ELSE CAST(ROUND(julianday('now') - julianday(ls.last_sale_date), 0) AS INTEGER)
            END AS days_since_last_sale
        FROM inventory i
        LEFT JOIN products p ON p.part_number = i.part_number
        LEFT JOIN last_sales ls ON ls.part_number = i.part_number
        ORDER BY i.part_number ASC;
        """
    )

    rows = [dict(r) for r in cur.fetchall()]
    conn.close()

    low_stock, out_of_stock, slow_moving = [], [], []

    for r in rows:
        stock = int(r.get("current_stock_qty") or 0)
        reorder = int(r.get("reorder_level") or 0)

        if stock == 0:
            out_of_stock.append(r)
        elif stock <= reorder:
            low_stock.append(r)

        days_since = r.get("days_since_last_sale")
        days_in = r.get("days_in_stock")

        is_slow = False
        if days_since is not None and days_since >= slow_days:
            is_slow = True
        elif days_since is None and days_in is not None and days_in >= slow_days:
            is_slow = True

        if is_slow:
            slow_moving.append(r)

    return {
        "low_stock": low_stock,
        "out_of_stock": out_of_stock,
        "slow_moving": slow_moving
    }