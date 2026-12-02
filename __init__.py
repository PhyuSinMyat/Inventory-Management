import csv
import io
import os
import re
import hashlib
import json
from datetime import datetime

import pandas as pd

from werkzeug.utils import secure_filename
from werkzeug.exceptions import RequestEntityTooLarge

from flask import Flask, send_file, abort, render_template, redirect, url_for, request, flash, Response

from database import (
    init_sales_records_table,
    insert_sales_records,
    init_upload_history_table,
    insert_upload_history,
    fetch_upload_history,
    get_upload_history_by_id,
    delete_upload_history,

    # Batch upload helpers (implemented on top of upload_history)
    create_upload_batch,
    update_upload_batch,
    find_latest_success_batch_by_hash,
    delete_batch_data,

    init_products_table,
    upsert_products,
    init_inventory_table,
    upsert_inventory,

    # Report
    get_monthly_sales_report,
    get_stock_aging_report,

    # Dashboard
    get_total_products,
    get_total_sales_current_month,
    get_slow_moving_parts,
    get_obsolete_parts,
    get_sales_trend_last_6_months,
    get_top_5_products_current_month,

    # Inventory / Forecasting / Alerts (Integrated)
    get_inventory_items,
    add_or_update_sku,
    update_inventory_fields,
    delete_inventory_sku,
    get_forecast_data,
    get_alerts,
)

# app setup
app = Flask(__name__)
app.secret_key = "dev-key"

app.config["UPLOAD_FOLDER"] = os.path.join(app.root_path, "uploads")
app.config["MAX_CONTENT_LENGTH"] = 10 * 1024 * 1024  # 10MB
app.config["DB_PATH"] = os.path.join(app.root_path, "inventory.db")

# Create tables once when app starts
init_upload_history_table(app.config["DB_PATH"])
init_sales_records_table(app.config["DB_PATH"])
init_products_table(app.config["DB_PATH"])
init_inventory_table(app.config["DB_PATH"])


def compute_sha256(file_path: str) -> str:
    h = hashlib.sha256()
    with open(file_path, "rb") as f:
        for chunk in iter(lambda: f.read(8192), b""):
            h.update(chunk)
    return h.hexdigest()


def get_file_headers(file_path: str, extension: str) -> list[str]:
    """
    Read ONLY the header row (column names) from CSV/XLSX/XLS.
    Returns a list of column names as strings.
    """
    ext = extension.lower()

    if ext == "csv":
        df = pd.read_csv(file_path, nrows=0)
        return [str(c).strip() for c in df.columns]

    if ext in {"xlsx", "xls"}:
        try:
            df = pd.read_excel(file_path, nrows=0)
        except ImportError:
            raise ImportError(
                "Excel .xls reading requires an additional library. "
                "Please upload .xlsx or .csv, or install the required Excel reader."
            )
        return [str(c).strip() for c in df.columns]

    return []


def read_sales_file_to_df(file_path: str, extension: str):
    """
    Reads the uploaded file (CSV/XLSX/XLS) into a pandas DataFrame.
    """
    ext = extension.lower()

    if ext == "csv":
        return pd.read_csv(file_path, dtype=str)

    if ext in {"xlsx", "xls"}:
        try:
            return pd.read_excel(file_path, dtype=str)
        except ImportError:
            raise ImportError(
                "Excel .xls reading may require extra library support. "
                "Please upload .xlsx or .csv, or install the required Excel reader."
            )

    raise ValueError("Unsupported file type.")


#--------------------
# Validation Helpers
#--------------------
def _row_nums_from_mask(df, mask):
    # +2 because row 1 is header; df index starts at 0 which is file line 2
    return (df.index[mask] + 2).tolist()


def _fail_upload(save_path, db_path, filename, now_str, message, flash_msg, batch_id=None):
    if os.path.exists(save_path):
        os.remove(save_path)
    if batch_id is not None:
        update_upload_batch(db_path, int(batch_id), "Failed", message, 0)
    else:
        insert_upload_history(db_path, filename, now_str, "Failed", message)
    flash(flash_msg, "danger")


def _is_valid_int_str(s: str) -> bool:
    # allows "0", "12" (no negatives, no decimals)
    return bool(re.fullmatch(r"\d+", str(s).strip()))


def _is_valid_money_2dp_str(s: str) -> bool:
    # allows "0", "0.5", "12.34" (no negatives, max 2 decimals)
    return bool(re.fullmatch(r"\d+(\.\d{1,2})?", str(s).strip()))


def _parse_date_series(series: pd.Series) -> pd.Series:
    # returns datetime series (NaT if invalid)
    return pd.to_datetime(series, errors="coerce", dayfirst=False)


def _to_yyyy_mm_dd(dt_series: pd.Series) -> pd.Series:
    return dt_series.dt.strftime("%Y-%m-%d")


@app.errorhandler(RequestEntityTooLarge)
def handle_file_too_large(e):
    """
    Custom handler for 413 error (Request Entity Too Large).
    Flask raises this BEFORE entering your /upload POST code,
    so we must handle it here and redirect back to /upload.
    """
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    insert_upload_history(
        app.config["DB_PATH"],
        "(too large)",
        now_str,
        "Failed",
        "File exceeded 10MB limit"
    )

    flash("File too large! Maximum allowed size is 10MB. Please upload a smaller file.", "danger")
    return redirect(url_for("upload"))


@app.route("/")
def root():
    return redirect(url_for("dashboard"))


@app.route("/dashboard")
def dashboard():
    db_path = app.config["DB_PATH"]

    # KPIs
    kpis = {
        "total_products": get_total_products(db_path),
        "slow_moving_parts": get_slow_moving_parts(db_path, threshold_days=90),
        "obsolete_parts": get_obsolete_parts(db_path, threshold_days=180),
        "total_sales_current_month": get_total_sales_current_month(db_path),
    }

    # Charts
    sales_trend = get_sales_trend_last_6_months(db_path)
    top_products = get_top_5_products_current_month(db_path)

    return render_template(
        "dashboard.html",
        active_page="dashboard",
        kpis=kpis,
        sales_trend=sales_trend,
        top_products=top_products,
    )


@app.route("/inventory")
def inventory():
    items = get_inventory_items(app.config["DB_PATH"])
    return render_template("inventory.html", items=items, active_page="inventory")


@app.route("/inventory/add", methods=["POST"])
def inventory_add():
    # Basic fields
    part_number = (request.form.get("part_number") or "").strip()
    part_name = (request.form.get("part_name") or "").strip()
    category = (request.form.get("category") or "").strip()
    unit_cost_raw = (request.form.get("unit_cost") or "").strip()
    stock_raw = (request.form.get("current_stock_qty") or "0").strip()
    reorder_raw = (request.form.get("reorder_level") or "0").strip()
    stock_start_date = (request.form.get("stock_start_date") or "").strip()

    if not part_number:
        flash("Part Number is required.", "danger")
        return redirect(url_for("inventory"))

    try:
        current_stock_qty = int(stock_raw)
        reorder_level = int(reorder_raw)
        unit_cost = float(unit_cost_raw) if unit_cost_raw else None
    except ValueError:
        flash("Stock / Reorder Level must be integers; Unit Cost must be a number.", "danger")
        return redirect(url_for("inventory"))

    if not stock_start_date:
        stock_start_date = datetime.now().strftime("%Y-%m-%d")

    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    add_or_update_sku(
        app.config["DB_PATH"],
        part_number=part_number,
        part_name=part_name,
        category=category,
        unit_cost=unit_cost,
        current_stock_qty=current_stock_qty,
        stock_start_date=stock_start_date,
        reorder_level=reorder_level,
        source_filename="manual_entry",
        inserted_datetime=now_str
    )
    flash(f"SKU {part_number} added/updated.", "success")
    return redirect(url_for("inventory"))


@app.route("/inventory/update/<part_number>", methods=["POST"])
def inventory_update(part_number):
    stock_raw = (request.form.get("current_stock_qty") or "0").strip()
    reorder_raw = (request.form.get("reorder_level") or "0").strip()

    try:
        current_stock_qty = int(stock_raw)
        reorder_level = int(reorder_raw)
    except ValueError:
        flash("Stock / Reorder Level must be integers.", "danger")
        return redirect(url_for("inventory"))

    update_inventory_fields(
        app.config["DB_PATH"],
        part_number=part_number,
        current_stock_qty=current_stock_qty,
        reorder_level=reorder_level
    )
    flash(f"SKU {part_number} updated.", "success")
    return redirect(url_for("inventory"))


@app.route("/inventory/delete/<part_number>", methods=["POST"])
def inventory_delete(part_number):
    delete_inventory_sku(app.config["DB_PATH"], part_number)
    flash(f"SKU {part_number} deleted from inventory.", "success")
    return redirect(url_for("inventory"))


@app.route("/forecasting")
def forecasting():
    forecast_data = get_forecast_data(app.config["DB_PATH"], horizon_days=7, lookback_days=30)
    return render_template("forecasting.html", forecast_data=forecast_data, active_page="forecasting")


@app.route("/upload", methods=["GET", "POST"])
def upload():
    """
    Data Upload Page

    GET:
    - Shows the upload page UI (WITH upload_history).

    POST:
    - Receives uploaded file
    - Validates headers + empty values
    - Validates business rules (no negative qty/cost/price, money precision, date parse)
    - Inserts/Upserts into correct table
    - Logs upload_history (success/fail)
    """

    allowed_extensions = {"csv", "xlsx", "xls"}

    upload_type = request.form.get("upload_type", "sales").strip().lower()

    REQUIRED_COLUMNS_MAP = {
        "sales": [
            "Part Number", "Part Description",
            "Quantity Sold", "Sale Date", "Unit Price", "Customer ID", "Location"
        ],
        "products": [
            "Part Number", "Part Name", "Category", "Unit Cost"
        ],
        "inventory": [
            "Part Number", "Current Stock Qty", "Stock Start Date"
        ]
    }

    if upload_type not in REQUIRED_COLUMNS_MAP:
        upload_type = "sales"

    required_columns = REQUIRED_COLUMNS_MAP[upload_type]

    upload_history = fetch_upload_history(app.config["DB_PATH"], limit=50)

    if request.method == "POST":
        now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

        # Duplicate-control flow can be a 2-step POST:
        # 1) user uploads file -> we detect duplicate -> we render duplicate prompt
        # 2) user clicks Cancel/Re-upload/Overwrite -> we reuse the already-saved file
        duplicate_action = (request.form.get("duplicate_action") or "").strip().lower()
        pending_filename = (request.form.get("pending_filename") or "").strip()

        # Step 4: Determine whether we're processing an already-saved pending file
        os.makedirs(app.config["UPLOAD_FOLDER"], exist_ok=True)

        if pending_filename and duplicate_action:
            # Second step: reuse the saved file
            saved_filename = pending_filename
            save_path = os.path.join(app.config["UPLOAD_FOLDER"], saved_filename)
            if not os.path.exists(save_path):
                insert_upload_history(app.config["DB_PATH"], saved_filename, now_str, "Failed", "Pending upload file not found")
                flash("Upload failed. Pending file not found. Please upload again.", "danger")
                upload_history = fetch_upload_history(app.config["DB_PATH"], limit=50)
                return render_template("upload.html", active_page="upload", upload_history=upload_history)

            original_filename = saved_filename
        else:
            # First step: actual file upload
            if "sales_file" not in request.files:
                insert_upload_history(app.config["DB_PATH"], "(no file)", now_str, "Failed", "No file part in form")
                flash("No file part found in the form. Please choose a file to upload.", "danger")
                upload_history = fetch_upload_history(app.config["DB_PATH"], limit=50)
                return render_template("upload.html", active_page="upload", upload_history=upload_history)

            uploaded_file = request.files["sales_file"]

            if uploaded_file.filename is None or uploaded_file.filename.strip() == "":
                insert_upload_history(app.config["DB_PATH"], "(no file)", now_str, "Failed", "No file selected")
                flash("No file selected. Please choose a CSV or Excel file to upload.", "danger")
                upload_history = fetch_upload_history(app.config["DB_PATH"], limit=50)
                return render_template("upload.html", active_page="upload", upload_history=upload_history)

            original_filename = uploaded_file.filename.strip()

        if "." not in original_filename:
            insert_upload_history(app.config["DB_PATH"], original_filename, now_str, "Failed", "Invalid filename (no extension)")
            flash("Invalid file name. Please upload a valid CSV or Excel file.", "danger")
            upload_history = fetch_upload_history(app.config["DB_PATH"], limit=50)
            return render_template("upload.html", active_page="upload", upload_history=upload_history)

        extension = original_filename.rsplit(".", 1)[1].lower()

        if extension not in allowed_extensions:
            insert_upload_history(app.config["DB_PATH"], original_filename, now_str, "Failed", "Invalid file type")
            flash("Invalid file type. Please upload CSV (.csv) or Excel (.xlsx/.xls) only.", "danger")
            upload_history = fetch_upload_history(app.config["DB_PATH"], limit=50)
            return render_template("upload.html", active_page="upload", upload_history=upload_history)

        # Step 5: Save file (only on first step)
        if not (pending_filename and duplicate_action):
            safe_name = secure_filename(original_filename)
            timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
            saved_filename = f"{timestamp}_{safe_name}"
            save_path = os.path.join(app.config["UPLOAD_FOLDER"], saved_filename)
            uploaded_file.save(save_path)

        # Step 5B: Duplicate control via SHA-256 file hash
        try:
            file_hash = compute_sha256(save_path)
        except Exception as e:
            _fail_upload(save_path, app.config["DB_PATH"], saved_filename, now_str, f"Hash compute failed: {str(e)}",
                        "Upload failed. Unable to process file.")
            upload_history = fetch_upload_history(app.config["DB_PATH"], limit=50)
            return render_template("upload.html", active_page="upload", upload_history=upload_history)

        latest_same = find_latest_success_batch_by_hash(app.config["DB_PATH"], file_hash, upload_type)

        # If duplicate found and user hasn't chosen an action yet -> show prompt
        if latest_same and not duplicate_action:
            upload_history = fetch_upload_history(app.config["DB_PATH"], limit=50)
            return render_template(
                "upload.html",
                active_page="upload",
                upload_history=upload_history,
                duplicate_detected=True,
                duplicate_filename=latest_same["filename"],
                duplicate_datetime=latest_same["upload_datetime"],
                pending_filename=saved_filename,
                upload_type=upload_type,
            )

        # User selected Cancel
        if duplicate_action == "cancel":
            if os.path.exists(save_path):
                os.remove(save_path)
            insert_upload_history(
                app.config["DB_PATH"],
                saved_filename,
                now_str,
                "Cancelled",
                "User cancelled duplicate upload",
                file_hash=file_hash,
                upload_type=upload_type,
                records_inserted=0,
            )
            flash("Upload cancelled (duplicate file detected).", "notice")
            upload_history = fetch_upload_history(app.config["DB_PATH"], limit=50)
            return render_template("upload.html", active_page="upload", upload_history=upload_history)

        # User selected Overwrite previous batch (Overwrite = Replace)
        if duplicate_action == "overwrite" and latest_same:
            delete_batch_data(app.config["DB_PATH"], int(latest_same["id"]))

        # Create a new batch id for this upload (used as batch_id in tables)
        batch_id = create_upload_batch(
            app.config["DB_PATH"],
            saved_filename,
            now_str,
            upload_type,
            file_hash,
        )

        # Step 6A: Header validation
        try:
            headers = get_file_headers(save_path, extension)
        except Exception as e:
            _fail_upload(
                save_path, app.config["DB_PATH"], saved_filename, now_str,
                f"Unable to read headers: {str(e)}",
                f"Upload failed. Unable to read file headers: {str(e)}",
                batch_id=batch_id,
            )
            upload_history = fetch_upload_history(app.config["DB_PATH"], limit=50)
            return render_template("upload.html", active_page="upload", upload_history=upload_history)

        normalized_headers = [str(h).strip() for h in headers]
        missing_headers = [col for col in required_columns if col not in normalized_headers]

        if missing_headers:
            _fail_upload(
                save_path, app.config["DB_PATH"], saved_filename, now_str,
                "Missing columns: " + ", ".join(missing_headers),
                "Upload failed. Missing required columns: " + ", ".join(missing_headers),
                batch_id=batch_id,
            )
            upload_history = fetch_upload_history(app.config["DB_PATH"], limit=50)
            return render_template("upload.html", active_page="upload", upload_history=upload_history)

        
        # Step 6B: Row-level validation + partial success (Business-grade upload)
        # - Save valid rows
        # - Reject invalid rows
        # - Generate error file for failed rows (downloadable)

        NON_EMPTY_COLS_MAP = {
            "sales": ["Part Number", "Quantity Sold", "Unit Price", "Sale Date"],
            "products": ["Part Number", "Part Name", "Category", "Unit Cost"],
            "inventory": ["Part Number", "Current Stock Qty", "Stock Start Date"],
        }
        required_non_empty_cols = NON_EMPTY_COLS_MAP.get(upload_type, ["Part Number"])

        try:
            df = read_sales_file_to_df(save_path, extension)
        except Exception as e:
            _fail_upload(
                save_path, app.config["DB_PATH"], saved_filename, now_str,
                f"Unable to read file data: {str(e)}",
                f"Upload failed. Unable to read file data: {str(e)}",
                batch_id=batch_id,
            )
            upload_history = fetch_upload_history(app.config["DB_PATH"], limit=50)
            return render_template("upload.html", active_page="upload", upload_history=upload_history)

        # Normalize columns
        df.columns = [str(c).strip() for c in df.columns]
        for col in df.columns:
            df[col] = df[col].astype(str).str.strip()

        total_rows = int(len(df.index))
        inserted_time = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        today = pd.Timestamp.now().normalize()

        def _is_blank(v: str) -> bool:
            s = str(v).strip()
            return s == "" or s.lower() in ("nan", "none", "null")

        # Pull known SKUs for "invalid SKU" rule (only if products table has data)
        existing_skus = set()
        try:
            from database import get_all_product_part_numbers
            existing_skus = get_all_product_part_numbers(app.config["DB_PATH"])
        except Exception:
            existing_skus = set()

        enforce_sku_exists = len(existing_skus) > 0

        valid_rows = []
        error_rows = []
        reason_counts = {}

        def _add_error(row_dict, row_number: int, reasons: list[str], fields: list[str]):
            reason = " | ".join(reasons)
            field_str = ", ".join(sorted(set(fields))) if fields else ""
            out = dict(row_dict)
            out["row_number"] = row_number
            out["error_reason"] = reason
            out["error_fields"] = field_str
            error_rows.append(out)
            for r in reasons:
                reason_counts[r] = reason_counts.get(r, 0) + 1

        for idx, row in df.iterrows():
            row_number = int(idx) + 2
            row_dict = row.to_dict()

            reasons = []
            fields = []

            # Required fields
            for c in required_non_empty_cols:
                if c not in row_dict or _is_blank(row_dict.get(c, "")):
                    reasons.append(f"Missing required field: {c}")
                    fields.append(c)

            if upload_type == "sales":
                sku = str(row_dict.get("Part Number", "")).strip()
                if enforce_sku_exists and sku and sku not in existing_skus:
                    reasons.append("Invalid SKU (Part Number not found in Product Master)")
                    fields.append("Part Number")

                qty_raw = str(row_dict.get("Quantity Sold", "")).strip()
                if not _is_blank(qty_raw) and not _is_valid_int_str(qty_raw):
                    reasons.append("Quantity Sold must be a whole number ≥ 0")
                    fields.append("Quantity Sold")

                price_raw = str(row_dict.get("Unit Price", "")).strip()
                if not _is_blank(price_raw) and not _is_valid_money_2dp_str(price_raw):
                    reasons.append("Unit Price must be a non-negative number with up to 2 decimal places")
                    fields.append("Unit Price")
                elif not _is_blank(price_raw):
                    try:
                        price_val = float(price_raw)
                        if price_val < 0.01 or price_val > 100000.0:
                            reasons.append("Unit Price must be between 0.01 and 100000.00")
                            fields.append("Unit Price")
                    except Exception:
                        reasons.append("Unit Price is not a valid number")
                        fields.append("Unit Price")

                sale_raw = str(row_dict.get("Sale Date", "")).strip()
                if not _is_blank(sale_raw):
                    sale_dt = pd.to_datetime(sale_raw, errors="coerce", dayfirst=False)
                    if pd.isna(sale_dt):
                        reasons.append("Sale Date is invalid")
                        fields.append("Sale Date")
                    elif sale_dt.normalize() > today:
                        reasons.append("Sale Date cannot be in the future")
                        fields.append("Sale Date")

                if reasons:
                    _add_error(row_dict, row_number, reasons, fields)
                    continue

                sale_dt = pd.to_datetime(row_dict["Sale Date"], errors="coerce", dayfirst=False)
                valid_rows.append({
                    "part_number": sku,
                    "part_description": str(row_dict.get("Part Description", "")).strip(),
                    "quantity_sold": int(str(row_dict.get("Quantity Sold", "0")).strip()),
                    "sale_date": sale_dt.strftime("%Y-%m-%d"),
                    "unit_price": float(str(row_dict.get("Unit Price", "0")).strip()),
                    "customer_id": str(row_dict.get("Customer ID", "")).strip(),
                    "location": str(row_dict.get("Location", "")).strip(),
                    "source_filename": saved_filename,
                    "inserted_datetime": inserted_time,
                    "batch_id": batch_id,
                })

            elif upload_type == "products":
                cost_raw = str(row_dict.get("Unit Cost", "")).strip()
                if not _is_blank(cost_raw) and not _is_valid_money_2dp_str(cost_raw):
                    reasons.append("Unit Cost must be a non-negative number with up to 2 decimal places")
                    fields.append("Unit Cost")
                elif not _is_blank(cost_raw):
                    try:
                        cost_val = float(cost_raw)
                        if cost_val < 0.0 or cost_val > 1000000.0:
                            reasons.append("Unit Cost must be between 0.00 and 1000000.00")
                            fields.append("Unit Cost")
                    except Exception:
                        reasons.append("Unit Cost is not a valid number")
                        fields.append("Unit Cost")

                if reasons:
                    _add_error(row_dict, row_number, reasons, fields)
                    continue

                valid_rows.append({
                    "part_number": str(row_dict.get("Part Number", "")).strip(),
                    "part_name": str(row_dict.get("Part Name", "")).strip(),
                    "category": str(row_dict.get("Category", "")).strip(),
                    "unit_cost": float(str(row_dict.get("Unit Cost", "0")).strip()),
                    "source_filename": saved_filename,
                    "inserted_datetime": inserted_time,
                    "batch_id": batch_id,
                })

            elif upload_type == "inventory":
                sku = str(row_dict.get("Part Number", "")).strip()
                if enforce_sku_exists and sku and sku not in existing_skus:
                    reasons.append("Invalid SKU (Part Number not found in Product Master)")
                    fields.append("Part Number")

                stock_raw = str(row_dict.get("Current Stock Qty", "")).strip()
                if not _is_blank(stock_raw) and not _is_valid_int_str(stock_raw):
                    reasons.append("Current Stock Qty must be a whole number ≥ 0")
                    fields.append("Current Stock Qty")

                start_raw = str(row_dict.get("Stock Start Date", "")).strip()
                if not _is_blank(start_raw):
                    start_dt = pd.to_datetime(start_raw, errors="coerce", dayfirst=False)
                    if pd.isna(start_dt):
                        reasons.append("Stock Start Date is invalid")
                        fields.append("Stock Start Date")
                    elif start_dt.normalize() > today:
                        reasons.append("Stock Start Date cannot be in the future")
                        fields.append("Stock Start Date")

                if reasons:
                    _add_error(row_dict, row_number, reasons, fields)
                    continue

                start_dt = pd.to_datetime(row_dict["Stock Start Date"], errors="coerce", dayfirst=False)
                valid_rows.append({
                    "part_number": sku,
                    "current_stock_qty": int(str(row_dict.get("Current Stock Qty", "0")).strip()),
                    "stock_start_date": start_dt.strftime("%Y-%m-%d"),
                    "source_filename": saved_filename,
                    "inserted_datetime": inserted_time,
                    "batch_id": batch_id,
                })
            else:
                _add_error(row_dict, row_number, [f"Unknown upload_type: {upload_type}"], ["upload_type"])

        # Insert valid rows into DB
        inserted_count = 0
        processed_count = 0

        if upload_type == "sales":
            inserted_count = insert_sales_records(app.config["DB_PATH"], valid_rows)
            processed_count = inserted_count
        elif upload_type == "products":
            processed_count = upsert_products(app.config["DB_PATH"], valid_rows)
            inserted_count = processed_count
        elif upload_type == "inventory":
            processed_count = upsert_inventory(app.config["DB_PATH"], valid_rows)
            inserted_count = processed_count

        failed_count = int(len(error_rows))

        # Create error file if needed
        error_file_path = None
        if failed_count > 0:
            errors_dir = os.path.join(app.config["UPLOAD_FOLDER"], "errors")
            os.makedirs(errors_dir, exist_ok=True)
            error_filename = f"batch_{batch_id}_errors.xlsx"
            error_file_path = os.path.join(errors_dir, error_filename)

            err_df = pd.DataFrame(error_rows)
            original_cols = [c for c in df.columns if c in err_df.columns]
            extra_cols = [c for c in ["row_number", "error_reason", "error_fields"] if c in err_df.columns]
            err_df = err_df[original_cols + extra_cols]

            with pd.ExcelWriter(error_file_path, engine="openpyxl") as writer:
                err_df.to_excel(writer, index=False, sheet_name="Upload Errors")

        # Status + remarks
        if inserted_count == 0 and failed_count > 0:
            status = "Failed"
        elif inserted_count > 0 and failed_count > 0:
            status = "Partial Success"
        else:
            status = "Success"

        remarks = f"Processed {total_rows} rows: {inserted_count} inserted, {failed_count} failed."
        if failed_count > 0:
            remarks += " Download error file to fix rejected rows."

        error_summary_json = json.dumps(reason_counts, ensure_ascii=False)

        update_upload_batch(
            app.config["DB_PATH"],
            batch_id,
            status,
            remarks,
            inserted_count,
            total_rows=total_rows,
            failed_rows=failed_count,
            error_summary_json=error_summary_json,
            error_file_path=error_file_path,
        )

        upload_summary = {
            "batch_id": batch_id,
            "upload_type": upload_type,
            "total_rows": total_rows,
            "success_rows": inserted_count,
            "failed_rows": failed_count,
            "reason_counts": reason_counts,
            "has_error_file": bool(error_file_path),
        }

        if status == "Success":
            flash(f"Upload successful! Inserted {inserted_count} records.", "success")
        elif status == "Partial Success":
            flash(f"Upload completed with issues. Inserted {inserted_count} records, rejected {failed_count} rows.", "notice")
        else:
            flash(f"Upload failed. All {failed_count} rows were rejected. Please download the error file and re-upload.", "danger")

        upload_history = fetch_upload_history(app.config["DB_PATH"], limit=50)
        return render_template(
            "upload.html",
            active_page="upload",
            upload_history=upload_history,
            upload_summary=upload_summary
        )
    # GET request
    return render_template("upload.html", active_page="upload", upload_history=upload_history)


@app.route("/upload/history/delete/<int:record_id>", methods=["POST"])
def delete_upload_history_record(record_id: int):
    # Delete-by-batch: remove batch rows from the relevant table, then remove the history row
    delete_batch_data(app.config["DB_PATH"], record_id)
    flash("Upload batch deleted. Related data removed from the system.", "success")
    return redirect(url_for("upload"))

@app.route("/upload/history/errors/<int:record_id>", methods=["GET"])
def download_upload_error_file(record_id: int):
    row = get_upload_history_by_id(app.config["DB_PATH"], record_id)
    if not row:
        abort(404)

    path = row.get("error_file_path")
    if not path or not os.path.exists(path):
        abort(404)

    upload_type = (row.get("upload_type") or "upload").strip()
    safe_name = f"{upload_type}_upload_errors_batch_{record_id}.xlsx"
    return send_file(path, as_attachment=True, download_name=safe_name)



@app.route("/download/sales-template")
def download_sales_template():
    template_path = os.path.join(app.root_path, "template_files", "sales_data_template.csv")

    if not os.path.exists(template_path):
        abort(404)

    return send_file(
        template_path,
        as_attachment=True,
        download_name="sales_data_template.csv",
        mimetype="text/csv"
    )


@app.route("/reports", methods=["GET", "POST"])
def reports():
    active_tab = request.args.get("tab", "monthly")  # monthly | aging

    # Monthly defaults
    month = 1
    year = 2024
    monthly_rows = []
    monthly_generated = False

    # Aging defaults
    aging_year = 2024
    status_filter = "show_all"
    aging_rows = []
    aging_generated = False

    if request.method == "POST":
        form_type = request.form.get("form_type", "monthly").strip().lower()

        if form_type == "monthly":
            active_tab = "monthly"
            monthly_generated = True

            month = int(request.form.get("month", month))
            year = int(request.form.get("year", year))

            monthly_rows = get_monthly_sales_report(app.config["DB_PATH"], month, year)

        elif form_type == "aging":
            active_tab = "aging"
            aging_generated = True

            status_filter = request.form.get("status_filter", status_filter)
            aging_year = int(request.form.get("aging_year", aging_year))

            aging_rows = get_stock_aging_report(app.config["DB_PATH"], status_filter, aging_year)

    return render_template(
        "reports.html",
        active_page="reports",
        active_tab=active_tab,

        # Monthly
        month=month,
        year=year,
        monthly_generated=monthly_generated,
        monthly_rows=monthly_rows,

        # Aging
        status_filter=status_filter,
        aging_year=aging_year,
        aging_generated=aging_generated,
        aging_rows=aging_rows,
    )


@app.route("/reports/monthly-sales/export", methods=["GET"])
def export_monthly_sales_csv():
    """
    Downloads Monthly Sales Report as CSV
    URL: /reports/monthly-sales/export?month=1&year=2024
    """
    try:
        month = int(request.args.get("month", 1))
        year = int(request.args.get("year", 2024))
    except ValueError:
        month, year = 1, 2024

    rows = get_monthly_sales_report(app.config["DB_PATH"], month, year)

    fieldnames = ["part_number", "part_name", "category", "total_qty", "unit_cost", "total_value"]

    output = io.StringIO()
    writer = csv.DictWriter(output, fieldnames=fieldnames)
    writer.writeheader()

    for r in rows:
        writer.writerow({
            "part_number": r.get("part_number", ""),
            "part_name": r.get("part_name", ""),
            "category": r.get("category", ""),
            "total_qty": r.get("total_qty", 0),
            "unit_cost": r.get("unit_cost", 0),
            "total_value": r.get("total_value", 0),
        })

    csv_data = output.getvalue()
    output.close()

    filename = f"monthly_sales_report_{year}_{str(month).zfill(2)}.csv"
    return Response(
        csv_data,
        mimetype="text/csv",
        headers={"Content-Disposition": f"attachment; filename={filename}"}
    )


@app.route("/reports/stock-aging/export", methods=["GET"])
def export_stock_aging_csv():
    """
    Downloads Stock Aging Report as CSV
    URL: /reports/stock-aging/export?year=2024&status=show_all
    """
    status = (request.args.get("status", "show_all") or "show_all").strip().lower()

    try:
        year = int(request.args.get("year", 2024))
    except ValueError:
        year = 2024

    rows = get_stock_aging_report(app.config["DB_PATH"], status, year)

    fieldnames = [
        "part_number", "part_name", "category",
        "current_stock_qty", "unit_cost", "stock_value",
        "stock_start_date", "days_in_stock",
        "last_sale_date", "days_since_last_sale",
        "status"
    ]

    output = io.StringIO()
    writer = csv.DictWriter(output, fieldnames=fieldnames)
    writer.writeheader()

    for r in rows:
        writer.writerow({
            "part_number": r.get("part_number", ""),
            "part_name": r.get("part_name", ""),
            "category": r.get("category", ""),
            "current_stock_qty": r.get("current_stock_qty", 0),
            "unit_cost": r.get("unit_cost", 0),
            "stock_value": r.get("stock_value", 0),
            "stock_start_date": r.get("stock_start_date", ""),
            "days_in_stock": r.get("days_in_stock", ""),
            "last_sale_date": r.get("last_sale_date", ""),
            "days_since_last_sale": r.get("days_since_last_sale", ""),
            "status": r.get("status", ""),
        })

    csv_data = output.getvalue()
    output.close()

    filename = f"stock_aging_report_{year}_{status}.csv"
    return Response(
        csv_data,
        mimetype="text/csv",
        headers={"Content-Disposition": f"attachment; filename={filename}"}
    )


@app.route("/alerts")
def alerts():
    alert_data = get_alerts(app.config["DB_PATH"], slow_days=90)
    return render_template(
        "alerts.html",
        low_stock=alert_data["low_stock"],
        out_of_stock=alert_data["out_of_stock"],
        slow_moving=alert_data["slow_moving"],
        active_page="alerts"
    )


if __name__ == "__main__":
    app.run(debug=True)
