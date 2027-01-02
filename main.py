import csv
import hashlib
import base64
from collections import OrderedDict
import io
import json
import hmac
import logging
import math
import os
import re
import secrets
import smtplib
import sys
import string
import tempfile
import time
import urllib.parse
import urllib.request
import ssl
import posixpath
import zipfile
from decimal import Decimal
from xml.etree import ElementTree
from threading import Lock
import bcrypt
from datetime import date, datetime, timezone, timedelta
from email.utils import formataddr
from typing import Literal
from zoneinfo import ZoneInfo

from fastapi import Depends, FastAPI, File, Form, HTTPException, Request, Response, UploadFile
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from openpyxl import Workbook, load_workbook
from openpyxl.utils import get_column_letter
from email.message import EmailMessage
from pydantic import BaseModel, Field, ValidationError
from sqlalchemy import String, case, event, func, or_, text
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.orm import Session, joinedload, selectinload, undefer

from database import (
    Base,
    SessionLocal,
    all_engines,
    all_sessionmakers,
    engine,
    get_odn_rollout_readonly_sessionmaker,
    get_sessionmaker,
    sr_engine,
)
from models import (
    AuditLog,
    AppSession,
    AppUser,
    FiberMapArea,
    FiberMapSchematic,
    InstalledPoleOverride,
    IssueOrder,
    IssueOrderItem,
    MaterialRequisition,
    MaterialRequisitionItem,
    MaterialReturn,
    MaterialReturnItem,
    MaterialScanLog,
    MaterialTransfer,
    MaterialTransferItem,
    Product,
    ProductSerial,
    ReceiveOrder,
    ReceiveOrderItem,
    RolloutEntryCounter,
    RolloutRecord,
    Site,
    SiteAlias,
    SiteBalance,
    SiteMaterialMovement,
    SrMaterialRequisitionSignedCopy,
    SrMaterialReturnStatus,
    StockBalance,
    StockMovement,
    SITE_INVENTORY_FOUNDATION_TABLES,
    Technician,
    TechnicianBalance,
    Warehouse,
)
from site_survey_readonly import apply_tripoli_installed_override, installed_pole_counts
from site_inventory_api import build_site_inventory_router
from site_transfer_api import build_site_transfer_router
from site_inventory_config import (
    integration_enabled as site_inventory_integration_enabled,
    parse_cutover_timestamp,
    site_inventory_admin_write_enabled,
    validate_rollout_cutover_eligibility,
)
from site_inventory_service import (
    post_site_movement,
    post_material_requisition_site_movement,
    post_material_return_site_movement,
    post_rollout_consumption_site_movement,
    prepare_rollout_consumption,
    prepare_material_return_receipt,
    prepare_material_requisition_issue,
)

WAREHOUSE_CACHE: OrderedDict[str, tuple[float, dict, int]] = OrderedDict()
WAREHOUSE_CACHE_TTL = 25
WAREHOUSE_CACHE_MAX_ENTRIES = 4
WAREHOUSE_CACHE_MAX_BYTES = 16 * 1024 * 1024
WAREHOUSE_CACHE_LOCK = Lock()
WAREHOUSE_CACHE_ESTIMATED_BYTES = 0
WAREHOUSE_CACHE_STATS = {"hits": 0, "misses": 0, "expired": 0, "evictions": 0, "skipped": 0}
VIRTUAL_DAMAGE_WAREHOUSE_STATUS = "virtual_damage"
ROLLOUT_CSV_CACHE: tuple[float, list[dict], str] | None = None
ROLLOUT_CSV_CACHE_TTL = 60
ROLLOUT_ENTRY_ID_CACHE: tuple[float, str] | None = None
ROLLOUT_ENTRY_ID_CACHE_TTL = 30
ROLLOUT_CODE_REFERENCE_CACHE: dict[str, tuple[float, list[dict], int]] = {}
ROLLOUT_CODE_REFERENCE_CACHE_TTL = 60
ROLLOUT_POLE_SUMMARY_CACHE: tuple[float, dict] | None = None
ROLLOUT_POLE_SUMMARY_CACHE_TTL = 60
DEFAULT_TRIPOLI_INSTALLED_POLES = 571

# Hay Demashq has no uploaded fiber map yet. These approved HUB codes keep
# Hub Accessories entry available while preserving Area/XBOX validation.
ROLLOUT_MANUAL_HUBS = {
    "haydemashq": {
        "X1": [f"H{number}" for number in range(1, 11)],
        "X2": [f"H{number}" for number in range(1, 6)],
    }
}
ROLLOUT_SYNC_TTL_SECONDS = int(os.getenv("ROLLOUT_SYNC_TTL_SECONDS", "900"))
ROLLOUT_LAST_SYNC_AT = 0.0
ROLLOUT_SYNC_LOCK = Lock()
ROLLOUT_DAILY_PROGRESS_SHEET_ID = "1ZT9e9acJ9Y60J4f_DIFZiYyHa8GvNZdlTvpucHju7Ec"
ROLLOUT_DAILY_PROGRESS_GID = "440090582"
DEFAULT_ROLLOUT_DAILY_PROGRESS_LIVE_CSV_URL = f"https://docs.google.com/spreadsheets/d/{ROLLOUT_DAILY_PROGRESS_SHEET_ID}/gviz/tq?tqx=out:csv&gid={ROLLOUT_DAILY_PROGRESS_GID}"
DEFAULT_ROLLOUT_DAILY_PROGRESS_CSV_URL = "https://docs.google.com/spreadsheets/d/e/2PACX-1vRI1yMD_QsfGAQY3IpwY9X9B3VBO59X_TEGKxUSMQ2S3ciCDbf3lPPGUyXuLrR5os9NI4SBwcyOTWt7/pub?gid=440090582&single=true&output=csv"
FIBER_MAP_REFERENCE_PATH = "static/assets/fiber-map-data.json"
INITIAL_STOCK_REFERENCE_PATH = "static/assets/initial-stock-reference.json"
INITIAL_STOCK_REFERENCE_CACHE: list[dict] | None = None
logger = logging.getLogger(__name__)
SESSION_COOKIE_NAME = "warehouse_session"
SESSION_TTL_HOURS = int(os.getenv("SESSION_TTL_HOURS", "8"))
SESSION_COOKIE_SECURE = os.getenv("SESSION_COOKIE_SECURE", "1").strip().lower() not in {"0", "false", "no", "off"}
SESSION_SECRET = os.getenv("SESSION_SECRET", "").strip()
ACTIVE_USER_WINDOW_SECONDS = 120
DEFAULT_PROGRAM = "FTTH"
SINGLE_RAN_PROGRAM = "SINGLE_RAN"
ROLLOUT_SQL_STRIP_CHARS = string.punctuation + " \t\r\n\u00a0\u2010\u2011\u2012\u2013\u2014\u2212"
ROLLOUT_SQL_STRIP_SET = frozenset(ROLLOUT_SQL_STRIP_CHARS)


def _sqlite_rollout_normalize(value):
    return "".join(char.lower() for char in str(value or "") if char not in ROLLOUT_SQL_STRIP_SET)


def _register_sqlite_rollout_normalizer(connection, _record):
    connection.create_function("rollout_normalize", 1, _sqlite_rollout_normalize, deterministic=True)

if len(SESSION_SECRET) < 32:
    raise RuntimeError("SESSION_SECRET must be set to a value of at least 32 characters")

for program_key, db_engine in all_engines():
    try:
        if db_engine.dialect.name == "sqlite":
            event.listen(db_engine, "connect", _register_sqlite_rollout_normalizer)
        sr_only_tables = {SrMaterialRequisitionSignedCopy.__tablename__, SrMaterialReturnStatus.__tablename__}
        use_shared_database = sr_engine is None or sr_engine.url == db_engine.url
        tables = [
            table for table in Base.metadata.sorted_tables
            if table.name not in SITE_INVENTORY_FOUNDATION_TABLES
            and (program_key == SINGLE_RAN_PROGRAM or use_shared_database or table.name not in sr_only_tables)
        ]
        Base.metadata.create_all(bind=db_engine, tables=tables)
        if program_key == SINGLE_RAN_PROGRAM and db_engine.dialect.name == "postgresql":
            with db_engine.begin() as conn:
                for table_name in sr_only_tables:
                    conn.execute(text(f"ALTER TABLE {table_name} ENABLE ROW LEVEL SECURITY"))
                    conn.execute(text(f"REVOKE ALL ON TABLE {table_name} FROM PUBLIC, anon, authenticated"))
    except Exception:
        logger.exception("%s database initialization failed", program_key)


def ensure_optional_columns(target_engine=engine):
    program_tables = [
        "warehouses",
        "technicians",
        "products",
        "product_serials",
        "stock_balances",
        "technician_balances",
        "stock_movements",
        "receive_orders",
        "issue_orders",
        "material_requisitions",
        "material_transfers",
        "material_returns",
        "material_scan_logs",
        "app_users",
    ]
    if target_engine.dialect.name == "postgresql":
        statements = [
            "ALTER TABLE sites ADD COLUMN IF NOT EXISTS site_inventory_enabled BOOLEAN NOT NULL DEFAULT FALSE",
            "ALTER TABLE products ADD COLUMN IF NOT EXISTS qr_code VARCHAR DEFAULT ''",
            "ALTER TABLE products ADD COLUMN IF NOT EXISTS part_number VARCHAR DEFAULT ''",
            "ALTER TABLE products ADD COLUMN IF NOT EXISTS vendor VARCHAR DEFAULT ''",
            "ALTER TABLE material_requisition_items ADD COLUMN IF NOT EXISTS vendor VARCHAR DEFAULT ''",
            "ALTER TABLE receive_orders ADD COLUMN IF NOT EXISTS receipt_date VARCHAR DEFAULT ''",
            "ALTER TABLE receive_orders ADD COLUMN IF NOT EXISTS invoice_number VARCHAR DEFAULT ''",
            "ALTER TABLE receive_orders ADD COLUMN IF NOT EXISTS invoice_file_name VARCHAR DEFAULT ''",
            "ALTER TABLE receive_orders ADD COLUMN IF NOT EXISTS invoice_file_content_type VARCHAR DEFAULT ''",
            "ALTER TABLE receive_orders ADD COLUMN IF NOT EXISTS invoice_file_data BYTEA",
            "ALTER TABLE app_users ADD COLUMN IF NOT EXISTS email VARCHAR DEFAULT ''",
            "ALTER TABLE app_users ADD COLUMN IF NOT EXISTS warehouse_name VARCHAR DEFAULT ''",
            "ALTER TABLE app_users ADD COLUMN IF NOT EXISTS area_builder_access BOOLEAN NOT NULL DEFAULT FALSE",
            "ALTER TABLE app_users ADD COLUMN IF NOT EXISTS can_request_materials BOOLEAN NOT NULL DEFAULT FALSE",
            "ALTER TABLE material_requisitions ADD COLUMN IF NOT EXISTS return_reason TEXT DEFAULT ''",
            "ALTER TABLE rollout_records ADD COLUMN IF NOT EXISTS related_to_xbox VARCHAR DEFAULT ''",
            "ALTER TABLE rollout_records ADD COLUMN IF NOT EXISTS entry_time VARCHAR DEFAULT ''",
            "ALTER TABLE rollout_records ADD COLUMN IF NOT EXISTS cable_code VARCHAR DEFAULT ''",
            "ALTER TABLE rollout_records ADD COLUMN IF NOT EXISTS box_code VARCHAR DEFAULT ''",
            "ALTER TABLE rollout_records ADD COLUMN IF NOT EXISTS olt VARCHAR DEFAULT ''",
            "ALTER TABLE rollout_records ADD COLUMN IF NOT EXISTS cable_route VARCHAR DEFAULT ''",
            "ALTER TABLE rollout_records ADD COLUMN IF NOT EXISTS notes VARCHAR DEFAULT ''",
            "ALTER TABLE rollout_records ADD COLUMN IF NOT EXISTS submission_key VARCHAR DEFAULT ''",
            "ALTER TABLE stock_movements ADD COLUMN IF NOT EXISTS source_item_id INTEGER",
        ]
        statements.extend([f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS program VARCHAR NOT NULL DEFAULT 'FTTH'" for table in program_tables])
        statements.extend(
            [
                "ALTER TABLE warehouses DROP CONSTRAINT IF EXISTS warehouses_name_key",
                "ALTER TABLE products DROP CONSTRAINT IF EXISTS products_sku_key",
                "ALTER TABLE product_serials DROP CONSTRAINT IF EXISTS product_serials_serial_number_key",
                "ALTER TABLE receive_orders DROP CONSTRAINT IF EXISTS receive_orders_order_number_key",
                "ALTER TABLE issue_orders DROP CONSTRAINT IF EXISTS issue_orders_order_number_key",
                "ALTER TABLE material_requisitions DROP CONSTRAINT IF EXISTS material_requisitions_order_number_key",
                "ALTER TABLE material_transfers DROP CONSTRAINT IF EXISTS material_transfers_transfer_number_key",
                "ALTER TABLE material_returns DROP CONSTRAINT IF EXISTS material_returns_return_number_key",
                "DROP INDEX IF EXISTS ix_warehouses_name",
                "DROP INDEX IF EXISTS ix_products_sku",
                "DROP INDEX IF EXISTS ix_product_serials_serial_number",
                "DROP INDEX IF EXISTS ix_receive_orders_order_number",
                "DROP INDEX IF EXISTS ix_issue_orders_order_number",
                "DROP INDEX IF EXISTS ix_material_requisitions_order_number",
                "DROP INDEX IF EXISTS ix_material_transfers_transfer_number",
                "DROP INDEX IF EXISTS ix_material_returns_return_number",
                "CREATE UNIQUE INDEX IF NOT EXISTS uq_warehouse_program_name ON warehouses (program, name)",
                "CREATE UNIQUE INDEX IF NOT EXISTS uq_product_program_sku ON products (program, sku)",
                "CREATE UNIQUE INDEX IF NOT EXISTS uq_product_serial_program_serial ON product_serials (program, serial_number)",
                "CREATE UNIQUE INDEX IF NOT EXISTS uq_receive_order_program_number ON receive_orders (program, order_number)",
                "CREATE UNIQUE INDEX IF NOT EXISTS uq_issue_order_program_number ON issue_orders (program, order_number)",
                "CREATE UNIQUE INDEX IF NOT EXISTS uq_material_requisition_program_number ON material_requisitions (program, order_number)",
                "CREATE UNIQUE INDEX IF NOT EXISTS uq_material_transfer_program_number ON material_transfers (program, transfer_number)",
                "CREATE UNIQUE INDEX IF NOT EXISTS uq_material_return_program_number ON material_returns (program, return_number)",
                "CREATE UNIQUE INDEX IF NOT EXISTS uq_rollout_records_submission_key ON rollout_records (submission_key) WHERE submission_key <> ''",
                "CREATE UNIQUE INDEX IF NOT EXISTS uq_stock_return_movement_source ON stock_movements (program, movement_type, source_item_id) WHERE movement_type = 'return_in' AND source_item_id IS NOT NULL",
            ]
        )
    else:
        statements = [
            "ALTER TABLE sites ADD COLUMN site_inventory_enabled BOOLEAN NOT NULL DEFAULT 0",
            "ALTER TABLE products ADD COLUMN qr_code VARCHAR DEFAULT ''",
            "ALTER TABLE products ADD COLUMN part_number VARCHAR DEFAULT ''",
            "ALTER TABLE products ADD COLUMN vendor VARCHAR DEFAULT ''",
            "ALTER TABLE material_requisition_items ADD COLUMN vendor VARCHAR DEFAULT ''",
            "ALTER TABLE receive_orders ADD COLUMN receipt_date VARCHAR DEFAULT ''",
            "ALTER TABLE receive_orders ADD COLUMN invoice_number VARCHAR DEFAULT ''",
            "ALTER TABLE receive_orders ADD COLUMN invoice_file_name VARCHAR DEFAULT ''",
            "ALTER TABLE receive_orders ADD COLUMN invoice_file_content_type VARCHAR DEFAULT ''",
            "ALTER TABLE receive_orders ADD COLUMN invoice_file_data BLOB",
            "ALTER TABLE app_users ADD COLUMN email VARCHAR DEFAULT ''",
            "ALTER TABLE app_users ADD COLUMN warehouse_name VARCHAR DEFAULT ''",
            "ALTER TABLE app_users ADD COLUMN area_builder_access BOOLEAN NOT NULL DEFAULT 0",
            "ALTER TABLE app_users ADD COLUMN can_request_materials BOOLEAN NOT NULL DEFAULT 0",
            "ALTER TABLE material_requisitions ADD COLUMN return_reason TEXT DEFAULT ''",
            "ALTER TABLE rollout_records ADD COLUMN related_to_xbox VARCHAR DEFAULT ''",
            "ALTER TABLE rollout_records ADD COLUMN entry_time VARCHAR DEFAULT ''",
            "ALTER TABLE rollout_records ADD COLUMN cable_code VARCHAR DEFAULT ''",
            "ALTER TABLE rollout_records ADD COLUMN box_code VARCHAR DEFAULT ''",
            "ALTER TABLE rollout_records ADD COLUMN olt VARCHAR DEFAULT ''",
            "ALTER TABLE rollout_records ADD COLUMN cable_route VARCHAR DEFAULT ''",
            "ALTER TABLE rollout_records ADD COLUMN notes VARCHAR DEFAULT ''",
            "ALTER TABLE rollout_records ADD COLUMN submission_key VARCHAR DEFAULT ''",
            "ALTER TABLE stock_movements ADD COLUMN source_item_id INTEGER",
        ]
        statements.extend([f"ALTER TABLE {table} ADD COLUMN program VARCHAR NOT NULL DEFAULT 'FTTH'" for table in program_tables])
        statements.extend(
            [
                "DROP INDEX IF EXISTS ix_warehouses_name",
                "DROP INDEX IF EXISTS ix_products_sku",
                "DROP INDEX IF EXISTS ix_product_serials_serial_number",
                "DROP INDEX IF EXISTS ix_receive_orders_order_number",
                "DROP INDEX IF EXISTS ix_issue_orders_order_number",
                "DROP INDEX IF EXISTS ix_material_requisitions_order_number",
                "DROP INDEX IF EXISTS ix_material_transfers_transfer_number",
                "DROP INDEX IF EXISTS ix_material_returns_return_number",
                "CREATE UNIQUE INDEX IF NOT EXISTS uq_warehouse_program_name ON warehouses (program, name)",
                "CREATE UNIQUE INDEX IF NOT EXISTS uq_product_program_sku ON products (program, sku)",
                "CREATE UNIQUE INDEX IF NOT EXISTS uq_product_serial_program_serial ON product_serials (program, serial_number)",
                "CREATE UNIQUE INDEX IF NOT EXISTS uq_receive_order_program_number ON receive_orders (program, order_number)",
                "CREATE UNIQUE INDEX IF NOT EXISTS uq_issue_order_program_number ON issue_orders (program, order_number)",
                "CREATE UNIQUE INDEX IF NOT EXISTS uq_material_requisition_program_number ON material_requisitions (program, order_number)",
                "CREATE UNIQUE INDEX IF NOT EXISTS uq_material_transfer_program_number ON material_transfers (program, transfer_number)",
                "CREATE UNIQUE INDEX IF NOT EXISTS uq_material_return_program_number ON material_returns (program, return_number)",
                "CREATE UNIQUE INDEX IF NOT EXISTS uq_rollout_records_submission_key ON rollout_records (submission_key) WHERE submission_key <> ''",
                "CREATE UNIQUE INDEX IF NOT EXISTS uq_stock_return_movement_source ON stock_movements (program, movement_type, source_item_id) WHERE movement_type = 'return_in' AND source_item_id IS NOT NULL",
            ]
        )
    with target_engine.begin() as conn:
        for statement in statements:
            try:
                conn.execute(text(statement))
            except Exception:
                pass


for program_key, db_engine in all_engines():
    try:
        ensure_optional_columns(db_engine)
    except Exception:
        logger.exception("%s optional database migration failed", program_key)

def fastapi_docs_options(render_env: str | None = None) -> dict[str, str | None]:
    render_value = os.getenv("RENDER", "") if render_env is None else render_env
    if str(render_value).strip().lower() == "true":
        return {"docs_url": None, "redoc_url": None, "openapi_url": None}
    return {}


app = FastAPI(title="FTTH Rollout", **fastapi_docs_options())
app.mount("/static", StaticFiles(directory="static"), name="static")

PROGRAM_LABELS = {
    DEFAULT_PROGRAM: "FTTH",
    SINGLE_RAN_PROGRAM: "Single RAN",
}


def sync_single_ran_product_vendors():
    for program_key, session_factory in all_sessionmakers():
        if program_key != SINGLE_RAN_PROGRAM:
            continue
        db = session_factory()
        try:
            rows = (
                db.query(Product, ReceiveOrder.supplier)
                .join(ReceiveOrderItem, ReceiveOrderItem.product_id == Product.id)
                .join(ReceiveOrder, ReceiveOrder.id == ReceiveOrderItem.receive_order_id)
                .filter(Product.program == SINGLE_RAN_PROGRAM, ReceiveOrder.program == SINGLE_RAN_PROGRAM)
                .order_by(ReceiveOrder.id.asc())
                .all()
            )
            changed = 0
            for product, supplier in rows:
                vendor = str(supplier or "").strip()
                if vendor and not str(product.vendor or "").strip():
                    product.vendor = vendor
                    changed += 1
            requisition_items = (
                db.query(MaterialRequisitionItem)
                .join(MaterialRequisition, MaterialRequisition.id == MaterialRequisitionItem.requisition_id)
                .join(Product, Product.id == MaterialRequisitionItem.product_id)
                .filter(MaterialRequisition.program == SINGLE_RAN_PROGRAM)
                .all()
            )
            for item in requisition_items:
                vendor = str(item.product.vendor or "").strip() if item.product else ""
                if vendor and not str(item.vendor or "").strip():
                    item.vendor = vendor
                    changed += 1
            if changed:
                db.commit()
                logger.info("Single RAN product vendors populated for %s materials", changed)
        except Exception:
            db.rollback()
            logger.exception("Single RAN product vendor population failed")
        finally:
            db.close()


sync_single_ran_product_vendors()


def sync_ftth_product_vendors_from_receipts():
    db = SessionLocal()
    try:
        rows = (
            db.query(Product.id, Product.vendor, ReceiveOrder.supplier)
            .outerjoin(ReceiveOrderItem, ReceiveOrderItem.product_id == Product.id)
            .outerjoin(ReceiveOrder, ReceiveOrder.id == ReceiveOrderItem.receive_order_id)
            .filter(Product.program == DEFAULT_PROGRAM)
            .all()
        )
        vendors_by_product: dict[int, dict[str, str]] = {}
        existing_vendors: dict[int, str] = {}
        for product_id, current_vendor, supplier in rows:
            existing_vendors[product_id] = str(current_vendor or "").strip()
            vendor = str(supplier or "").strip()
            if vendor:
                vendors_by_product.setdefault(product_id, {}).setdefault(vendor.casefold(), vendor)
        changed = 0
        for product_id, vendors in vendors_by_product.items():
            if not existing_vendors.get(product_id) and len(vendors) == 1:
                db.query(Product).filter(Product.id == product_id, Product.program == DEFAULT_PROGRAM).update(
                    {Product.vendor: next(iter(vendors.values()))}, synchronize_session=False
                )
                changed += 1
        if changed:
            db.commit()
            logger.info("FTTH product vendors populated from unambiguous receipts for %s materials", changed)
    except Exception:
        db.rollback()
        logger.exception("FTTH product vendor backfill failed")
    finally:
        db.close()


sync_ftth_product_vendors_from_receipts()


VALID_PROGRAM_VALUES = {DEFAULT_PROGRAM, SINGLE_RAN_PROGRAM, "SR", "SINGLERAN"}
DEFAULT_SITE_IDS = ("Maqawba", "Hay Al Andalus Z2", "Ras A Tota")


def raw_program_value(value: str = "") -> str:
    return str(value or "").strip().upper().replace("-", "_").replace(" ", "_")


def normalize_program(value: str = "") -> str:
    text = raw_program_value(value)
    return SINGLE_RAN_PROGRAM if text in {"SINGLE_RAN", "SR", "SINGLERAN"} else DEFAULT_PROGRAM


def is_valid_program_value(value: str = "") -> bool:
    return raw_program_value(value) in VALID_PROGRAM_VALUES


def is_single_ran(program: str = "") -> bool:
    return normalize_program(program) == SINGLE_RAN_PROGRAM


def ensure_default_site_ids():
    db = get_sessionmaker(DEFAULT_PROGRAM)()
    try:
        existing = {
            row.name.strip().casefold()
            for row in db.query(Site).filter(Site.program == DEFAULT_PROGRAM).all()
        }
        for name in DEFAULT_SITE_IDS:
            if name.casefold() not in existing:
                db.add(Site(program=DEFAULT_PROGRAM, name=name, site_inventory_enabled=False))
        db.commit()
    except Exception:
        db.rollback()
        logger.exception("Default Site ID initialization failed")
    finally:
        db.close()


ensure_default_site_ids()


def program_filter(model, program: str = ""):
    return getattr(model, "program") == normalize_program(program)


def extract_program_from_body(body: bytes, content_type: str = "") -> str:
    if not body:
        return ""
    text_content_type = str(content_type or "").lower()
    if "application/json" in text_content_type:
        try:
            payload = json.loads(body.decode("utf-8"))
        except Exception:
            return ""
        if isinstance(payload, dict):
            return str(payload.get("program") or "")
        return ""
    text = body.decode("utf-8", errors="ignore")
    if "name=\"program\"" not in text:
        return ""
    match = re.search(r'name="program"[\s\S]*?\r?\n\r?\n([^\r\n-]+)', text)
    return match.group(1).strip() if match else ""


@app.middleware("http")
async def require_program_scope(request: Request, call_next):
    path = request.url.path
    if not path.startswith("/api/"):
        return await call_next(request)

    is_login = path == "/api/auth/login"
    is_service_integration = path == "/api/integrations/odn-rollout"
    token = request.cookies.get(SESSION_COOKIE_NAME, "")
    if not is_login and not is_service_integration:
        if not token:
            return JSONResponse({"detail": "Authentication required"}, status_code=401)
        session_data = None
        for _, sessionmaker in all_sessionmakers():
            with sessionmaker() as db:
                session = (
                    db.query(AppSession)
                    .options(joinedload(AppSession.user))
                    .filter(AppSession.token_hash == session_token_hash(token), AppSession.expires_at > datetime.now(timezone.utc))
                    .first()
                )
                if session is not None and session.user is not None and session.user.status == "active":
                    session_data = (session.user, normalize_program(session.program), session.csrf_token)
                    break
        if session_data is None:
            return JSONResponse({"detail": "Session expired or inactive"}, status_code=401)
        request.state.current_user, request.state.session_program, request.state.csrf_token = session_data
        request.state.program = request.state.session_program
        if request.method.upper() not in {"GET", "HEAD", "OPTIONS"}:
            supplied = request.headers.get("X-CSRF-Token", "")
            if not supplied or not hmac.compare_digest(supplied, request.state.csrf_token):
                return JSONResponse({"detail": "Invalid CSRF token"}, status_code=403)

    scoped_path = path.startswith("/api/warehouse") or path.startswith("/api/auth/users") or is_login
    if not scoped_path:
        return await call_next(request)

    program_value = request.query_params.get("program", "")
    body = b""
    if not program_value and request.method.upper() in {"POST", "PUT", "PATCH", "DELETE"}:
        body = await request.body()
        program_value = extract_program_from_body(body, request.headers.get("content-type", ""))

        async def receive():
            return {"type": "http.request", "body": body, "more_body": False}

        request._receive = receive

    if not program_value:
        return JSONResponse({"detail": "Program scope is required"}, status_code=400)
    if not is_valid_program_value(program_value):
        return JSONResponse({"detail": "Invalid program scope"}, status_code=400)
    request.state.program = normalize_program(program_value)
    if not is_login and request.state.program != request.state.session_program:
        return JSONResponse({"detail": "Program scope does not match this session"}, status_code=403)
    return await call_next(request)


def request_arrived_over_https(request: Request) -> bool:
    """Recognize HTTPS when Render terminates TLS before forwarding the request."""
    forwarded_proto = request.headers.get("X-Forwarded-Proto", "").split(",", 1)[0].strip().lower()
    return request.url.scheme == "https" or forwarded_proto == "https"


@app.middleware("http")
async def add_hsts_header(request: Request, call_next):
    response = await call_next(request)
    response.headers["X-Content-Type-Options"] = "nosniff"
    if request_arrived_over_https(request):
        response.headers["Strict-Transport-Security"] = "max-age=31536000"
    return response


def is_admin_role(role: str = "") -> bool:
    return str(role or "").strip().lower() == "admin"


def app_user_matches_program(user, program: str = DEFAULT_PROGRAM) -> bool:
    if is_admin_role(getattr(user, "role", "") if not isinstance(user, dict) else user.get("role", "")):
        return True
    user_program = user.get("program", DEFAULT_PROGRAM) if isinstance(user, dict) else getattr(user, "program", DEFAULT_PROGRAM)
    return normalize_program(user_program) == normalize_program(program)


APP_USERS = [
    {"username": "Aysar", "name": "Aysar", "role": "Admin", "password_hash": "$2b$12$3c72OtpvCsB4.CNyImCvcuQN//O7KqonCK3QuZWJs3jO/oUH6DMMO"},
    {"username": "Hamza", "name": "Hamza", "role": "Admin", "password_hash": "$2b$12$xAUkLrhxFwUXzQtTrrs86OQnEUl1a16kQhQtMlBtrfIN3HvHSZTVK"},
    {"username": "Aysar", "name": "Aysar", "role": "Requester", "password_hash": "$2b$12$xA.6M2y7h5OiplZjVzMi8.qsIoHbsjzt8.1zVBKQidm6u3UYiHYum"},
    {"username": "Hamza", "name": "Hamza", "role": "Requester", "password_hash": "$2b$12$LKYijkxCRZVxKPeY0AIA/O2I4actBdhNWVefJ7CN9c/1ituhQzt7q"},
    {"username": "Ryadh", "name": "Ryadh", "role": "Requester", "password_hash": "$2b$12$WiquFYrheGfO2LtKtswLo.J85oZ3IzlnI0md6tsQQTY4VqXR6hX12"},
    {"username": "Adel", "name": "Adel", "role": "Requester", "password_hash": "$2b$12$IaMjT3MNkht3xqCaj7jP4e2LmNwN7BpPzjs8YyS69pIHzX/6xZSPm"},
    {"username": "Nadeer", "name": "Nadeer", "role": "Requester", "password_hash": "$2b$12$DHRZmTb0yv1Qn7KtgV0L3Ongy6HznxkkLO1SN15v/3rsKSptFyOcq"},
    {"username": "Ghassan", "name": "Ghassan", "role": "Requester", "password_hash": "$2b$12$zEzqVlt6sJZgj7kQCsWY3.BElMy5nICAHRKq4dUcRvKrQba5B0Ef6"},
    {"username": "Mustafa", "name": "Mustafa", "role": "Approval", "password_hash": "$2b$12$7P79odcv0uV9bKpbOY6NWe0omDZ3ZYgCsFWp3me8i7cveBjcTU6YO"},
    {"username": "Tripoli", "name": "Tripoli", "role": "Warehouse Manager", "password_hash": "$2b$12$BqOEHrljHOmLipn6j4g1j.nKJpWWrp2SXu9fWw2.cUoZ434jKQCfy", "warehouse_name": "Tripoli"},
    {"username": "Misurata", "name": "Misurata", "role": "Warehouse Manager", "password_hash": "$2b$12$BqOEHrljHOmLipn6j4g1j.nKJpWWrp2SXu9fWw2.cUoZ434jKQCfy", "warehouse_name": "Misurata"},
    {"username": "FreeZone", "name": "FreeZone", "role": "Warehouse Manager", "password_hash": "$2b$12$dLg/7wO3.EBdDBzislnwlujcdQoMlPwrGi6H61X3OwMIiq3PgoIQS", "warehouse_name": "FreeZone"},
]

TEMP_MR_WAREHOUSE_MANAGER_OVERRIDE = ""


try:
    TRIPOLI_TZ = ZoneInfo("Africa/Tripoli")
except Exception:
    TRIPOLI_TZ = timezone(timedelta(hours=2))


def local_today() -> str:
    return datetime.now(TRIPOLI_TZ).date().isoformat()


def app_user_key(username: str, role: str) -> tuple[str, str]:
    return (username.strip().lower(), role.strip().lower())


def is_bcrypt_hash(value: str = "") -> bool:
    text = str(value or "")
    return text.startswith(("$2a$", "$2b$", "$2y$"))


def is_legacy_password_hash(value: str = "") -> bool:
    return str(value or "").startswith("pbkdf2_sha256$")


def hash_password(password: str) -> str:
    return bcrypt.hashpw(password.encode("utf-8"), bcrypt.gensalt(rounds=12)).decode("utf-8")


def verify_password(password: str, stored: str = "") -> bool:
    if not password or not stored:
        return False
    if is_bcrypt_hash(stored):
        try:
            return bcrypt.checkpw(password.encode("utf-8"), stored.encode("utf-8"))
        except ValueError:
            return False
    if is_legacy_password_hash(stored):
        try:
            _algorithm, iterations, salt, digest = stored.split("$", 3)
            derived = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt.encode("utf-8"), int(iterations))
            expected = base64.b64decode(digest.encode("ascii"))
            return hmac.compare_digest(derived, expected)
        except (ValueError, TypeError, UnicodeError):
            return False
    return hmac.compare_digest(password, stored)


def serialize_app_user(row, fallback: bool = False) -> dict:
    program = normalize_program(row.get("program", DEFAULT_PROGRAM) if fallback else getattr(row, "program", DEFAULT_PROGRAM))
    role = row["role"] if fallback else row.role
    return {
        "id": getattr(row, "id", "") or "",
        "program": program,
        "username": row["username"] if fallback else row.username,
        "name": (row.get("name") if fallback else row.name) or (row["username"] if fallback else row.username),
        "role": role,
        "email": (row.get("email") if fallback else row.email) or "",
        "warehouse_name": (row.get("warehouse_name") if fallback else row.warehouse_name) or "",
        "can_request_materials": bool(row.get("can_request_materials", False) if fallback else getattr(row, "can_request_materials", False))
        if role.strip().lower() == "warehouse manager"
        else False,
        "is_fallback": fallback,
    }


def fallback_user_template(username: str, role: str) -> dict | None:
    key = app_user_key(username, role)
    return next((row for row in APP_USERS if app_user_key(row["username"], row["role"]) == key), None)


def migrate_app_user_password_hashes() -> None:
    for program_key, session_factory in all_sessionmakers():
        try:
            with session_factory() as db:
                rows = db.query(AppUser).all()
                changed = False
                for row in rows:
                    if row.password_hash and not is_bcrypt_hash(row.password_hash) and not is_legacy_password_hash(row.password_hash) and len(str(row.password_hash)) <= 72:
                        row.password_hash = hash_password(row.password_hash)
                        changed = True
                if changed:
                    db.commit()
        except Exception:
            logger.exception("%s app user password migration failed", program_key)


migrate_app_user_password_hashes()


def seed_legacy_app_users() -> None:
    """Seed the original FTTH legacy accounts without copying them into Single RAN."""
    for program_key, session_factory in all_sessionmakers():
        if is_single_ran(program_key):
            continue
        with session_factory() as db:
            changed = False
            for legacy in APP_USERS:
                # Production has a global unique constraint on username, so an
                # existing account must never be reseeded under another role.
                existing = db.query(AppUser).filter(
                    func.lower(AppUser.username) == legacy["username"].lower(),
                ).first()
                if existing is None:
                    db.add(AppUser(program=normalize_program(program_key), username=legacy["username"], name=legacy["name"], role=legacy["role"], warehouse_name=legacy.get("warehouse_name", ""), password_hash=legacy["password_hash"], status="active"))
                    changed = True
            if changed:
                db.commit()


seed_legacy_app_users()


def sync_admin_users_to_secondary_databases() -> None:
    sessions = all_sessionmakers()
    if len(sessions) < 2:
        return
    try:
        with sessions[0][1]() as primary_db:
            admins = (
                primary_db.query(AppUser)
                .filter(AppUser.status == "active", func.lower(AppUser.role) == "admin")
                .all()
            )
            admin_rows = [
                {
                    "username": row.username,
                    "name": row.name or row.username,
                    "role": row.role,
                    "password_hash": row.password_hash,
                    "email": row.email or "",
                    "warehouse_name": row.warehouse_name or "",
                }
                for row in admins
                if row.username and row.password_hash
            ]
    except Exception:
        logger.exception("Primary admin user read failed")
        return
    for program_key, session_factory in sessions[1:]:
        try:
            with session_factory() as db:
                changed = False
                for row in admin_rows:
                    existing = (
                        db.query(AppUser)
                        .filter(func.lower(AppUser.username) == row["username"].lower(), func.lower(AppUser.role) == "admin")
                        .first()
                    )
                    if existing:
                        continue
                    db.add(
                        AppUser(
                            program=program_key,
                            username=row["username"],
                            name=row["name"],
                            role=row["role"],
                            password_hash=row["password_hash"],
                            email=row["email"],
                            warehouse_name=row["warehouse_name"],
                            status="active",
                        )
                    )
                    changed = True
                if changed:
                    db.commit()
        except Exception:
            logger.exception("%s admin user sync failed", program_key)


# Users are intentionally managed per program. Do not mirror FTTH admins into
# Single RAN automatically, because that would recreate accounts removed there.


def sync_product_part_numbers() -> None:
    for program_key, session_factory in all_sessionmakers():
        try:
            with session_factory() as db:
                rows = db.query(Product).all()
                changed = False
                for row in rows:
                    desired = product_part_number(row.sku, row.part_number)
                    if desired != (row.part_number or ""):
                        row.part_number = desired
                        changed = True
                if changed:
                    db.commit()
        except Exception:
            logger.exception("%s product part number sync failed", program_key)



def env_bool(name: str, default: bool = False) -> bool:
    value = os.getenv(name, "").strip().lower()
    if not value:
        return default
    return value in {"1", "true", "yes", "on"}


def env_list(name: str) -> list[str]:
    raw = os.getenv(name, "")
    return [part.strip() for part in raw.split(",") if part.strip()]


def send_email(to_emails: list[str], subject: str, body: str) -> bool:
    host = os.getenv("SMTP_HOST", "").strip()
    try:
        port = int(os.getenv("SMTP_PORT", "587"))
    except ValueError:
        logger.warning("MR email skipped: SMTP_PORT is invalid")
        return False
    username = os.getenv("SMTP_USERNAME", "").strip()
    password = os.getenv("SMTP_PASSWORD", "").strip()
    from_email = os.getenv("EMAIL_FROM", username).strip()
    from_name = os.getenv("EMAIL_FROM_NAME", "Global Technology Company").strip()
    if not host or not port or not username or not password or not from_email or not to_emails:
        logger.warning("MR email skipped: SMTP settings or recipients are missing")
        return False

    msg = EmailMessage()
    msg["From"] = formataddr((from_name, from_email))
    msg["Reply-To"] = from_email
    msg["To"] = ", ".join(to_emails)
    msg["Subject"] = subject
    msg.set_content(body)

    use_ssl = env_bool("SMTP_USE_SSL", port == 465)
    use_tls = env_bool("SMTP_USE_TLS", not use_ssl and port != 465)
    context = ssl.create_default_context()

    if use_ssl:
        with smtplib.SMTP_SSL(host, port, timeout=15, context=context) as smtp:
            smtp.login(username, password)
            smtp.send_message(msg)
    else:
        with smtplib.SMTP(host, port, timeout=15) as smtp:
            if use_tls:
                smtp.starttls(context=context)
            smtp.login(username, password)
            smtp.send_message(msg)
    return True


def approval_notification_emails(db: Session) -> list[str]:
    rows = (
        db.query(AppUser)
        .filter(AppUser.status == "active", func.lower(AppUser.role) == "approval")
        .all()
    )
    emails = [row.email.strip() for row in rows if getattr(row, "email", "") and "@" in row.email]
    return emails or env_list("APPROVAL_EMAIL_RECIPIENTS")


def normalize_email_list(values: list[str]) -> list[str]:
    emails: list[str] = []
    seen: set[str] = set()
    for value in values:
        email = str(value or "").strip()
        if "@" not in email:
            continue
        key = email.lower()
        if key in seen:
            continue
        seen.add(key)
        emails.append(email)
    return emails


def sr_admin_movement_notification_emails(db: Session, program: str) -> list[str]:
    if not is_single_ran(program):
        return []
    rows = (
        db.query(AppUser)
        .filter(
            AppUser.program == SINGLE_RAN_PROGRAM,
            AppUser.status == "active",
            func.lower(AppUser.role) == "admin",
            func.lower(AppUser.username) == "husseni",
        )
        .all()
    )
    return normalize_email_list([row.email for row in rows])


def movement_notification_recipients(db: Session, program: str, recipients: list[str]) -> list[str]:
    return normalize_email_list(recipients + sr_admin_movement_notification_emails(db, program))


def active_user_emails(
    db: Session,
    role: str,
    identifiers: list[str] | None = None,
    program: str | None = None,
) -> list[str]:
    query = db.query(AppUser).filter(AppUser.status == "active", func.lower(AppUser.role) == role.strip().lower())
    if program:
        query = query.filter(AppUser.program == normalize_program(program))
    rows = query.all()
    if identifiers:
        keys: set[str] = set()
        for value in identifiers:
            if str(value or "").strip():
                keys.update(warehouse_scope_keys(value) or {normalize_usage_key(value)})
        rows = [
            row
            for row in rows
            if normalize_usage_key(row.username) in keys
            or normalize_usage_key(row.name) in keys
            or warehouse_scope_is_all(getattr(row, "warehouse_name", ""))
            or bool(warehouse_scope_keys(getattr(row, "warehouse_name", "")).intersection(keys))
        ]
    return normalize_email_list([row.email for row in rows])


def requester_notification_emails(row: MaterialRequisition, db: Session) -> list[str]:
    identifiers = [row.requester_name, row.created_by]
    return active_user_emails(db, "requester", identifiers, row.program)


def warehouse_scope_is_all(value: str) -> bool:
    return normalize_usage_key(value) in {"all", "allwarehouses", "allwh"}


def warehouse_scope_keys(value: str) -> set[str]:
    key = normalize_usage_key(value)
    if not key:
        return set()
    keys = {key}
    if any(token in key for token in ("misurata", "misrata", "misrat")):
        keys.update({"misurata", "misrata", "misuratalnet", "misratalnet"})
    if "freezone" in key:
        keys.update({"freezone", "misuratafreezone", "misratafreezone"})
    if "tripoli" in key:
        keys.add("tripoli")
    return keys


def warehouse_scope_matches(viewer: str, warehouse_name: str) -> bool:
    warehouse_key = normalize_usage_key(warehouse_name)
    if warehouse_scope_is_all(viewer):
        return bool(warehouse_key) and "damage" not in warehouse_key
    viewer_keys = warehouse_scope_keys(viewer)
    if "freezone" in warehouse_key:
        warehouse_keys = {"freezone", "misuratafreezone", "misratafreezone"}
    elif any(token in warehouse_key for token in ("misurata", "misrata", "misrat")):
        warehouse_keys = {"misurata", "misrata", "misuratalnet", "misratalnet"}
    elif "tripoli" in warehouse_key:
        warehouse_keys = {"tripoli"}
    else:
        warehouse_keys = warehouse_scope_keys(warehouse_name)
    return bool(viewer_keys and warehouse_keys and viewer_keys.intersection(warehouse_keys))


def warehouse_manager_handles_mr(viewer: str, row: MaterialRequisition) -> bool:
    override_key = normalize_usage_key(TEMP_MR_WAREHOUSE_MANAGER_OVERRIDE)
    if override_key:
        return override_key in warehouse_scope_keys(viewer)
    return warehouse_scope_matches(viewer, row.warehouse.name if row.warehouse else "")


def warehouse_manager_notification_emails(row: MaterialRequisition, db: Session) -> list[str]:
    identifiers = [row.site_address or TEMP_MR_WAREHOUSE_MANAGER_OVERRIDE or (row.warehouse.name if row.warehouse else "")]
    return active_user_emails(db, "warehouse manager", identifiers, row.program)


def transfer_source_warehouse_manager_emails(row: MaterialTransfer, db: Session) -> list[str]:
    identifiers = [row.from_warehouse.name if row.from_warehouse else ""]
    return active_user_emails(db, "warehouse manager", identifiers, row.program)


def transfer_destination_warehouse_manager_emails(row: MaterialTransfer, db: Session) -> list[str]:
    identifiers = [row.to_warehouse.name if row.to_warehouse else ""]
    return active_user_emails(db, "warehouse manager", identifiers, row.program)


def is_source_warehouse_manager(actor: str, row: MaterialTransfer, db: Session) -> bool:
    actor_key = normalize_usage_key(actor)
    warehouse_name = row.from_warehouse.name if row.from_warehouse else ""
    if not actor_key or not warehouse_name:
        return False
    rows = (
        db.query(AppUser)
        .filter(AppUser.status == "active", func.lower(AppUser.role) == "warehouse manager")
        .all()
    )
    return any(
        (normalize_usage_key(user.username) == actor_key or normalize_usage_key(user.name) == actor_key)
        and warehouse_scope_matches(getattr(user, "warehouse_name", ""), warehouse_name)
        for user in rows
    )


def is_requisition_warehouse_manager(actor: str, row: MaterialRequisition, db: Session) -> bool:
    actor_key = normalize_usage_key(actor)
    warehouse_name = row.warehouse.name if row.warehouse else ""
    if not actor_key or not warehouse_name:
        return False
    rows = (
        db.query(AppUser)
        .filter(AppUser.status == "active", func.lower(AppUser.role) == "warehouse manager")
        .all()
    )
    return any(
        (normalize_usage_key(user.username) == actor_key or normalize_usage_key(user.name) == actor_key)
        and warehouse_scope_matches(getattr(user, "warehouse_name", ""), warehouse_name)
        for user in rows
    )


def notify_mr_email(row: MaterialRequisition, db: Session, recipients: list[str], subject: str, lines: list[str], audit_prefix: str) -> None:
    recipients = movement_notification_recipients(db, row.program, recipients)
    if not recipients:
        logger.warning("MR email skipped: no recipients configured for %s", audit_prefix)
        try:
            log_audit(
                db,
                f"{audit_prefix}_skipped",
                "material_requisition",
                row.order_number,
                "system",
                {"reason": "no_recipients", "recipients": []},
            )
            db.commit()
        except Exception:
            db.rollback()
        return
    try:
        send_email(recipients, subject, "\n".join(lines))
        log_audit(
            db,
            f"{audit_prefix}_sent",
            "material_requisition",
            row.order_number,
            "system",
            {"recipients": recipients},
        )
        db.commit()
    except Exception:
        db.rollback()
        logger.exception("Failed to send MR email: %s", audit_prefix)
        try:
            log_audit(
                db,
                f"{audit_prefix}_failed",
                "material_requisition",
                row.order_number,
                "system",
                {"recipients": recipients},
            )
            db.commit()
        except Exception:
            db.rollback()


def notify_transfer_email(row: MaterialTransfer, db: Session, recipients: list[str], subject: str, lines: list[str], audit_prefix: str) -> None:
    recipients = movement_notification_recipients(db, row.program, recipients)
    if not recipients:
        logger.warning("Transfer email skipped: no recipients configured for %s", audit_prefix)
        return
    try:
        send_email(recipients, subject, "\n".join(lines))
        log_audit(
            db,
            f"{audit_prefix}_sent",
            "material_transfer",
            row.transfer_number,
            "system",
            {"recipients": recipients},
        )
        db.commit()
    except Exception:
        db.rollback()
        logger.exception("Failed to send transfer email: %s", audit_prefix)


def notify_transfer_created(row: MaterialTransfer, db: Session) -> None:
    from_name = row.from_warehouse.name if row.from_warehouse else ""
    to_name = row.to_warehouse.name if row.to_warehouse else ""
    notify_transfer_email(
        row,
        db,
        approval_notification_emails(db),
        f"Approval needed: Material Transfer {row.transfer_number}",
        [
            "Hello,",
            "",
            "A material transfer has been created and is waiting for approval in the warehouse system.",
            "",
            f"Transfer No: {row.transfer_number}",
            f"Requester: {row.requester_name or '-'}",
            f"From Warehouse: {from_name or '-'}",
            f"To Warehouse: {to_name or '-'}",
            f"Status: Pending approval",
            f"Date: {row.transfer_date or local_today()}",
            "",
            "Please sign in to the warehouse system and review this transfer when convenient.",
            "",
            "This is an automated notification from Global Technology Company.",
        ],
        "transfer_created_email",
    )


def notify_transfer_approved(row: MaterialTransfer, db: Session) -> None:
    from_name = row.from_warehouse.name if row.from_warehouse else ""
    to_name = row.to_warehouse.name if row.to_warehouse else ""
    notify_transfer_email(
        row,
        db,
        transfer_destination_warehouse_manager_emails(row, db),
        f"Receiving action needed: Material Transfer {row.transfer_number}",
        [
            "Hello,",
            "",
            "A material transfer to your warehouse has been approved and is waiting for physical receiving confirmation.",
            "",
            f"Transfer No: {row.transfer_number}",
            f"From Warehouse: {from_name or '-'}",
            f"To Warehouse: {to_name or '-'}",
            f"Approved by: {row.approver_name or '-'}",
            "Status: Approved - waiting for your confirmation",
            "",
            "Please check the delivered materials, then sign in to the warehouse system and select Confirm.",
            "Stock will move only after your confirmation.",
            "",
            "This is an automated notification from Global Technology Company.",
        ],
        "transfer_approved_destination_email",
    )


def notify_transfer_returned_for_edit(row: MaterialTransfer, db: Session) -> None:
    from_name = row.from_warehouse.name if row.from_warehouse else ""
    to_name = row.to_warehouse.name if row.to_warehouse else ""
    notify_transfer_email(
        row,
        db,
        requester_notification_emails(row, db),
        f"Material Transfer {row.transfer_number} returned for edit",
        [
            "Hello,",
            "",
            "Your material transfer was returned for update.",
            "",
            f"Transfer No: {row.transfer_number}",
            f"From Warehouse: {from_name or '-'}",
            f"To Warehouse: {to_name or '-'}",
            f"Return reason: {row.approver_comment or '-'}",
            "Status: Returned for edit",
            "",
            "Please sign in to the warehouse system, update the transfer, and submit it again.",
            "",
            "This is an automated notification from Global Technology Company.",
        ],
        "transfer_returned_for_edit_email",
    )


def notify_transfer_returned_by_destination(row: MaterialTransfer, db: Session) -> None:
    from_name = row.from_warehouse.name if row.from_warehouse else ""
    to_name = row.to_warehouse.name if row.to_warehouse else ""
    notify_transfer_email(
        row,
        db,
        requester_notification_emails(row, db),
        f"Material Transfer {row.transfer_number} returned by receiving warehouse",
        [
            "Hello,",
            "",
            "Your approved material transfer was returned by the receiving warehouse before confirmation.",
            "No stock was moved.",
            "",
            f"Transfer No: {row.transfer_number}",
            f"From Warehouse: {from_name or '-'}",
            f"To Warehouse: {to_name or '-'}",
            f"Returned by: {row.receiver_name or '-'}",
            f"Return reason: {row.receiver_comment or '-'}",
            "Status: Returned for edit",
            "",
            "Please sign in to the warehouse system, update the transfer, and submit it again for approval.",
            "",
            "This is an automated notification from Global Technology Company.",
        ],
        "transfer_returned_by_destination_email",
    )


def notify_mr_created(row: MaterialRequisition, db: Session) -> None:
    warehouse_name = row.warehouse.name if row.warehouse else ""
    lines = [
        "Hello,",
        "",
        "A new material request has been submitted and is ready for your review in the warehouse system.",
        "",
        f"Material Request No: {row.order_number}",
        f"Requester: {row.requester_name or '-'}",
        f"Warehouse: {warehouse_name or '-'}",
        f"Site: {row.site_id or row.site_address or '-'}",
        f"Status: Pending approval",
        f"Date: {row.creation_date or local_today()}",
        "",
        "Please sign in to the warehouse system and review this request when convenient.",
        "",
        "This is an automated notification from Global Technology Company.",
    ]
    notify_mr_email(
        row,
        db,
        approval_notification_emails(db),
        f"Approval needed: Material Request {row.order_number}",
        lines,
        "mr_email",
    )


def notify_mr_approved(row: MaterialRequisition, db: Session) -> None:
    warehouse_name = row.warehouse.name if row.warehouse else ""
    approver_copy = approval_notification_emails(db)
    notify_mr_email(
        row,
        db,
        warehouse_manager_notification_emails(row, db) + approver_copy,
        f"Warehouse action needed: Material Request {row.order_number}",
        [
            "Hello,",
            "",
            "A material request has been approved and is now ready for warehouse action.",
            "",
            f"Material Request No: {row.order_number}",
            f"Requester: {row.requester_name or '-'}",
            f"Warehouse: {warehouse_name or '-'}",
            f"Site: {row.site_id or row.site_address or '-'}",
            f"Approver: {row.receiver_name or '-'}",
            f"Status: Approved",
            "",
            "Please sign in to the warehouse system and continue processing this request.",
            "",
            "This is an automated notification from Global Technology Company.",
        ],
        "mr_approved_warehouse_email",
    )
    notify_mr_email(
        row,
        db,
        requester_notification_emails(row, db) + approver_copy,
        f"Your material request {row.order_number} was approved",
        [
            "Hello,",
            "",
            "Your material request has been approved.",
            "",
            f"Material Request No: {row.order_number}",
            f"Warehouse: {warehouse_name or '-'}",
            f"Site: {row.site_id or row.site_address or '-'}",
            f"Approved by: {row.receiver_name or '-'}",
            f"Status: Approved",
            "",
            "The request is now with the warehouse team for the next step.",
            "",
            "This is an automated notification from Global Technology Company.",
        ],
        "mr_approved_requester_email",
    )


def notify_mr_rejected(row: MaterialRequisition, db: Session) -> None:
    warehouse_name = row.warehouse.name if row.warehouse else ""
    notify_mr_email(
        row,
        db,
        requester_notification_emails(row, db) + approval_notification_emails(db),
        f"Your material request {row.order_number} was rejected",
        [
            "Hello,",
            "",
            "Your material request was rejected.",
            "",
            f"Material Request No: {row.order_number}",
            f"Warehouse: {warehouse_name or '-'}",
            f"Site: {row.site_id or row.site_address or '-'}",
            f"Reviewed by: {row.receiver_name or '-'}",
            f"Comment: {row.receiver_comment or '-'}",
            f"Status: Rejected",
            "",
            "Please sign in to the warehouse system for details.",
            "",
            "This is an automated notification from Global Technology Company.",
        ],
        "mr_rejected_email",
    )


def notify_mr_returned_for_edit(row: MaterialRequisition, db: Session) -> None:
    warehouse_name = row.warehouse.name if row.warehouse else ""
    notify_mr_email(
        row,
        db,
        requester_notification_emails(row, db) + approval_notification_emails(db),
        f"Material request {row.order_number} returned for edit",
        [
            "Hello,",
            "",
            "Your material request was returned for update.",
            "",
            f"Material Request No: {row.order_number}",
            f"Warehouse: {warehouse_name or '-'}",
            f"Site: {row.site_id or row.site_address or '-'}",
            f"Return reason: {row.return_reason or row.receiver_comment or '-'}",
            f"Status: Returned for edit",
            "",
            "Please sign in to the warehouse system, update the request, and submit it again.",
            "",
            "This is an automated notification from Global Technology Company.",
        ],
        "mr_returned_email",
    )


def notify_mr_issued(row: MaterialRequisition, db: Session) -> None:
    warehouse_name = row.warehouse.name if row.warehouse else ""
    notify_mr_email(
        row,
        db,
        requester_notification_emails(row, db) + approval_notification_emails(db),
        f"Material request {row.order_number} was issued",
        [
            "Hello,",
            "",
            "A material request has been issued by the warehouse team.",
            "",
            f"Material Request No: {row.order_number}",
            f"Warehouse: {warehouse_name or '-'}",
            f"Site: {row.site_id or row.site_address or '-'}",
            f"Requester: {row.requester_name or '-'}",
            f"Approver: {row.receiver_name or '-'}",
            f"Status: Issued",
            "",
            "Please sign in to the warehouse system for details.",
            "",
            "This is an automated notification from Global Technology Company.",
        ],
        "mr_issued_email",
    )


class LoginIn(BaseModel):
    username: str
    password: str
    program: str = DEFAULT_PROGRAM


class AppUserIn(BaseModel):
    username: str
    password: str = ""
    role: Literal["Admin", "Management", "Requester", "Approval", "Warehouse Manager"]
    name: str = ""
    email: str = ""
    warehouse_name: str = ""
    can_request_materials: bool = False
    program: str = DEFAULT_PROGRAM


class AppUserDeleteIn(BaseModel):
    username: str
    role: str
    program: str = DEFAULT_PROGRAM


class WarehouseIn(BaseModel):
    name: str
    location: str = ""
    program: str = DEFAULT_PROGRAM


class SiteIn(BaseModel):
    name: str
    program: str = DEFAULT_PROGRAM


class TripoliInstalledPoleOverrideIn(BaseModel):
    count: int = Field(ge=0, le=1_000_000)
    enabled: bool = True


class FiberMapBoxSelectionIn(BaseModel):
    xbox: str
    code: str
    box_type: str = ""
    cable_length_m: float | None = Field(default=None, ge=1, le=100_000)


class FiberMapChangeIn(BaseModel):
    area: str
    action: Literal["add", "delete"]
    selections: list[FiberMapBoxSelectionIn] = Field(min_length=1, max_length=100)
    expected_revision: str
    start_date: str = ""
    end_date: str = ""
    target_users: int = Field(default=0, ge=0, le=10_000_000)


class FiberMapMissingInstallEntryIn(BaseModel):
    xbox: str
    code: str
    cable_length_m: float = Field(ge=1, le=100_000)


class FiberMapMissingInstallIn(BaseModel):
    area: str
    expected_revision: str
    submission_key: str
    entries: list[FiberMapMissingInstallEntryIn] = Field(min_length=1, max_length=100)
    date: str = ""
    supervisor_name: str = ""
    team_leader: str = ""
    notes: str = ""
    cable_route: str = "Aerial"


class FiberMapLineToggleIn(BaseModel):
    area: str
    xbox: str
    hub: str
    line: str
    enabled: bool = True
    expected_revision: str


class TechnicianIn(BaseModel):
    name: str
    phone: str = ""
    program: str = DEFAULT_PROGRAM


class ProductIn(BaseModel):
    program: str = DEFAULT_PROGRAM
    sku: str
    part_number: str = ""
    category: str = ""
    name: str
    item_detail: str = ""
    vendor: str = ""
    qr_code: str = ""
    unit: str = "PCS"
    tracking_type: Literal["bulk", "serialized"] = "bulk"
    min_stock: float = 0


class ProductVendorIn(BaseModel):
    program: str = DEFAULT_PROGRAM
    vendor: str = ""


class MaterialScanIn(BaseModel):
    code: str
    actor: str = "system"
    program: str = DEFAULT_PROGRAM


class ReceiveItemIn(BaseModel):
    product_id: int
    quantity: float = Field(gt=0)
    serial_numbers: list[str] = []


class ReceiveIn(BaseModel):
    program: str = DEFAULT_PROGRAM
    warehouse_id: int
    supplier: str = ""
    receipt_number: str = ""
    invoice_number: str = ""
    receipt_date: str = ""
    created_by: str = "system"
    items: list[ReceiveItemIn]


class InventoryReceiveIn(BaseModel):
    program: str = DEFAULT_PROGRAM
    receipt_date: str = ""
    receipt_number: str = ""
    invoice_number: str = ""
    supplier: str = ""
    warehouse_id: int
    sku: str
    part_number: str = ""
    name: str
    quantity: float = Field(gt=0)
    unit: str = "PCS"
    qr_code: str = ""
    category: str = ""
    created_by: str = "manager"


class InventoryReceiveBulkItemIn(BaseModel):
    sku: str
    part_number: str = ""
    name: str
    quantity: float = Field(gt=0)
    unit: str = "PCS"
    qr_code: str = ""
    category: str = ""


class InventoryReceiveBulkIn(BaseModel):
    program: str = SINGLE_RAN_PROGRAM
    receipt_date: str = ""
    receipt_number: str = ""
    invoice_number: str = ""
    supplier: str = ""
    warehouse_id: int
    items: list[InventoryReceiveBulkItemIn] = Field(min_length=1, max_length=500)
    created_by: str = "manager"


MAX_INVOICE_FILE_BYTES = 10 * 1024 * 1024
INVOICE_FILE_EXTENSIONS = {".pdf", ".png", ".jpg", ".jpeg"}
INVOICE_CONTENT_TYPES = {
    ".pdf": "application/pdf",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
}


async def inventory_receive_payload(request: Request) -> tuple[InventoryReceiveIn, str, str, bytes | None]:
    """Accept either the legacy JSON payload or a multipart request with an invoice."""
    content_type = str(request.headers.get("content-type") or "").lower()
    if "multipart/form-data" not in content_type:
        try:
            return InventoryReceiveIn.model_validate(await request.json()), "", "", None
        except ValidationError as exc:
            raise HTTPException(status_code=422, detail=exc.errors()) from exc

    form = await request.form()
    values = {key: form.get(key, "") for key in InventoryReceiveIn.model_fields}
    try:
        data = InventoryReceiveIn.model_validate(values)
    except ValidationError as exc:
        raise HTTPException(status_code=422, detail=exc.errors()) from exc

    uploaded = form.get("invoice_file")
    if not uploaded or not getattr(uploaded, "filename", ""):
        return data, "", "", None
    filename = os.path.basename(str(uploaded.filename)).strip()
    extension = os.path.splitext(filename)[1].lower()
    if not filename or extension not in INVOICE_FILE_EXTENSIONS:
        raise HTTPException(status_code=400, detail="Invoice must be a PDF, PNG, JPG, or JPEG file")
    filename = re.sub(r"[^A-Za-z0-9._-]", "_", filename)
    contents = await uploaded.read()
    if not contents:
        raise HTTPException(status_code=400, detail="Invoice file is empty")
    if len(contents) > MAX_INVOICE_FILE_BYTES:
        raise HTTPException(status_code=400, detail="Invoice file must be 10 MB or smaller")
    return data, filename, INVOICE_CONTENT_TYPES[extension], contents


def parse_sr_receive_workbook(uploaded, filename: str) -> list[dict]:
    safe_name = os.path.basename(str(filename or "").replace("\\", "/"))
    if os.path.splitext(safe_name)[1].lower() != ".xlsx":
        raise HTTPException(status_code=400, detail="Materials file must be an .xlsx Excel workbook")
    content = uploaded
    if not content or len(content) > MAX_INVOICE_FILE_BYTES:
        raise HTTPException(status_code=400, detail="Excel file must be non-empty and 10 MB or smaller")
    try:
        workbook = load_workbook(io.BytesIO(content), read_only=True, data_only=True)
        sheet = workbook.active
        header_row = None
        columns = {}
        aliases = {
            "sku": {"sku", "materialsku", "itemcode", "materialcode"},
            "part_number": {"part", "partnumber", "partnbr", "partno", "partid"},
            "name": {"description", "materialdescription", "materialname", "itemdescription", "itemname", "name"},
            "quantity": {"quantity", "qty", "receivedquantity", "receivedqty"},
            "unit": {"unit", "uom", "unitofmeasure"},
            "qr_code": {"qrcode", "qr"},
            "category": {"category", "materialcategory"},
            "excel_vendor": {"vendor", "supplier"},
            "excel_warehouse": {"wh", "warehouse", "warehousename"},
        }
        for row_number, row in enumerate(sheet.iter_rows(min_row=1, max_row=15, values_only=True), start=1):
            candidate = {key: index for index, value in enumerate(row) for key, names in aliases.items() if excel_key(value) in names}
            if "name" in candidate and "quantity" in candidate and ("sku" in candidate or "part_number" in candidate):
                header_row, columns = row_number, candidate
                break
        if header_row is None:
            raise HTTPException(status_code=400, detail="Excel headers must include Description, Quantity, and either SKU or Part #")

        items = []
        errors = []
        for row_number, row in enumerate(sheet.iter_rows(min_row=header_row + 1, values_only=True), start=header_row + 1):
            values = {key: excel_text(row[index]) if index < len(row) else "" for key, index in columns.items()}
            if not any(values.values()):
                continue
            sku = values.get("sku", "") or values.get("part_number", "")
            name = values.get("name", "")
            raw_quantity = values.get("quantity", "").replace(",", "")
            try:
                quantity = float(raw_quantity)
            except (TypeError, ValueError):
                quantity = 0
            if not sku or not name or not math.isfinite(quantity) or quantity <= 0:
                errors.append(f"Row {row_number}: SKU/Part #, Description, and a positive Quantity are required")
                continue
            items.append({
                "sku": sku,
                "part_number": values.get("part_number", ""),
                "name": name,
                "quantity": quantity,
                "unit": values.get("unit", "") or "PCS",
                "qr_code": values.get("qr_code", ""),
                "category": values.get("category", ""),
                "excel_vendor": values.get("excel_vendor", ""),
                "excel_warehouse": values.get("excel_warehouse", ""),
                "row_number": row_number,
            })
            if len(items) > 500:
                raise HTTPException(status_code=400, detail="A single Excel receipt can contain up to 500 material rows")
        if errors:
            raise HTTPException(status_code=400, detail="; ".join(errors[:20]))
        if not items:
            raise HTTPException(status_code=400, detail="No material rows found under the Excel headers")
        return items
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=400, detail="Could not read the Excel workbook. Check that it is a valid .xlsx file") from exc


class InventoryAdjustmentIn(BaseModel):
    program: str = DEFAULT_PROGRAM
    warehouse_id: int
    sku: str
    quantity: float = Field(ge=0)
    note: str = ""
    created_by: str = "manager"


class ProductPurgeIn(BaseModel):
    actor: str = "admin"
    role: str = "Admin"
    program: str = DEFAULT_PROGRAM


class IssueItemIn(BaseModel):
    product_id: int
    quantity: float = Field(gt=0)
    serial_numbers: list[str] = []


class IssueIn(BaseModel):
    program: str = DEFAULT_PROGRAM
    warehouse_id: int
    technician_id: int
    created_by: str = "system"
    items: list[IssueItemIn]


class MaterialRequisitionItemIn(BaseModel):
    product_id: int | None = None
    part_nbr: str = ""
    model: str = ""
    description: str
    vendor: str = ""
    uom: str = "PCS"
    quantity: float = Field(gt=0)
    remark: str = ""


class MaterialRequisitionIn(BaseModel):
    program: str = DEFAULT_PROGRAM
    submission_token: str = ""
    creation_date: str = ""
    warehouse_id: int
    entity: str = "Rollout"
    project_name: str = "FTTH"
    site_id: str = ""
    site_address: str = ""
    wo_no: str = ""
    product_domain: str = "Passive"
    team_leader: str = ""
    receiver_tel: str = ""
    request_shipment_time: str = ""
    request_arrived_site_time: str = ""
    requester_name: str = ""
    requester_title: str = ""
    requester_signature: str = ""
    requester_date: str = ""
    requester_comment: str = ""
    receiver_name: str = ""
    receiver_title: str = ""
    receiver_signature: str = ""
    receiver_date: str = ""
    receiver_comment: str = ""
    return_reason: str = ""
    created_by: str = "manager"
    issue_immediately: bool = False
    items: list[MaterialRequisitionItemIn]


class MaterialRequisitionSignatureIn(BaseModel):
    program: str = DEFAULT_PROGRAM
    role: Literal["requester", "receiver"]
    name: str = ""
    title: str = ""
    date: str = ""
    signature: str
    comment: str = ""


class MaterialRequisitionActionIn(BaseModel):
    actor: str = "manager"
    title: str = ""
    comment: str = ""
    signature: str = ""
    program: str = DEFAULT_PROGRAM


class MaterialTransferItemIn(BaseModel):
    product_id: int
    quantity: float = Field(gt=0)
    remark: str = ""


class MaterialTransferIn(BaseModel):
    program: str = DEFAULT_PROGRAM
    transfer_date: str = ""
    from_warehouse_id: int
    to_warehouse_id: int
    reference_no: str = ""
    reason: str = ""
    requester_name: str = ""
    requester_title: str = ""
    approver_name: str = ""
    approver_title: str = ""
    receiver_name: str = ""
    created_by: str = "manager"
    items: list[MaterialTransferItemIn]


class MaterialReturnItemIn(BaseModel):
    product_id: int
    quantity: float = Field(gt=0)
    condition: str = "Good"
    remark: str = ""
    serial_numbers: list[str] = Field(default_factory=list)


class MaterialReturnIn(BaseModel):
    program: str = DEFAULT_PROGRAM
    return_date: str = ""
    site_id: str = ""
    site_address: str = ""
    warehouse_id: int
    returned_by: str = ""
    received_by: str = ""
    reason: str = ""
    material_status: str = "New"
    created_by: str = "manager"
    items: list[MaterialReturnItemIn]


class RolloutConsumptionConfirmationIn(BaseModel):
    product_id: int = Field(gt=0)
    confirmed_consumed_quantity: Decimal = Field(gt=0)
    uom: str = Field(min_length=1, max_length=24)
    effective_date: str = Field(
        default_factory=lambda: datetime.now(TRIPOLI_TZ).date().isoformat(),
        min_length=10,
        max_length=10,
    )


def db_session(request: Request):
    program_key = normalize_program(getattr(request.state, "program", request.query_params.get("program", DEFAULT_PROGRAM)))
    db = get_sessionmaker(program_key)()
    try:
        yield db
    finally:
        db.close()


def session_token_hash(token: str) -> str:
    return hmac.new(SESSION_SECRET.encode("utf-8"), token.encode("utf-8"), hashlib.sha256).hexdigest()


def session_user_payload(user: AppUser, program: str) -> dict:
    program_key = normalize_program(program)
    return {
        "id": user.id,
        "program": program_key,
        "username": user.username,
        "name": user.name or user.username,
        "role": user.role,
        "warehouse_name": user.warehouse_name or "",
        "area_builder_access": bool(user.area_builder_access) or is_admin_role(user.role),
        "can_request_materials": bool(getattr(user, "can_request_materials", False))
        if user.role.strip().lower() == "warehouse manager"
        else False,
    }


def create_app_session(db: Session, user: AppUser, program: str) -> tuple[str, str]:
    now = datetime.now(timezone.utc)
    db.query(AppSession).filter(AppSession.expires_at <= now).delete(synchronize_session=False)
    token = secrets.token_urlsafe(48)
    csrf_token = secrets.token_urlsafe(32)
    db.add(AppSession(token_hash=session_token_hash(token), csrf_token=csrf_token, user_id=user.id, program=normalize_program(program), expires_at=now + timedelta(hours=SESSION_TTL_HOURS)))
    db.commit()
    return token, csrf_token


def clear_app_session(db: Session, token: str) -> None:
    if token:
        db.query(AppSession).filter(AppSession.token_hash == session_token_hash(token)).delete(synchronize_session=False)
        db.commit()


def current_user(request: Request) -> AppUser:
    user = getattr(request.state, "current_user", None)
    if user is None:
        raise HTTPException(status_code=401, detail="Authentication required")
    return user


def require_roles(request: Request, *roles: str) -> AppUser:
    user = current_user(request)
    if user.role.strip().lower() not in {role.strip().lower() for role in roles}:
        raise HTTPException(status_code=403, detail="You do not have permission for this action")
    return user


def can_request_materials(user: AppUser, program: str = DEFAULT_PROGRAM) -> bool:
    role = user.role.strip().lower()
    if role in {"admin", "management", "requester"}:
        return True
    return role == "warehouse manager" and bool(getattr(user, "can_request_materials", False))


def can_manager_view_own_requisitions(user: AppUser, program: str = DEFAULT_PROGRAM) -> bool:
    return (
        user.role.strip().lower() == "warehouse manager"
        and bool(getattr(user, "can_request_materials", False))
    )


def require_material_request_access(request: Request, program: str = DEFAULT_PROGRAM) -> AppUser:
    user = current_user(request)
    program_key = normalize_program(program)
    session_program = normalize_program(getattr(request.state, "session_program", program_key))
    if session_program != program_key or not can_request_materials(user, program_key):
        raise HTTPException(status_code=403, detail="You do not have permission to create material requisitions")
    return user


def can_access_area_builder(user: AppUser, program: str = DEFAULT_PROGRAM) -> bool:
    return not is_single_ran(program) and (is_admin_role(user.role) or bool(user.area_builder_access))


def require_area_builder_access(request: Request) -> AppUser:
    user = current_user(request)
    if not can_access_area_builder(user, getattr(request.state, "session_program", DEFAULT_PROGRAM)):
        raise HTTPException(status_code=403, detail="You do not have permission to use Area Builder")
    return user


def request_actor(request: Request) -> str:
    user = current_user(request)
    return user.name or user.username


app.include_router(build_site_inventory_router(db_session, normalize_program, require_roles, request_actor))
app.include_router(build_site_transfer_router(db_session, normalize_program, require_roles, request_actor))


def request_scope_viewer(request: Request) -> str:
    user = current_user(request)
    if user.role.strip().lower() == "warehouse manager":
        return user.warehouse_name or user.name or user.username
    return request_actor(request)


def requisition_view_context(request: Request, program: str) -> tuple[str, str, str, bool]:
    user = current_user(request)
    can_view_own = can_manager_view_own_requisitions(user, program)
    identity = (user.name or user.username) if can_view_own else ""
    return request_scope_viewer(request), user.role, identity, can_view_own


def user_can_access_warehouse(user: AppUser, warehouse: Warehouse | None) -> bool:
    role = user.role.strip().lower()
    if role in {"admin", "management"}:
        return True
    if role != "warehouse manager" or warehouse is None:
        return False
    if warehouse_scope_is_all(user.warehouse_name):
        return warehouse.status != VIRTUAL_DAMAGE_WAREHOUSE_STATUS
    return warehouse_scope_matches(user.warehouse_name or user.username or user.name, warehouse.name)


def require_warehouse_access(request: Request, db: Session, warehouse_id: int, program: str) -> Warehouse:
    warehouse = require_warehouse(db, warehouse_id, program)
    if not user_can_access_warehouse(current_user(request), warehouse):
        raise HTTPException(status_code=403, detail="You do not have access to this warehouse")
    return warehouse


def allowed_warehouse_ids(request: Request, db: Session, program: str) -> list[int] | None:
    user = current_user(request)
    if user.role.strip().lower() in {"admin", "management", "approval", "requester"}:
        return None
    if user.role.strip().lower() != "warehouse manager":
        return []
    scope = user.warehouse_name or user.username or user.name
    warehouses = db.query(Warehouse).filter(
        Warehouse.program == normalize_program(program),
        or_(Warehouse.status.is_(None), Warehouse.status != VIRTUAL_DAMAGE_WAREHOUSE_STATUS),
    ).all()
    if warehouse_scope_is_all(scope):
        return [row.id for row in warehouses]
    return [row.id for row in warehouses if warehouse_scope_matches(scope, row.name)]


def regular_warehouse_ids_query(db: Session, program: str):
    return db.query(Warehouse.id).filter(
        Warehouse.program == normalize_program(program),
        or_(Warehouse.status.is_(None), Warehouse.status != VIRTUAL_DAMAGE_WAREHOUSE_STATUS),
    )


def get_or_create_virtual_damage_warehouse(db: Session, program: str, source: Warehouse | None = None) -> Warehouse:
    program_key = normalize_program(program)
    if source is not None:
        locked_source = db.query(Warehouse).filter(
            Warehouse.id == source.id,
            Warehouse.program == program_key,
        ).with_for_update().first()
        if locked_source is None or locked_source.status == VIRTUAL_DAMAGE_WAREHOUSE_STATUS:
            raise HTTPException(status_code=400, detail="A physical source warehouse is required")

    row = db.query(Warehouse).filter(
        Warehouse.program == program_key,
        Warehouse.name == "Damage",
        Warehouse.status == VIRTUAL_DAMAGE_WAREHOUSE_STATUS,
    ).first()
    if row is not None:
        return row
    conflicting = db.query(Warehouse).filter(
        Warehouse.program == program_key,
        Warehouse.name == "Damage",
    ).first()
    if conflicting is not None:
        raise HTTPException(status_code=409, detail="A physical warehouse already uses the name Damage")
    try:
        with db.begin_nested():
            row = Warehouse(
                program=program_key,
                name="Damage",
                location="central_damage_warehouse",
                status=VIRTUAL_DAMAGE_WAREHOUSE_STATUS,
            )
            db.add(row)
            db.flush()
        return row
    except IntegrityError:
        row = db.query(Warehouse).filter(
            Warehouse.program == program_key,
            Warehouse.name == "Damage",
            Warehouse.status == VIRTUAL_DAMAGE_WAREHOUSE_STATUS,
        ).first()
        if row is None:
            raise
        return row


def virtual_damage_report(request: Request, db: Session, program: str) -> dict:
    user = current_user(request)
    role = user.role.strip().lower()
    if role not in {"admin", "management", "warehouse manager"}:
        return {"total_quantity": 0, "items": [], "events": []}
    program_key = normalize_program(program)
    virtual_rows = db.query(Warehouse).filter(
        Warehouse.program == program_key,
        Warehouse.status == VIRTUAL_DAMAGE_WAREHOUSE_STATUS,
    ).all()
    virtual_by_id = {row.id: row for row in virtual_rows}
    totals = {}
    balances = db.query(StockBalance).options(joinedload(StockBalance.product)).filter(
        StockBalance.program == program_key,
        StockBalance.warehouse_id.in_(list(virtual_by_id) or [-1]),
        StockBalance.quantity > 0,
    ).all()
    for balance in balances:
        if balance.product is None:
            continue
        item = totals.setdefault(balance.product_id, {
            "source_warehouse": "All warehouses",
            "warehouse": "Damage",
            "product": product_display_name(balance.product),
            "sku": balance.product.sku,
            "part_number": product_part_number(balance.product.sku, balance.product.part_number),
            "unit": balance.product.unit or "PCS",
            "quantity": 0,
        })
        item["quantity"] += float(balance.quantity or 0)
    movements = db.query(
        StockMovement,
        Warehouse.name.label("source_warehouse"),
    ).outerjoin(
        MaterialReturnItem,
        MaterialReturnItem.id == StockMovement.source_item_id,
    ).outerjoin(
        MaterialReturn,
        MaterialReturn.id == MaterialReturnItem.return_id,
    ).outerjoin(
        Warehouse,
        Warehouse.id == MaterialReturn.warehouse_id,
    ).options(
        joinedload(StockMovement.product),
    ).filter(
        StockMovement.program == program_key,
        StockMovement.movement_type == "damage_in",
        StockMovement.warehouse_id.in_(list(virtual_by_id) or [-1]),
    ).order_by(StockMovement.id.desc()).limit(50).all()
    events = []
    for row, source_name in movements:
        events.append({
            "date": row.created_at.isoformat() if row.created_at else "",
            "reference": row.reference,
            "source_item_id": row.source_item_id,
            "source_warehouse": source_name or "",
            "product": product_display_name(row.product),
            "sku": row.product.sku if row.product else "",
            "serial_number": row.serial_number or "",
            "quantity": float(row.quantity or 0),
            "note": row.note or "",
        })
    items = sorted(totals.values(), key=lambda item: (item["source_warehouse"], item["product"]))
    return {"total_quantity": sum(item["quantity"] for item in items), "items": items, "events": events[:50]}


def require_program_record(row, program: str, label: str):
    if row is None or normalize_program(getattr(row, "program", DEFAULT_PROGRAM)) != normalize_program(program):
        raise HTTPException(status_code=404, detail=f"{label} not found")
    return row


def rollout_records_for_session(request: Request, rows: list[dict]) -> list[dict]:
    user = current_user(request)
    if user.role.strip().lower() != "warehouse manager":
        return rows
    scope = user.warehouse_name or user.name or user.username
    return [
        row for row in rows
        if warehouse_scope_matches(scope, str(row.get("city") or row.get("City") or ""))
        or warehouse_scope_matches(scope, str(row.get("Area") or row.get("area") or ""))
    ]


def rollout_sql_normalized(column, dialect_name: str = ""):
    lowered = func.lower(func.coalesce(column, ""))
    if dialect_name == "postgresql":
        return func.translate(lowered, ROLLOUT_SQL_STRIP_CHARS, "")
    if dialect_name == "sqlite":
        return func.rollout_normalize(column)
    expression = lowered
    for character in ROLLOUT_SQL_STRIP_CHARS:
        expression = func.replace(expression, character, "")
    return expression


def rollout_scope_sql_clause(scope: str, dialect_name: str = ""):
    keys = warehouse_scope_keys(scope)
    clauses = []
    city_keys = {"misurata", "misrata", "misrat", "misuratalnet", "misratalnet", "freezone", "misuratafreezone", "misratafreezone", "tripoli"}
    generic_keys = keys - city_keys
    for column in (RolloutRecord.city, RolloutRecord.area):
        normalized = rollout_sql_normalized(column, dialect_name)
        if generic_keys:
            clauses.append(normalized.in_(generic_keys))
        if keys & {"freezone", "misuratafreezone", "misratafreezone"}:
            clauses.append(normalized.contains("freezone"))
        if keys & {"misurata", "misrata", "misrat", "misuratalnet", "misratalnet"}:
            clauses.append(or_(
                normalized.contains("misurata"),
                normalized.contains("misrata"),
                normalized.contains("misrat"),
            ))
        if "tripoli" in keys:
            clauses.append(normalized.contains("tripoli"))
    return or_(*clauses) if clauses else RolloutRecord.id == -1


def rollout_record_query(
    request: Request,
    db: Session,
    *,
    search: str = "",
    area: str = "",
    city: str = "",
    status: str = "",
    item: str = "",
    team_leader: str = "",
    date_from: str = "",
    date_to: str = "",
    xbox: str = "",
):
    query = db.query(RolloutRecord)
    dialect_name = db.get_bind().dialect.name
    user = current_user(request)
    if user.role.strip().lower() == "warehouse manager":
        scope = user.warehouse_name or user.name or user.username
        query = query.filter(rollout_scope_sql_clause(scope, dialect_name))

    for term in re.findall(r"[\w]+", str(search or "").strip()[:120], flags=re.UNICODE):
        pattern = f"%{term}%"
        query = query.filter(or_(
            RolloutRecord.record_id.ilike(pattern),
            RolloutRecord.date.ilike(pattern),
            RolloutRecord.supervisor_name.ilike(pattern),
            RolloutRecord.team_leader.ilike(pattern),
            RolloutRecord.area.ilike(pattern),
            RolloutRecord.city.ilike(pattern),
            RolloutRecord.activity.ilike(pattern),
            RolloutRecord.item.ilike(pattern),
            RolloutRecord.material_type.ilike(pattern),
            RolloutRecord.mount_type.ilike(pattern),
            RolloutRecord.item_serial.ilike(pattern),
            RolloutRecord.status.ilike(pattern),
            RolloutRecord.related_to_xbox.ilike(pattern),
            RolloutRecord.cable_code.ilike(pattern),
            RolloutRecord.box_code.ilike(pattern),
            RolloutRecord.olt.ilike(pattern),
            RolloutRecord.cable_route.ilike(pattern),
            RolloutRecord.notes.ilike(pattern),
            func.cast(RolloutRecord.planned_quantity, String).ilike(pattern),
            func.cast(RolloutRecord.actual, String).ilike(pattern),
            func.cast(RolloutRecord.stock_remaining, String).ilike(pattern),
        ))

    for value, column in (
        (area, RolloutRecord.area),
        (city, RolloutRecord.city),
        (status, RolloutRecord.status),
        (item, RolloutRecord.item),
        (team_leader, RolloutRecord.team_leader),
    ):
        if str(value or "").strip():
            query = query.filter(column.ilike(f"%{str(value).strip()}%"))
    if str(xbox or "").strip():
        query = query.filter(rollout_xbox_filter_clause(RolloutRecord.related_to_xbox, xbox))
    if date_from:
        query = query.filter(RolloutRecord.date >= str(date_from).strip())
    if date_to:
        query = query.filter(RolloutRecord.date <= str(date_to).strip())
    return query


def rollout_page_metadata(total: int, page: int, page_size: int) -> dict:
    total_pages = math.ceil(total / page_size) if total and page_size else 0
    return {"total": total, "page": page, "page_size": page_size, "total_pages": total_pages}


def next_number(db: Session, model, prefix: str) -> str:
    number_column = next(
        (
            getattr(model, name)
            for name in ("order_number", "transfer_number", "return_number")
            if hasattr(model, name)
        ),
        None,
    )
    if number_column is None:
        raise RuntimeError(f"No number column configured for {model.__name__}")
    candidate = db.query(model).count() + 1
    while db.query(model).filter(number_column == f"{prefix}-{candidate:05d}").first():
        candidate += 1
    return f"{prefix}-{candidate:05d}"


def clear_warehouse_cache():
    global WAREHOUSE_CACHE_ESTIMATED_BYTES
    with WAREHOUSE_CACHE_LOCK:
        WAREHOUSE_CACHE.clear()
        WAREHOUSE_CACHE_ESTIMATED_BYTES = 0


def _estimated_cache_payload_size(payload: object) -> int:
    pending = [iter((payload,))]
    seen: set[int] = set()
    total = 0
    while pending:
        try:
            value = next(pending[-1])
        except StopIteration:
            pending.pop()
            continue
        identity = id(value)
        if identity in seen:
            continue
        seen.add(identity)
        if len(seen) > 100_000:
            return WAREHOUSE_CACHE_MAX_BYTES + 1
        total += sys.getsizeof(value)
        if total > WAREHOUSE_CACHE_MAX_BYTES:
            return total
        if isinstance(value, dict):
            pending.append(iter(value.keys()))
            pending.append(iter(value.values()))
        elif isinstance(value, (list, tuple, set, frozenset)):
            pending.append(iter(value))
    return total


def _prune_warehouse_cache_locked(now: float) -> None:
    global WAREHOUSE_CACHE_ESTIMATED_BYTES
    expired_keys = [
        key
        for key, (created_at, _, _) in WAREHOUSE_CACHE.items()
        if now - created_at >= WAREHOUSE_CACHE_TTL
    ]
    for key in expired_keys:
        _, _, estimated_bytes = WAREHOUSE_CACHE.pop(key)
        WAREHOUSE_CACHE_ESTIMATED_BYTES = max(0, WAREHOUSE_CACHE_ESTIMATED_BYTES - estimated_bytes)
        WAREHOUSE_CACHE_STATS["expired"] += 1


def _warehouse_cache_metrics_locked() -> dict:
    return {
        "entries": len(WAREHOUSE_CACHE),
        "estimated_bytes": WAREHOUSE_CACHE_ESTIMATED_BYTES,
        **WAREHOUSE_CACHE_STATS,
    }


def warehouse_cache_metrics() -> dict:
    """Return aggregate cache metrics only; cache keys and payloads are never exposed."""
    with WAREHOUSE_CACHE_LOCK:
        return _warehouse_cache_metrics_locked()


def _warehouse_cache_get(cache_key: str) -> dict | None:
    now = time.monotonic()
    metrics_to_log = None
    with WAREHOUSE_CACHE_LOCK:
        _prune_warehouse_cache_locked(now)
        entry = WAREHOUSE_CACHE.get(cache_key)
        if entry is None:
            WAREHOUSE_CACHE_STATS["misses"] += 1
            result = None
        else:
            WAREHOUSE_CACHE.move_to_end(cache_key)
            WAREHOUSE_CACHE_STATS["hits"] += 1
            result = entry[1]
        if (WAREHOUSE_CACHE_STATS["hits"] + WAREHOUSE_CACHE_STATS["misses"]) % 100 == 0:
            metrics_to_log = _warehouse_cache_metrics_locked()
    if metrics_to_log:
        logger.info(
            "warehouse_cache metrics entries=%d estimated_bytes=%d hits=%d misses=%d expired=%d evictions=%d",
            metrics_to_log["entries"],
            metrics_to_log["estimated_bytes"],
            metrics_to_log["hits"],
            metrics_to_log["misses"],
            metrics_to_log["expired"],
            metrics_to_log["evictions"],
        )
    return result


def _warehouse_cache_set(cache_key: str, payload: dict) -> None:
    global WAREHOUSE_CACHE_ESTIMATED_BYTES
    estimated_bytes = _estimated_cache_payload_size(payload)
    now = time.monotonic()
    was_skipped = False
    evicted = False
    with WAREHOUSE_CACHE_LOCK:
        _prune_warehouse_cache_locked(now)
        previous = WAREHOUSE_CACHE.pop(cache_key, None)
        if previous is not None:
            WAREHOUSE_CACHE_ESTIMATED_BYTES = max(0, WAREHOUSE_CACHE_ESTIMATED_BYTES - previous[2])
        if estimated_bytes > WAREHOUSE_CACHE_MAX_BYTES:
            WAREHOUSE_CACHE_STATS["skipped"] += 1
            was_skipped = True
        else:
            WAREHOUSE_CACHE[cache_key] = (now, payload, estimated_bytes)
            WAREHOUSE_CACHE_ESTIMATED_BYTES += estimated_bytes
            while (
                len(WAREHOUSE_CACHE) > WAREHOUSE_CACHE_MAX_ENTRIES
                or WAREHOUSE_CACHE_ESTIMATED_BYTES > WAREHOUSE_CACHE_MAX_BYTES
            ):
                _, (_, _, removed_bytes) = WAREHOUSE_CACHE.popitem(last=False)
                WAREHOUSE_CACHE_ESTIMATED_BYTES = max(0, WAREHOUSE_CACHE_ESTIMATED_BYTES - removed_bytes)
                WAREHOUSE_CACHE_STATS["evictions"] += 1
                evicted = True
    if was_skipped or evicted:
        metrics = warehouse_cache_metrics()
        logger.info(
            "warehouse_cache bounded entries=%d estimated_bytes=%d skipped=%s evicted=%s",
            metrics["entries"], metrics["estimated_bytes"], was_skipped, evicted,
        )


def clear_rollout_db_cache():
    global ROLLOUT_ENTRY_ID_CACHE
    ROLLOUT_ENTRY_ID_CACHE = None
    ROLLOUT_CODE_REFERENCE_CACHE.clear()


def log_audit(db: Session, action: str, entity_type: str, entity_id: str, actor: str, details: dict):
    clear_warehouse_cache()
    db.add(
        AuditLog(
            action=action,
            entity_type=entity_type,
            entity_id=str(entity_id),
            actor=actor or "system",
            details=json.dumps(details, ensure_ascii=False),
        )
    )


def stock_balance(db: Session, warehouse_id: int, product_id: int, program: str = DEFAULT_PROGRAM) -> StockBalance:
    program_key = normalize_program(program)
    row = (
        db.query(StockBalance)
        .filter(StockBalance.warehouse_id == warehouse_id, StockBalance.product_id == product_id, StockBalance.program == program_key)
        .first()
    )
    if row is None:
        row = StockBalance(program=program_key, warehouse_id=warehouse_id, product_id=product_id, quantity=0)
        db.add(row)
        db.flush()
    return row


def locked_stock_balance(db: Session, warehouse_id: int, product_id: int, program: str = DEFAULT_PROGRAM) -> StockBalance:
    program_key = normalize_program(program)
    stock_balance(db, warehouse_id, product_id, program_key)
    db.flush()
    return (
        db.query(StockBalance)
        .filter(
            StockBalance.program == program_key,
            StockBalance.warehouse_id == warehouse_id,
            StockBalance.product_id == product_id,
        )
        .with_for_update()
        .one()
    )


RESERVING_REQUISITION_STATUSES = {"pending_approval", "approved", "signed"}
RESERVING_TRANSFER_STATUSES = {"pending_approval", "approved"}


def reserved_stock_quantities(
    db: Session,
    program: str = DEFAULT_PROGRAM,
    exclude_requisition_id: int | None = None,
    exclude_transfer_id: int | None = None,
) -> dict[tuple[int, int], float]:
    """Return quantities held by open MR and outbound TR workflows."""
    program_key = normalize_program(program)
    reserved: dict[tuple[int, int], float] = {}

    requisition_items = (
        db.query(
            MaterialRequisition.warehouse_id,
            MaterialRequisitionItem.product_id,
            MaterialRequisitionItem.quantity,
        )
        .join(MaterialRequisitionItem, MaterialRequisitionItem.requisition_id == MaterialRequisition.id)
        .filter(
            MaterialRequisition.program == program_key,
            MaterialRequisition.status.in_(RESERVING_REQUISITION_STATUSES),
        )
    )
    if exclude_requisition_id:
        requisition_items = requisition_items.filter(MaterialRequisition.id != exclude_requisition_id)

    transfer_items = (
        db.query(
            MaterialTransfer.from_warehouse_id,
            MaterialTransferItem.product_id,
            MaterialTransferItem.quantity,
        )
        .join(MaterialTransferItem, MaterialTransferItem.transfer_id == MaterialTransfer.id)
        .filter(
            MaterialTransfer.program == program_key,
            MaterialTransfer.status.in_(RESERVING_TRANSFER_STATUSES),
        )
    )
    if exclude_transfer_id:
        transfer_items = transfer_items.filter(MaterialTransfer.id != exclude_transfer_id)
    for warehouse_id, product_id, quantity in requisition_items.union_all(transfer_items).all():
        if not product_id:
            continue
        key = (warehouse_id, product_id)
        reserved[key] = reserved.get(key, 0) + float(quantity or 0)

    return reserved


def validate_reservable_stock(
    db: Session,
    warehouse_id: int,
    items: list,
    program: str = DEFAULT_PROGRAM,
    exclude_requisition_id: int | None = None,
    exclude_transfer_id: int | None = None,
) -> None:
    """Prevent a new or edited workflow from consuming stock already reserved elsewhere."""
    program_key = normalize_program(program)
    requested: dict[int, float] = {}
    for item in items:
        product_id = int(getattr(item, "product_id", 0) or 0)
        if product_id:
            requested[product_id] = requested.get(product_id, 0) + float(getattr(item, "quantity", 0) or 0)

    # Lock each affected balance in a stable order so simultaneous requests cannot over-reserve it.
    balances: dict[int, StockBalance] = {}
    for product_id in sorted(requested):
        balances[product_id] = locked_stock_balance(db, warehouse_id, product_id, program_key)

    reserved = reserved_stock_quantities(
        db,
        program_key,
        exclude_requisition_id=exclude_requisition_id,
        exclude_transfer_id=exclude_transfer_id,
    )
    for product_id, requested_qty in requested.items():
        balance = balances[product_id]
        held = float(reserved.get((warehouse_id, product_id), 0) or 0)
        available = float(balance.quantity or 0) - held
        if requested_qty > available + 1e-9:
            product = require_product(db, product_id, program_key)
            raise HTTPException(
                status_code=400,
                detail=(
                    f"Insufficient available stock for {product_display_name(product)}. "
                    f"Requested {requested_qty:g}, stock {float(balance.quantity or 0):g}, "
                    f"reserved {held:g}, available {max(available, 0):g}."
                ),
            )


def technician_balance(db: Session, technician_id: int, product_id: int, program: str = DEFAULT_PROGRAM) -> TechnicianBalance:
    program_key = normalize_program(program)
    row = (
        db.query(TechnicianBalance)
        .filter(TechnicianBalance.technician_id == technician_id, TechnicianBalance.product_id == product_id, TechnicianBalance.program == program_key)
        .first()
    )
    if row is None:
        row = TechnicianBalance(program=program_key, technician_id=technician_id, product_id=product_id, quantity=0)
        db.add(row)
        db.flush()
    return row


def require_product(db: Session, product_id: int, program: str = DEFAULT_PROGRAM) -> Product:
    product = db.get(Product, product_id)
    if product is None or normalize_program(getattr(product, "program", DEFAULT_PROGRAM)) != normalize_program(program):
        raise HTTPException(status_code=404, detail=f"Product {product_id} not found")
    return product


def require_warehouse(db: Session, warehouse_id: int, program: str = DEFAULT_PROGRAM) -> Warehouse:
    warehouse = db.get(Warehouse, warehouse_id)
    if warehouse is None or normalize_program(getattr(warehouse, "program", DEFAULT_PROGRAM)) != normalize_program(program) or warehouse.status == VIRTUAL_DAMAGE_WAREHOUSE_STATUS:
        raise HTTPException(status_code=404, detail=f"Warehouse {warehouse_id} not found")
    return warehouse


def require_technician(db: Session, technician_id: int, program: str = DEFAULT_PROGRAM) -> Technician:
    technician = db.get(Technician, technician_id)
    if technician is None or normalize_program(getattr(technician, "program", DEFAULT_PROGRAM)) != normalize_program(program):
        raise HTTPException(status_code=404, detail=f"Technician {technician_id} not found")
    return technician


def validate_serial_count(product: Product, quantity: float, serial_numbers: list[str]):
    if product.tracking_type != "serialized":
        return
    if quantity != int(quantity):
        raise HTTPException(status_code=400, detail="Serialized item quantity must be a whole number")
    if len(serial_numbers) != int(quantity):
        raise HTTPException(status_code=400, detail=f"{product.sku} requires one serial number per unit")
    if len(set(serial_numbers)) != len(serial_numbers):
        raise HTTPException(status_code=400, detail=f"{product.sku} has duplicate serial numbers in the request")


def normalize_rollout_cable_material_type(value) -> str:
    material = str(value or "").strip()
    match = re.fullmatch(r"(Single-Core Distribution Cable[_ ]?)(\d+)(?:\.(\d+))?m", material, flags=re.I)
    if not match:
        return material
    fraction = (match.group(3) or "").rstrip("0")
    length = match.group(2) + (f".{fraction}" if fraction else "")
    return f"{match.group(1)}{length}m"


def row_to_record(row: RolloutRecord) -> dict:
    return {
        "ID": row.record_id,
        "Date": row.date,
        "Supervisor Name": row.supervisor_name,
        "team leader": row.team_leader,
        "Area": row.area,
        "city": row.city,
        "Activity": row.activity,
        "item": row.item,
        "material type": normalize_rollout_cable_material_type(row.material_type),
        "mount type": row.mount_type,
        "item serial": row.item_serial,
        "planed quantity": row.planned_quantity,
        "actual": row.actual,
        "stock remaining": row.stock_remaining,
        "staus": row.status,
        "laser": row.laser,
        "acceptance": row.acceptance,
        "scan": row.scan,
        "labeling": row.labeling,
        "Related to XBOX": row.related_to_xbox,
        "entry time": row.entry_time,
        "cable code": row.cable_code,
        "box code": row.box_code,
        "OLT": row.olt,
        "Cable route": row.cable_route,
        "Notes": row.notes,
    }


def normalize_rollout_row(data: dict) -> dict:
    return {
        "ID": str(first_value(data, "ID", "id", default="") or ""),
        "Date": str(first_value(data, "Date", "date", default="") or ""),
        "Supervisor Name": str(first_value(data, "Supervisor Name", "supervisor_name", default="") or ""),
        "team leader": str(first_value(data, "team leader", "Team Leader", "team_leader", default="") or ""),
        "Area": str(first_value(data, "Area", "area", default="") or ""),
        "city": str(first_value(data, "city", "City", default="") or ""),
        "Activity": str(first_value(data, "Activity", "activity", default="") or ""),
        "Related to XBOX": str(first_value(data, "Related to XBOX", "related to xbox", "related_to_xbox", default="") or ""),
        "item": str(first_value(data, "item", "Item", default="") or ""),
        "material type": str(first_value(data, "material type", "Material Type", "material_type", default="") or ""),
        "mount type": str(first_value(data, "mount type", "Mount Type", "mount_type", default="") or ""),
        "item serial": str(first_value(data, "item serial", "Item Serial", "item_serial", default="") or ""),
        "planed quantity": safe_float(first_value(data, "planed quantity", "planned quantity", "planned_quantity", default=0)),
        "actual": safe_float(first_value(data, "actual", "Actual", default=0)),
        "stock remaining": safe_float(first_value(data, "stock remaining", "Stock Remaining", "stock_remaining", default=0)),
        "staus": str(first_value(data, "staus", "status", "Status", default="") or ""),
        "laser": str(first_value(data, "laser", "Laser", default="") or ""),
        "acceptance": str(first_value(data, "acceptance", "Acceptance", default="") or ""),
        "scan": str(first_value(data, "scan", "Scan", default="") or ""),
        "labeling": str(first_value(data, "labeling", "Labeling", default="") or ""),
        "entry time": str(first_value(data, "entry time", "Entry Time", "entry_time", default="") or ""),
        "cable code": str(first_value(data, "cable code", "Cable Code", "cable_code", default="") or ""),
        "box code": str(first_value(data, "box code", "Box Code", "box_code", default="") or ""),
        "OLT": str(first_value(data, "OLT", "olt", default="") or ""),
        "Cable route": str(first_value(data, "Cable route", "Cable Route", "cable_route", default="") or ""),
        "Notes": str(first_value(data, "Notes", "notes", default="") or ""),
    }


def first_value(data: dict, *keys: str, default=""):
    for key in keys:
        if key in data and data.get(key) is not None:
            return data.get(key)
    lowered = {str(k).strip().lower(): v for k, v in data.items()}
    for key in keys:
        value = lowered.get(key.strip().lower())
        if value is not None:
            return value
    return default


def safe_float(value) -> float:
    if value is None or value == "":
        return 0
    if isinstance(value, (int, float)):
        return float(value)
    text = str(value).replace(",", "").strip()
    if not text:
        return 0
    try:
        return float(text)
    except ValueError:
        return 0


def rollout_csv_urls() -> list[tuple[str, str]]:
    live_url = (os.getenv("ROLLOUT_DAILY_PROGRESS_LIVE_CSV_URL") or DEFAULT_ROLLOUT_DAILY_PROGRESS_LIVE_CSV_URL).strip()
    published_url = (os.getenv("ROLLOUT_DAILY_PROGRESS_CSV_URL") or DEFAULT_ROLLOUT_DAILY_PROGRESS_CSV_URL).strip()
    urls = []
    # Prefer the live gviz endpoint so a stale Publish-to-web snapshot cannot
    # silently replace the current sheet with an older, shorter export.
    canonical_live_url = DEFAULT_ROLLOUT_DAILY_PROGRESS_LIVE_CSV_URL.strip()
    if canonical_live_url:
        urls.append(("google_live_csv", canonical_live_url))
    if live_url and live_url not in {canonical_live_url, published_url}:
        urls.append(("google_live_csv_configured", live_url))
    if published_url and published_url != live_url:
        urls.append(("google_published_csv", published_url))
    return urls


def add_cache_buster(url: str) -> str:
    parts = urllib.parse.urlsplit(url)
    query = urllib.parse.parse_qsl(parts.query, keep_blank_values=True)
    query = [(key, value) for key, value in query if key != "_"]
    query.append(("_", str(int(time.time() * 1000))))
    return urllib.parse.urlunsplit((parts.scheme, parts.netloc, parts.path, urllib.parse.urlencode(query), parts.fragment))


def read_rollout_daily_progress_url(url: str, force: bool = False) -> list[dict]:
    fetch_url = add_cache_buster(url) if force else url
    request = urllib.request.Request(
        fetch_url,
        headers={
            "User-Agent": "warehouse-rollout-reader/1.0",
            "Cache-Control": "no-cache",
            "Pragma": "no-cache",
        },
    )
    with urllib.request.urlopen(request, timeout=20) as response:
        raw = response.read()
    text = raw.decode("utf-8-sig")
    rows = [normalize_rollout_row(row) for row in csv.DictReader(io.StringIO(text))]
    return [row for row in rows if any(str(value or "").strip() for value in row.values())]


def fetch_rollout_daily_progress_csv(force: bool = False) -> tuple[list[dict], str]:
    global ROLLOUT_CSV_CACHE
    urls = rollout_csv_urls()
    if not urls:
        return [], "none"
    if not force and ROLLOUT_CSV_CACHE and time.monotonic() - ROLLOUT_CSV_CACHE[0] < ROLLOUT_CSV_CACHE_TTL:
        return ROLLOUT_CSV_CACHE[1], ROLLOUT_CSV_CACHE[2]
    for source, url in urls:
        try:
            rows = read_rollout_daily_progress_url(url, force=force)
            if rows:
                ROLLOUT_CSV_CACHE = (time.monotonic(), rows, source)
                return rows, source
        except Exception:
            continue
    if ROLLOUT_CSV_CACHE:
        return ROLLOUT_CSV_CACHE[1], ROLLOUT_CSV_CACHE[2]
    return [], "none"


def stable_rollout_record_id(data: dict) -> str:
    source_id = str(first_value(data, "ID", "id", default="") or "").strip()
    if source_id:
        return source_id
    payload = json.dumps(data, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    digest = hashlib.sha256(payload.encode("utf-8")).hexdigest()[:24]
    return f"RDP-SOURCE-{digest}"


def rollout_norm(value) -> str:
    return re.sub(r"[^a-z0-9]+", "", str(value or "").strip().lower())


def canonical_site_area_name(value: str) -> str:
    text_value = str(value or "").strip()
    key = rollout_norm(text_value)
    if key in {"awladaboshaalah", "awladabushala"}:
        return "Awlad Abushala"
    if key in {"mansoura", "almansoura"}:
        return "Al-Mansoura"
    return text_value


def rollout_area_key(value) -> str:
    key = rollout_norm(value)
    if key in {"awladaboshaalah", "awladabushala"}:
        return "awladabushala"
    if key in {"mansoura", "almansoura"}:
        return "almansoura"
    if key in {"hayalandalusz1", "hayandalusz1", "hayalandaluszone1", "hayandaluszone1"}:
        return "hayalandaluszone1"
    return "hayalandaluszone2" if key in {"hayalandalus", "hayandaluszone2", "hayalandaluszone2"} else key


def rollout_area_label(value) -> str:
    if rollout_area_key(value) == "awladabushala":
        return "Awlad Abushala"
    if rollout_area_key(value) == "almansoura":
        return "Al-Mansoura"
    if rollout_area_key(value) == "hayalandaluszone1":
        return "Hay Al Andalus Z1"
    return "Hay Al Andalus Zone 2" if rollout_area_key(value) == "hayalandaluszone2" else str(value or "").strip()


def rollout_area_query_values(area: str) -> set[str]:
    key = rollout_area_key(area)
    aliases = {
        "almansoura": {"Mansoura", "Al-Mansoura"},
        "awladabushala": {"Awlad Abo Sha'alah", "Awlad Abushala"},
        "hayalandaluszone1": {
            "Hay Al Andalus Z1", "Hay Al Andalus Zone 1", "Hay Andalus Z1", "Hay Andalus Zone 1",
        },
        "hayalandaluszone2": {
            "Hay Al Andalus Z2", "Hay Al Andalus Zone 2", "Hay Andalus Z2", "Hay Andalus Zone 2", "Hay Andalus",
        },
    }
    values = {str(area or "").strip(), rollout_area_label(area)}
    values.update(aliases.get(key, set()))
    return {value.casefold() for value in values if value}


def rollout_xbox_key(value) -> str:
    text_value = str(value or "").upper()
    match = re.search(r"X\s*-?\s*BOX\s*0*(\d+)|X\s*0*(\d+)", text_value)
    if match:
        return f"X{int(match.group(1) or match.group(2))}"
    return re.sub(r"[^A-Z0-9]+", "", text_value)


def rollout_xbox_filter_clause(column, value: str):
    key = rollout_xbox_key(value)
    match = re.fullmatch(r"X(\d+)", key)
    if match:
        number = int(match.group(1))
        number_forms = {str(number), str(number).zfill(2), str(number).zfill(3)}
        prefixes = ("X", "X-", "X ", "XBOX", "XBOX ", "XBOX-", "X-BOX", "X-BOX ", "X-BOX-", "X BOX", "X BOX ", "X BOX-")
        candidates = {f"{prefix}{digits}" for prefix in prefixes for digits in number_forms}
        return func.upper(func.trim(func.coalesce(column, ""))).in_(candidates)
    return func.upper(func.trim(func.coalesce(column, ""))) == str(value or "").strip().upper()


def rollout_code_key(value) -> str:
    text_value = str(value or "").upper().strip()
    text_value = re.sub(r"\bH0+(\d+)", r"H\1", text_value)
    text_value = re.sub(r"\bL0+(\d+)", r"L\1", text_value)
    text_value = re.sub(r"\bS0+(\d+)", r"S\1", text_value)
    text_value = re.sub(r"\bX0+(\d+)", r"X\1", text_value)
    return re.sub(r"[^A-Z0-9]+", "", text_value)


def retired_hay_andalus_z1_box(row: dict) -> bool:
    area_key = rollout_norm(first_value(row, "Area", "area", default=""))
    zone_key = rollout_norm(first_value(row, "Zone", "zone", default=""))
    z1_keys = {"hayalandalusz1", "hayandalusz1", "hayalandaluszone1", "hayandaluszone1"}
    if area_key not in z1_keys and zone_key not in z1_keys:
        return False
    xbox = rollout_xbox_key(first_value(row, "Related to XBOX", "XBOX", "xbox", default=""))
    code = rollout_code_key(first_value(row, "Box code", "box_code", default=""))
    return (
        xbox == "X3" and (code in {f"H8L3S{sequence}" for sequence in range(1, 5)} or code == "H9L2S4")
    ) or (xbox == "X4" and code in {"H2L4S3", "H8L2S4"})


def retired_bera_w_taleem_x1_box(row: dict) -> bool:
    area = rollout_norm(first_value(row, "Area", "area", default=""))
    zone = rollout_norm(first_value(row, "Zone", "zone", default=""))
    if area not in {"berawtaleem", "albera"} and zone not in {"berawtaleem", "albera"}:
        return False
    if rollout_xbox_key(first_value(row, "Related to XBOX", "XBOX", "xbox", default="")) != "X1":
        return False
    code = rollout_code_key(first_value(row, "Box code", "box_code", default=""))
    return code in {"H1L1S4", "H5L1S4"} or code in {f"H5L4S{sequence}" for sequence in range(1, 5)}


def awlad_baeoo_x1_row(row: dict) -> bool:
    area = rollout_norm(first_value(row, "Area", "area", "Zone", "zone", default=""))
    return area in {"awladbaeo", "awladbaeoo", "awladbauo", "awladbaeou"} and rollout_xbox_key(
        first_value(row, "Related to XBOX", "related to xbox", "XBOX", "xbox", default="")
    ) == "X1"


def apply_awlad_baeoo_x1_map_changes(data: dict) -> None:
    deletions = {"H4L1S4", "H6L3S1", "H4L2S4"}
    additions = (("H4-L4-S3", 4, 3, 100), ("H4-L4-S4", 4, 4, 50), ("H4-L3-S3", 3, 3, 80), ("H4-L3-S4", 3, 4, 50))
    removed = [
        row for row in data.get("boxes") or []
        if awlad_baeoo_x1_row(row) and rollout_code_key(first_value(row, "Box code", "box_code", default="")) in deletions
    ]
    if removed:
        data["boxes"] = [row for row in data.get("boxes") or [] if row not in removed]
        for plan in data.get("area_plans") or []:
            if rollout_norm(plan.get("area")) in {"awladbaeo", "awladbaeoo", "awladbauo", "awladbaeou"}:
                plan["targetSubEndBox"] = max(0, int(plan.get("targetSubEndBox") or 0) - len(removed))
                plan["targetCableMeters"] = max(
                    0,
                    safe_float(plan.get("targetCableMeters"))
                    - sum(safe_float(first_value(row, "Cable length m", "cable_length_m", default=0)) for row in removed),
                )

    for code, line, splitter, length in additions:
        existing = next(
            (
                row for row in data.get("boxes") or []
                if awlad_baeoo_x1_row(row)
                and rollout_code_key(first_value(row, "Box code", "box_code", default="")) == rollout_code_key(code)
            ),
            None,
        )
        if existing is not None:
            old_length = safe_float(first_value(existing, "Cable length m", "cable_length_m", default=0))
            existing["Cable length m"] = length
            existing["Material type"] = f"Single-Core Distribution Cable_{length}m"
            for plan in data.get("area_plans") or []:
                if rollout_norm(plan.get("area")) in {"awladbaeo", "awladbaeoo", "awladbauo", "awladbaeou"}:
                    plan["targetCableMeters"] = max(0, safe_float(plan.get("targetCableMeters")) + length - old_length)
            continue

        data.setdefault("boxes", []).append(
            {
                "Area": "Awlad Baeoo",
                "Zone": "Awlad Baeoo",
                "City": "Misurata",
                "Related to XBOX": "X1",
                "XBOX": "X-BOX01",
                "Part": "x1-part01",
                "Hub": "H4",
                "Line": line,
                "Splitter": splitter,
                "Box code": code,
                "Box type": "SUB BOX",
                "Real length m": "",
                "Cable length m": length,
                "Material type": f"Single-Core Distribution Cable_{length}m",
                "dB": "",
            }
        )
        for plan in data.get("area_plans") or []:
            if rollout_norm(plan.get("area")) in {"awladbaeo", "awladbaeoo", "awladbauo", "awladbaeou"}:
                plan["targetSubEndBox"] = int(plan.get("targetSubEndBox") or 0) + 1
                plan["targetCableMeters"] = safe_float(plan.get("targetCableMeters")) + length


def add_hay_andalus_z1_x4_box(data: dict) -> None:
    code, hub, splitter, length = "H8-L1-S3", 8, 3, 80
    z1_keys = {"hayalandalusz1", "hayandalusz1", "hayalandaluszone1", "hayandaluszone1"}
    exists = any(
        rollout_norm(first_value(row, "Area", "area", default="")) in z1_keys
        or rollout_norm(first_value(row, "Zone", "zone", default="")) in z1_keys
        for row in data.get("boxes") or []
        if rollout_xbox_key(first_value(row, "Related to XBOX", "XBOX", default="")) == "X4"
        and rollout_code_key(first_value(row, "Box code", default="")) == rollout_code_key(code)
    )
    if exists:
        return
    data.setdefault("boxes", []).append(
        {
            "Area": "Hay Al Andalus Z1",
            "Zone": "Hay Andalus ZONE 1",
            "City": "Tripoli",
            "Related to XBOX": "X4",
            "XBOX": "X-BOX4",
            "Part": "x4-part01",
            "Hub": f"H{hub}",
            "Line": 1,
            "Splitter": splitter,
            "Box code": code,
            "Box type": "SUB BOX",
            "Real length m": "",
            "Cable length m": length,
            "Material type": f"Single-Core Distribution Cable_{length}m",
            "dB": "",
        }
    )
    for plan in data.get("area_plans") or []:
        if rollout_norm(plan.get("area")) in z1_keys:
            plan["targetSubEndBox"] = int(plan.get("targetSubEndBox") or 0) + 1
            plan["targetCableMeters"] = safe_float(plan.get("targetCableMeters")) + length


def add_bera_w_taleem_x2_boxes(data: dict) -> None:
    additions = (("H4-L1-S3", 4, 3, 80), ("H2-L1-S3", 2, 3, 100), ("H8-L1-S4", 8, 4, 80))
    existing = {
        (
            rollout_area_key(first_value(row, "Zone", "Area", default="")),
            rollout_xbox_key(first_value(row, "Related to XBOX", "XBOX", default="")),
            rollout_code_key(first_value(row, "Box code", default="")),
        )
        for row in data.get("boxes") or []
    }
    area_key = rollout_area_key("Bera W Taleem")
    for code, hub, splitter, length in additions:
        key = (area_key, "X2", rollout_code_key(code))
        current = next(
            (
                row for row in data.get("boxes") or []
                if (
                    rollout_area_key(first_value(row, "Zone", "Area", default="")),
                    rollout_xbox_key(first_value(row, "Related to XBOX", "XBOX", default="")),
                    rollout_code_key(first_value(row, "Box code", default="")),
                ) == key
            ),
            None,
        )
        if current is not None:
            old_length = safe_float(first_value(current, "Cable length m", "cable_length_m", default=0))
            current["Cable length m"] = length
            current["Material type"] = f"Single-Core Distribution Cable_{length}m"
            for plan in data.get("area_plans") or []:
                if rollout_area_key(plan.get("area")) == area_key:
                    plan["targetCableMeters"] = max(0, safe_float(plan.get("targetCableMeters")) + length - old_length)
            continue
        data.setdefault("boxes", []).append(
            {
                "Area": "Bera W Taleem",
                "Zone": "Bera W Taleem",
                "City": "Misurata",
                "Related to XBOX": "X2",
                "XBOX": "X-BOX02",
                "Part": "Part01",
                "Hub": f"H{hub}",
                "Line": 1,
                "Splitter": splitter,
                "Box code": code,
                "Box type": "SUB BOX",
                "Real length m": "",
                "Cable length m": length,
                "Material type": f"Single-Core Distribution Cable_{length}m",
                "dB": "",
            }
        )
        for plan in data.get("area_plans") or []:
            if rollout_area_key(plan.get("area")) == area_key:
                plan["targetSubEndBox"] = int(plan.get("targetSubEndBox") or 0) + 1
                plan["targetCableMeters"] = safe_float(plan.get("targetCableMeters")) + length
        existing.add(key)


def add_bera_w_taleem_x2_qlc_routes(data: dict) -> None:
    additions = (
        ("X2-H1", "X2", "H1", 300),
        ("X2-H3", "X2", "H3", 300),
        ("X2-H5", "X2", "H5", 500),
        ("X2-H7", "X2", "H7", 500),
        ("X2-H9", "X2", "H9", 500),
    )
    routes = data.setdefault("routes", [])
    area_key = rollout_area_key("Bera W Taleem")
    for code, source, target, length in additions:
        current = next((
            row for row in routes
            if rollout_area_key(first_value(row, "Area", "Zone", default="")) == area_key
            and rollout_xbox_key(first_value(row, "Related to XBOX", "XBOX", default="")) == "X2"
            and rollout_code_key(first_value(row, "Route code", "Cable code", default="")) == rollout_code_key(code)
        ), None)
        old_length = safe_float(first_value(current, "Cable length m", "cable_length_m", default=0)) if current else 0
        route = {
            "Area": "Bera W Taleem",
            "Zone": "Bera W Taleem",
            "City": "Misurata",
            "Related to XBOX": "X2",
            "XBOX": "X-BOX02",
            "Part": "Part01",
            "Route code": code,
            "Route from": source,
            "Route to": target,
            "Cable length m": length,
            "Material type": f"4-coreCable_{length}m",
        }
        if current is None:
            route["Real length m"] = ""
            routes.append(route)
        else:
            current.update(route)
        difference = length - old_length
        for plan in data.get("area_plans") or []:
            if rollout_area_key(plan.get("area")) == area_key and difference:
                plan["targetCableMeters"] = max(0, safe_float(plan.get("targetCableMeters")) + difference)


def add_bera_w_taleem_x1_box(data: dict) -> None:
    additions = (("H5-L3-S4", 5, 3, 4, 50), ("H5-L2-S4", 5, 2, 4, 80), ("H2-L3-S4", 2, 3, 4, 80))
    for code, hub, line, splitter, length in additions:
        existing = next((
            row for row in data.get("boxes") or []
            if rollout_norm(first_value(row, "Zone", "Area", default="")) in {"berawtaleem", "albera"}
            and rollout_xbox_key(first_value(row, "Related to XBOX", "XBOX", default="")) == "X1"
            and rollout_code_key(first_value(row, "Box code", default="")) == rollout_code_key(code)
        ), None)
        if existing is not None:
            old_length = safe_float(first_value(existing, "Cable length m", "cable_length_m", default=0))
            existing["Cable length m"] = length
            existing["Material type"] = f"Single-Core Distribution Cable_{length}m"
            for plan in data.get("area_plans") or []:
                if rollout_area_key(plan.get("area")) == rollout_area_key("Bera W Taleem"):
                    plan["targetCableMeters"] = max(0, safe_float(plan.get("targetCableMeters")) + length - old_length)
            continue

        data.setdefault("boxes", []).append(
            {
                "Area": "Bera W Taleem",
                "Zone": "Bera W Taleem",
                "City": "Misurata",
                "Related to XBOX": "X1",
                "XBOX": "X-BOX01",
                "Part": "x1-part01",
                "Hub": f"H{hub}",
                "Line": line,
                "Splitter": splitter,
                "Box code": code,
                "Box type": "SUB BOX",
                "Real length m": "",
                "Cable length m": length,
                "Material type": f"Single-Core Distribution Cable_{length}m",
                "dB": "",
            }
        )
        for plan in data.get("area_plans") or []:
            if rollout_area_key(plan.get("area")) == rollout_area_key("Bera W Taleem"):
                plan["targetSubEndBox"] = int(plan.get("targetSubEndBox") or 0) + 1
                plan["targetCableMeters"] = safe_float(plan.get("targetCableMeters")) + length


def rollout_entry_mode(data: dict) -> str:
    text_value = " ".join(
        str(first_value(data, "code_type", "type", "item", "Item", "material type", "Material Type", "material_type", default="") or "")
        for _ in [0]
    )
    norm = rollout_norm(text_value)
    if "accessor" in norm or "pigtail" in norm:
        return "accessory"
    if "cable" in norm:
        return "cable"
    if any(token in norm for token in ["box", "xbox", "hub", "sub", "end"]):
        return "box"
    if str(first_value(data, "cable code", "Cable Code", "cable_code", default="") or "").strip():
        return "cable"
    if str(first_value(data, "box code", "Box Code", "box_code", default="") or "").strip():
        return "box"
    return ""


def rollout_box_type_mismatch_message(expected_box: str, selected_material: str) -> str:
    expected = rollout_norm(expected_box)
    selected = rollout_norm(selected_material)
    for token, label in (("end", "END BOX"), ("sub", "SUB BOX"), ("hub", "HUB BOX")):
        if token in expected:
            return "" if token in selected else f"Map reference is {label}, selected material is different"
    return ""


def load_fiber_map_reference(db: Session | None = None, program: str = DEFAULT_PROGRAM) -> dict:
    data: dict = {"boxes": [], "routes": [], "area_plans": [], "schematics": []}
    try:
        with open(FIBER_MAP_REFERENCE_PATH, "r", encoding="utf-8") as handle:
            source = json.load(handle)
            if isinstance(source, dict):
                data["boxes"] = list(source.get("boxes") or [])
                data["routes"] = list(source.get("routes") or [])
    except FileNotFoundError:
        logger.warning("Fiber map reference not found: %s", FIBER_MAP_REFERENCE_PATH)
    except Exception:
        logger.exception("Could not read fiber map reference")
    saved_areas = []
    managed_area_keys: set[str] = set()
    if db is not None:
        saved_areas = db.query(FiberMapArea).filter(FiberMapArea.program == normalize_program(program)).all()
        managed_area_keys = {fiber_map_manager_area_key(row.area) for row in saved_areas}
    data["boxes"] = [
        row for row in data["boxes"]
        if fiber_map_manager_area_key(first_value(row, "Area", "Zone", default="")) not in managed_area_keys
        and not retired_hay_andalus_z1_box(row) and not retired_bera_w_taleem_x1_box(row)
    ]
    data["routes"] = [
        row for row in data["routes"]
        if fiber_map_manager_area_key(first_value(row, "Area", "Zone", default="")) not in managed_area_keys
    ]
    if db is None:
        add_hay_andalus_z1_x4_box(data)
        add_bera_w_taleem_x1_box(data)
        add_bera_w_taleem_x2_boxes(data)
        add_bera_w_taleem_x2_qlc_routes(data)
        apply_awlad_baeoo_x1_map_changes(data)
        return data
    for saved_area in saved_areas:
        try:
            payload = json.loads(saved_area.design_data or "{}")
        except (TypeError, ValueError):
            logger.warning("Ignoring unreadable saved fiber map for %s", saved_area.area)
            continue
        boxes = list(payload.get("boxes") or [])
        data["boxes"].extend(boxes)
        data["routes"].extend(payload.get("routes") or [])
        data["area_plans"].append(
            {
                "city": saved_area.city,
                "area": saved_area.area,
                "start": saved_area.start_date,
                "end": saved_area.end_date,
                "targetSubEndBox": len(boxes),
                "targetHubBox": len({(rollout_xbox_key(row.get("Related to XBOX")), str(row.get("Hub") or "").strip()) for row in boxes if row.get("Hub")}),
                "targetXbox": len({rollout_xbox_key(row.get("Related to XBOX")) for row in boxes if row.get("Related to XBOX")}),
                "targetCableMeters": sum(safe_float(row.get("Cable length m")) for row in boxes)
                + sum(safe_float(row.get("Cable length m")) for row in payload.get("routes") or []),
                "targetUsers": saved_area.target_users,
                "dynamic": True,
            }
        )
    data["schematics"] = [
        {"area": row.area, "xbox": row.xbox, "sheet_name": row.sheet_name}
        for row in db.query(FiberMapSchematic)
        .filter(FiberMapSchematic.program == normalize_program(program))
        .order_by(FiberMapSchematic.area, FiberMapSchematic.xbox, FiberMapSchematic.sheet_name)
        .all()
    ]
    if fiber_map_manager_area_key("Hay Al Andalus Z1") not in managed_area_keys:
        add_hay_andalus_z1_x4_box(data)
    if fiber_map_manager_area_key("Bera W Taleem") not in managed_area_keys:
        add_bera_w_taleem_x1_box(data)
        add_bera_w_taleem_x2_boxes(data)
    add_bera_w_taleem_x2_qlc_routes(data)
    if fiber_map_manager_area_key("Awlad Baeoo") not in managed_area_keys:
        apply_awlad_baeoo_x1_map_changes(data)
    return data


MR_MAP_ALLOWANCE_DESIGN_CACHE: dict[str, tuple[int, dict[str, dict]]] = {}
MR_MAP_COMMITTED_STATUSES = ("pending_approval", "approved", "signed", "issued")


def mr_map_material_key(*values) -> str:
    for value in values:
        key = canonical_material_key(str(value or ""))
        if key in {"subbox", "endbox", "hubbox", "xbox"} or key.startswith(("distributioncable", "4corecable")):
            return key
    return ""


def mr_map_area_key(value: str) -> str:
    return normalize_usage_key(canonical_rollout_usage_area(value))


def mr_map_design_summary(reference: dict) -> dict[str, dict]:
    areas: dict[str, dict] = {}

    def area_bucket(raw_area: str) -> dict:
        key = mr_map_area_key(raw_area)
        return areas.setdefault(key, {
            "area": canonical_rollout_usage_area(raw_area),
            "limits": {},
            "incomplete_box_rows": 0,
            "incomplete_cable_rows": 0,
            "_xbox_keys": set(),
            "_hub_keys": set(),
        })

    def add_limit(bucket: dict, key: str) -> None:
        if key:
            bucket["limits"][key] = bucket["limits"].get(key, 0) + 1

    for row in reference.get("boxes") or []:
        raw_area = first_value(row, "Area", "Zone", default="")
        if not raw_area:
            continue
        bucket = area_bucket(str(raw_area))
        box_key = mr_map_material_key(first_value(row, "Box type", "box_type", default=""))
        if box_key in {"subbox", "endbox", "hubbox", "xbox"}:
            add_limit(bucket, box_key)
        else:
            bucket["incomplete_box_rows"] += 1

        xbox_key = normalize_usage_key(str(first_value(row, "Related to XBOX", "XBOX", default="") or ""))
        hub_key = normalize_usage_key(str(first_value(row, "Hub", default="") or ""))
        if xbox_key:
            bucket["_xbox_keys"].add(xbox_key)
        if xbox_key and hub_key:
            bucket["_hub_keys"].add((xbox_key, hub_key))

        cable_key = mr_map_material_key(first_value(row, "Material type", "material_type", default=""))
        if cable_key.startswith("distributioncable") or cable_key.startswith("4corecable"):
            add_limit(bucket, cable_key)
        else:
            bucket["incomplete_cable_rows"] += 1
    for bucket in areas.values():
        if bucket["_xbox_keys"]:
            bucket["limits"]["xbox"] = len(bucket["_xbox_keys"])
        if bucket["_hub_keys"]:
            bucket["limits"]["hubbox"] = len(bucket["_hub_keys"])
        bucket.pop("_xbox_keys")
        bucket.pop("_hub_keys")

    for row in reference.get("routes") or []:
        raw_area = first_value(row, "Area", "Zone", default="")
        if not raw_area:
            continue
        bucket = area_bucket(str(raw_area))
        cable_key = mr_map_material_key(first_value(row, "Material type", "material_type", default=""))
        if cable_key.startswith("distributioncable") or cable_key.startswith("4corecable"):
            add_limit(bucket, cable_key)
        else:
            bucket["incomplete_cable_rows"] += 1
    return areas


def mr_map_design_for_program(db: Session, program: str) -> dict[str, dict]:
    program_key = normalize_program(program)
    revision = int(fiber_map_global_version(db) or 0)
    cached = MR_MAP_ALLOWANCE_DESIGN_CACHE.get(program_key)
    if cached and cached[0] == revision:
        return cached[1]
    design = mr_map_design_summary(load_fiber_map_reference(db, program_key))
    MR_MAP_ALLOWANCE_DESIGN_CACHE[program_key] = (revision, design)
    return design


def mr_map_area_filter(area: str, model) -> object:
    aliases = rollout_area_query_values(area)
    area_aliases = {
        "berawtaleem": {"Bera W Taleem", "Albera"},
        "haydemascus": {"Hay Demascus", "Hay Demashq", "Hay Damascus"},
        "maqawba": {"Maqawba", "Magawba"},
        "hayalandalusz3": {"Hay Al Andalus Z3", "Hay Al Andalus Zone 3"},
    }
    aliases.update(area_aliases.get(mr_map_area_key(area), set()))
    values = sorted({value.lower() for value in aliases if value})
    site_value = func.lower(func.trim(model.site_id))
    address_value = func.lower(func.trim(model.site_address))
    return or_(
        site_value.in_(values),
        address_value.in_(values),
    )


def mr_map_active_site_ids(db: Session, program: str, area: str) -> set[int]:
    area_key = mr_map_area_key(area)
    sites = db.query(Site.id, Site.name).filter(
        Site.program == normalize_program(program), Site.site_inventory_enabled.is_(True)
    ).all()
    site_ids = {
        int(site_id) for site_id, name in sites
        if mr_map_area_key(str(name or "")) == area_key
    }
    alias_rows = (
        db.query(SiteAlias.site_id, SiteAlias.display_alias)
        .join(Site, Site.id == SiteAlias.site_id)
        .filter(
            SiteAlias.program == normalize_program(program),
            Site.program == normalize_program(program),
            Site.site_inventory_enabled.is_(True),
        )
        .all()
    )
    site_ids.update(
        int(site_id) for site_id, alias in alias_rows
        if mr_map_area_key(str(alias or "")) == area_key
    )
    return site_ids


def mr_map_allowance_summary(db: Session, requisition: MaterialRequisition, program: str) -> dict:
    area = canonical_rollout_usage_area(requisition.site_id or requisition.site_address)
    area_key = mr_map_area_key(area)
    design = mr_map_design_for_program(db, program).get(area_key)
    if not design or not design["limits"]:
        return {"available": False, "area": area, "items": [], "reason": "No map material allowance is available for this area."}

    current_by_key: dict[str, dict] = {}
    for item in requisition.items or []:
        product = item.product
        uom = str(item.uom or (product.unit if product else "PCS") or "PCS").strip()
        key = mr_map_material_key(
            product.name if product else "",
            product.sku if product else "",
            product.part_number if product else "",
            item.model,
            item.part_nbr,
            item.description,
        )
        uom_key = normalize_usage_key(uom)
        identity = f"{key}|{uom_key}" if key else f"unmapped:{item.product_id or item.part_nbr or item.model or item.line_no}|{uom_key}"
        current = current_by_key.setdefault(identity, {
            "material_key": key,
            "sku": product.sku if product else (item.model or item.part_nbr or ""),
            "material": product_display_name(product) if product else (item.description or item.model or "Unmapped item"),
            "uom": uom,
            "uom_key": uom_key,
            "request_qty": 0.0,
        })
        current["request_qty"] += safe_float(item.quantity)

    tracked_keys = {
        item["material_key"] for item in current_by_key.values()
        if item["material_key"] and item["material_key"] in design["limits"]
    }
    product_key_by_id: dict[int, str] = {}
    product_uom_by_id: dict[int, str] = {}
    if tracked_keys:
        product_rows = db.query(Product.id, Product.name, Product.sku, Product.part_number, Product.unit).filter(
            Product.program == normalize_program(program)
        ).all()
        for product_id, name, sku, part_number, unit in product_rows:
            key = mr_map_material_key(name, sku, part_number)
            if key in tracked_keys:
                product_key_by_id[int(product_id)] = key
                product_uom_by_id[int(product_id)] = normalize_usage_key(unit or "PCS")
    relevant_product_ids = set(product_key_by_id)

    prior_by_key: dict[str, float] = {}
    if relevant_product_ids:
        prior_rows = (
            db.query(
                MaterialRequisitionItem.product_id,
                MaterialRequisitionItem.uom,
                func.sum(MaterialRequisitionItem.quantity),
            )
            .join(MaterialRequisition, MaterialRequisition.id == MaterialRequisitionItem.requisition_id)
            .filter(
                MaterialRequisition.program == normalize_program(program),
                MaterialRequisition.status.in_(MR_MAP_COMMITTED_STATUSES),
                MaterialRequisition.id != requisition.id,
                MaterialRequisitionItem.product_id.in_(relevant_product_ids),
                mr_map_area_filter(area, MaterialRequisition),
            )
            .group_by(MaterialRequisitionItem.product_id, MaterialRequisitionItem.uom)
            .all()
        )
        for product_id, uom, quantity in prior_rows:
            product_id = int(product_id or 0)
            key = product_key_by_id.get(product_id, "")
            if key:
                uom_key = normalize_usage_key(uom or product_uom_by_id.get(product_id) or "PCS")
                identity = f"{key}|{uom_key}"
                prior_by_key[identity] = prior_by_key.get(identity, 0.0) + safe_float(quantity)

        return_rows = (
            db.query(
                MaterialReturnItem.product_id,
                MaterialReturnItem.uom,
                func.sum(MaterialReturnItem.quantity),
            )
            .join(MaterialReturn, MaterialReturn.id == MaterialReturnItem.return_id)
            .filter(
                MaterialReturn.program == normalize_program(program),
                MaterialReturn.status == "confirmed",
                MaterialReturnItem.product_id.in_(relevant_product_ids),
                mr_map_area_filter(area, MaterialReturn),
            )
            .group_by(MaterialReturnItem.product_id, MaterialReturnItem.uom)
            .all()
        )
        returned_by_key: dict[str, float] = {}
        for product_id, uom, quantity in return_rows:
            product_id = int(product_id or 0)
            key = product_key_by_id.get(product_id, "")
            if key:
                uom_key = normalize_usage_key(uom or product_uom_by_id.get(product_id) or "PCS")
                identity = f"{key}|{uom_key}"
                returned_by_key[identity] = returned_by_key.get(identity, 0.0) + safe_float(quantity)
    else:
        returned_by_key = {}

    transfer_by_key: dict[str, float] = {}
    transfer_scope_warning = False
    if relevant_product_ids:
        site_ids = mr_map_active_site_ids(db, program, area)
        if len(site_ids) == 1:
            transfer_rows = (
                db.query(
                    SiteMaterialMovement.product_id,
                    SiteMaterialMovement.uom,
                    func.sum(SiteMaterialMovement.quantity_delta),
                )
                .filter(
                    SiteMaterialMovement.program == normalize_program(program),
                    SiteMaterialMovement.site_id.in_(site_ids),
                    SiteMaterialMovement.product_id.in_(relevant_product_ids),
                    SiteMaterialMovement.status == "approved",
                    SiteMaterialMovement.event_type.in_(SITE_TRANSFER_USAGE_EVENTS),
                )
                .group_by(SiteMaterialMovement.product_id, SiteMaterialMovement.uom)
                .all()
            )
            for product_id, uom, quantity in transfer_rows:
                key = product_key_by_id.get(int(product_id or 0), "")
                if key in tracked_keys:
                    uom_key = normalize_usage_key(uom or product_uom_by_id.get(int(product_id or 0)) or "PCS")
                    identity = f"{key}|{uom_key}"
                    transfer_by_key[identity] = transfer_by_key.get(identity, 0.0) + safe_float(quantity)
        elif len(site_ids) > 1:
            transfer_scope_warning = True

    items = []
    for current in current_by_key.values():
        key = current["material_key"]
        identity = f"{key}|{current['uom_key']}" if key else ""
        map_limit = design["limits"].get(key) if key else None
        if map_limit is None:
            items.append({
                **current,
                "map_limit": None,
                "prior_mr_qty": 0.0,
                "confirmed_return_qty": 0.0,
                "transfer_net_qty": 0.0,
                "projected_qty": None,
                "remaining_qty": None,
                "status": "not_tracked",
            })
            continue
        prior_mr = prior_by_key.get(identity, 0.0)
        returned = returned_by_key.get(identity, 0.0)
        transfer_net = transfer_by_key.get(identity, 0.0)
        projected = prior_mr - returned + transfer_net + current["request_qty"]
        remaining = map_limit - projected
        is_cable = key.startswith(("distributioncable", "4corecable"))
        is_box = key in {"subbox", "endbox", "hubbox", "xbox"}
        if (
            current["uom_key"] != "pcs"
            or (is_cable and design["incomplete_cable_rows"])
            or (is_box and design["incomplete_box_rows"])
        ):
            status = "map_check"
        else:
            status = "exceeds" if remaining < -0.000001 else "within"
        items.append({
            **current,
            "map_limit": map_limit,
            "prior_mr_qty": prior_mr,
            "confirmed_return_qty": returned,
            "transfer_net_qty": transfer_net,
            "projected_qty": projected,
            "remaining_qty": remaining,
            "status": status,
        })
    items.sort(key=lambda item: (item["status"] == "within", item["status"], item["material"].lower()))
    return {
        "available": True,
        "area": area,
        "incomplete_box_rows": design["incomplete_box_rows"],
        "incomplete_cable_rows": design["incomplete_cable_rows"],
        "transfer_scope_warning": transfer_scope_warning,
        "items": items,
    }


def rollout_code_reference_rows(db: Session | None = None, program: str = DEFAULT_PROGRAM) -> list[dict]:
    program_key = normalize_program(program)
    map_revision = 0
    if db is not None:
        map_revision = int(
            db.query(func.max(AuditLog.id))
            .filter(AuditLog.action.in_(("fiber_map_add_sub_end_cable", "fiber_map_delete_sub_end_cable")))
            .scalar()
            or 0
        )
    cached = ROLLOUT_CODE_REFERENCE_CACHE.get(program_key)
    if cached and cached[2] == map_revision and time.monotonic() - cached[0] < ROLLOUT_CODE_REFERENCE_CACHE_TTL:
        return cached[1]

    ref = load_fiber_map_reference(db, program_key)
    rows: list[dict] = []
    seen: set[tuple[str, str, str, str]] = set()
    x9_route_code_renames = {
        "H1H2": "X9-H2",
        "X9H3": "H2-H3",
        "H3H4": "X9-H4",
        "H9H10": "X9-H10",
        "X9H11": "H10-H11",
    }

    def add(row: dict, code: str, code_type: str, source: str, material_override: str = ""):
        if not code:
            return
        area = rollout_area_label(first_value(row, "Zone", "zone", "Area", "area", default=""))
        city = str(first_value(row, "City", "city", default="") or "").strip()
        xbox = str(first_value(row, "Related to XBOX", "related to xbox", "XBOX", "xbox", default="") or "").strip()
        key = (rollout_area_key(area), rollout_xbox_key(xbox), rollout_code_key(code), code_type)
        if key in seen:
            return
        seen.add(key)
        box_type = str(first_value(row, "Box type", "box type", default="") or "").strip()
        material = normalize_rollout_cable_material_type(
            material_override or first_value(row, "Material type", "material type", "Item", "item", default="")
        )
        rows.append(
            {
                "city": city,
                "area": area,
                "xbox": rollout_xbox_key(xbox) or xbox,
                "xbox_label": xbox,
                "code": str(code).strip(),
                "type": code_type,
                "source": source,
                "material_type": material,
                "box_type": box_type,
                "cable_length_m": safe_float(first_value(row, "Cable length m", "Real length m", "Used length m", default=0)),
                "cable_route": str(first_value(row, "Cable route", "Route", "Route type", default="") or "").strip(),
            }
        )

    for row in ref.get("boxes") or []:
        code = str(first_value(row, "Box code", "box code", default="") or "").strip()
        add(row, code, "box", "box", str(first_value(row, "Box type", "box type", default="") or "").strip())
        add(row, code, "cable", "drop")
        # An XBOX is the root node for its map rows and has no dedicated box
        # row. Add it explicitly so teams can record its installation.
        xbox_code = str(first_value(row, "Related to XBOX", "related to xbox", "XBOX", "xbox", default="") or "").strip()
        if xbox_code:
            xbox_row = {**row, "Box type": "XBOX", "Material type": "XBOX"}
            add(xbox_row, xbox_code, "box", "xbox", "XBOX")
        # Hubs are the parent node of the SUB/END box rows in the map data;
        # they do not have their own Box code row. Expose one HubBox code for
        # each area/XBOX so it can be selected during field entry.
        hub_code = str(first_value(row, "Hub", "hub", default="") or "").strip()
        if hub_code:
            hub_row = {**row, "Box type": "HUB BOX", "Material type": "HubBox"}
            add(hub_row, hub_code, "box", "hub", "HubBox")
    for row in ref.get("routes") or []:
        code = str(first_value(row, "Route code", "route code", "Cable code", "cable code", default="") or "").strip()
        if rollout_area_key(first_value(row, "Zone", "zone", "Area", "area", default="")) == "hayalandaluszone3" and rollout_xbox_key(first_value(row, "Related to XBOX", "related to xbox", "XBOX", "xbox", default="")) == "X9":
            code = x9_route_code_renames.get(rollout_code_key(code), code)
        add(row, code, "cable", "route")
    # Keep map-only additions available to Field Entry validation until the
    # published fiber-map reference is regenerated.
    add(
        {
            "City": "Tripoli",
            "Area": "Hay Al Andalus Zone 3",
            "Zone": "Hay Al Andalus Zone 3",
            "Related to XBOX": "X9",
            "XBOX": "X-BOX09",
            "Box type": "END BOX",
            "Material type": "Single-Core Distribution Cable_50m",
            "Cable length m": 50,
        },
        "H3-L1-S4",
        "box",
        "map_override",
        "END BOX",
    )
    add(
        {
            "City": "Tripoli",
            "Area": "Hay Al Andalus Zone 3",
            "Zone": "Hay Al Andalus Zone 3",
            "Related to XBOX": "X9",
            "XBOX": "X-BOX09",
            "Material type": "Single-Core Distribution Cable_50m",
            "Cable length m": 50,
        },
        "H3-L1-S4",
        "cable",
        "map_override",
    )
    add(
        {
            "City": "Tripoli",
            "Area": "Hay Al Andalus Zone 3",
            "Zone": "Hay Al Andalus Zone 3",
            "Related to XBOX": "X9",
            "XBOX": "X-BOX09",
            "Box type": "END BOX",
            "Material type": "Single-Core Distribution Cable_100m",
            "Cable length m": 100,
        },
        "H4-L1-S3",
        "box",
        "map_override",
        "END BOX",
    )
    add(
        {
            "City": "Tripoli",
            "Area": "Hay Al Andalus Zone 3",
            "Zone": "Hay Al Andalus Zone 3",
            "Related to XBOX": "X9",
            "XBOX": "X-BOX09",
            "Material type": "Single-Core Distribution Cable_100m",
            "Cable length m": 100,
        },
        "H4-L1-S3",
        "cable",
        "map_override",
    )
    for code, length in (("H5-L1-S4", 50), ("H5-L3-S3", 50), ("H6-L2-S4", 100)):
        override = {
            "City": "Tripoli",
            "Area": "Hay Al Andalus Zone 3",
            "Zone": "Hay Al Andalus Zone 3",
            "Related to XBOX": "X9",
            "XBOX": "X-BOX09",
            "Box type": "END BOX",
            "Material type": f"Single-Core Distribution Cable_{length}m",
            "Cable length m": length,
        }
        add(override, code, "box", "map_override", "END BOX")
        add(override, code, "cable", "map_override")
    removed_x9_codes = {"H1-L3-S3", "H1-L3-S4", "H2-L1-S4", "H4-L2-S4", "H5-L4-S2", "H5-L4-S3", "H8-L2-S1", "H8-L2-S2", "H8-L2-S3", "H8-L2-S4"}
    rows = [
        row
        for row in rows
        if not (
            rollout_area_key(row.get("area")) == "hayalandaluszone3"
            and rollout_xbox_key(row.get("xbox")) == "X9"
            and rollout_code_key(row.get("code")) in {rollout_code_key(code) for code in removed_x9_codes}
        )
    ]
    ROLLOUT_CODE_REFERENCE_CACHE[program_key] = (time.monotonic(), rows, map_revision)
    return rows


def rollout_dashboard_summary_metric_rows(rows: list[dict], db: Session | None = None, program: str = DEFAULT_PROGRAM) -> list[dict]:
    """Keep Maqawba dashboard totals aligned with the active fiber-map design."""
    if not any(rollout_area_key(first_value(row, "Area", "area", default="")) == "maqawba" for row in rows):
        return rows

    refs = rollout_code_reference_rows(db, program)
    ref_sets = {
        "box": set(),
        "hub": set(),
        "xbox": set(),
        "drop_cable": set(),
        "route_cable": set(),
    }
    for ref in refs:
        if rollout_area_key(ref.get("area")) != "maqawba":
            continue
        xbox = rollout_xbox_key(ref.get("xbox"))
        code = rollout_code_key(ref.get("code"))
        if not xbox or not code:
            continue
        key = (xbox, code)
        source = rollout_norm(ref.get("source"))
        code_type = rollout_norm(ref.get("type"))
        if code_type == "box" and source == "hub":
            ref_sets["hub"].add(key)
        elif code_type == "box" and source == "xbox":
            ref_sets["xbox"].add(key)
        elif code_type == "box":
            ref_sets["box"].add(key)
        elif code_type == "cable" and source == "route":
            ref_sets["route_cable"].add(key)
        elif code_type == "cable":
            ref_sets["drop_cable"].add(key)

    def keep(row: dict) -> bool:
        if rollout_area_key(first_value(row, "Area", "area", default="")) != "maqawba":
            return True
        material = rollout_norm(f"{first_value(row, 'item', default='')} {first_value(row, 'material type', default='')}")
        xbox = rollout_xbox_key(first_value(row, "Related to XBOX", "related_to_xbox", "XBOX", "xbox", default=""))
        box_code = rollout_code_key(first_value(row, "box code", "box_code", default=""))
        cable_code = rollout_code_key(first_value(row, "cable code", "cable_code", default=""))
        if "hubbox" in material:
            return (xbox, box_code) in ref_sets["hub"]
        if "xbox" in material:
            return (xbox, box_code) in ref_sets["xbox"] and box_code == rollout_code_key(xbox)
        if "subbox" in material or "endbox" in material:
            return (xbox, box_code) in ref_sets["box"]
        if "singlecoredistributioncable" in material or "distributioncable" in material:
            return (xbox, cable_code) in ref_sets["drop_cable"]
        if "4corecable" in material:
            return (xbox, cable_code) in ref_sets["route_cable"]
        return True

    return [row for row in rows if keep(row)]


def rollout_reference_matches(area: str, xbox: str, code: str, code_type: str, db: Session | None = None, program: str = DEFAULT_PROGRAM) -> list[dict]:
    area_key = rollout_area_key(area)
    xbox_key = rollout_xbox_key(xbox)
    code_key = rollout_code_key(code)
    return [
        row
        for row in rollout_code_reference_rows(db, program)
        if row["type"] == code_type
        and rollout_area_key(row.get("area")) == area_key
        and rollout_xbox_key(row.get("xbox")) == xbox_key
        and rollout_code_key(row.get("code")) == code_key
    ]


def area_builder_header_key(value) -> str:
    return re.sub(r"[^a-z0-9]+", "", str(value or "").strip().lower())


def area_builder_sheet_rows(workbook, sheet_name: str, required_headers: set[str]) -> list[dict]:
    if sheet_name not in workbook.sheetnames:
        raise HTTPException(status_code=400, detail=f"Workbook is missing the '{sheet_name}' sheet")
    sheet = workbook[sheet_name]
    header_row = None
    header_map: dict[str, int] = {}
    for index, row in enumerate(sheet.iter_rows(values_only=True), start=1):
        candidate = {area_builder_header_key(value): column for column, value in enumerate(row) if area_builder_header_key(value)}
        for source, target in (
            ("subendbox", "subbox"),
            ("subend", "subbox"),
            ("subendboxes", "totalboxes"),
            ("actualm", "actuallengthm"),
            ("preconm", "preconlengthm"),
            ("lines", "distributionlines"),
            ("type", "splitter"),
        ):
            if source in candidate and target not in candidate:
                candidate[target] = candidate[source]
        if required_headers.issubset(candidate):
            header_row = index
            header_map = candidate
            break
        if index >= 25:
            break
    if header_row is None:
        raise HTTPException(status_code=400, detail=f"Could not find the required columns in '{sheet_name}'")

    rows: list[dict] = []
    summary_section = False
    for values in sheet.iter_rows(min_row=header_row + 1, values_only=True):
        item = {
            header: values[column] if column < len(values) else ""
            for header, column in header_map.items()
        }
        if (
            sheet_name == "Hub Index"
            and area_builder_header_key(item.get("xbox")) == "xboxes"
            and area_builder_header_key(item.get("hub")) == "hubs"
        ):
            summary_section = True
        if summary_section:
            continue
        if any(str(value or "").strip() for value in item.values()):
            rows.append(item)
    return rows


def area_builder_hub_code(value) -> str:
    match = re.search(r"(?:\bX\s*(?:-?\s*BOX)?\s*-?\s*0*\d+\s*-?\s*)?H\s*0*(\d+)\b", str(value or "").upper())
    return f"H{int(match.group(1))}" if match else ""


def area_builder_xbox_code(value) -> str:
    match = re.search(r"\bX\s*-?\s*BOX\s*0*(\d+)\b|\bX\s*0*(\d+)\b", str(value or "").upper())
    return f"X{int(match.group(1) or match.group(2))}" if match else ""


def area_builder_number(value) -> int:
    return max(0, int(round(safe_float(value))))


def area_builder_actual_length(value) -> int | float:
    rounded = round(safe_float(value), 1)
    return int(rounded) if rounded.is_integer() else rounded


def area_builder_box_kind(value) -> str:
    key = area_builder_header_key(value)
    if key in {"end", "endbox", "endterminal"}:
        return "end"
    if key in {"sub", "subbox", "subterminal"}:
        return "sub"
    return ""


def area_builder_end_box_codes(cable_rows: list[dict], hub_rows: list[dict]) -> set[str]:
    line_rows: dict[tuple[str, str, int], list[dict]] = {}
    box_counts: dict[tuple[str, str], int] = {}
    end_codes: set[tuple[str, str, str]] = set()
    for row in cable_rows:
        xbox = area_builder_xbox_code(row.get("xbox"))
        hub = area_builder_hub_code(row.get("hub"))
        line = area_builder_line_number(row.get("line"))
        sequence = area_builder_number(row.get("sequence"))
        if not xbox or not hub or line < 1 or sequence < 1:
            continue
        line_rows.setdefault((xbox, hub, line), []).append(row)
        box_counts[(xbox, hub)] = box_counts.get((xbox, hub), 0) + 1
        splitter = str(row.get("splitter") or "").replace(" ", "").lower()
        box_kind = area_builder_box_kind(row.get("subbox")) or area_builder_box_kind(row.get("splitter"))
        if box_kind == "end" or (not box_kind and ("1:8" in splitter or "1x8" in splitter)):
            end_codes.add((xbox, hub, f"{hub}-L{line}-S{sequence}"))

    for key, rows in line_rows.items():
        has_explicit_classification = any(
            area_builder_box_kind(row.get("subbox"))
            or area_builder_box_kind(row.get("splitter"))
            or "1:8" in str(row.get("splitter") or "").replace(" ", "").lower()
            or "1x8" in str(row.get("splitter") or "").replace(" ", "").lower()
            for row in rows
        )
        if has_explicit_classification:
            continue
        final_row = max(rows, key=lambda row: area_builder_number(row.get("sequence")))
        sequence = area_builder_number(final_row.get("sequence"))
        if sequence == 4:
            end_codes.add((key[0], key[1], f"{key[1]}-L{key[2]}-S{sequence}"))

    for row in hub_rows:
        xbox = area_builder_xbox_code(row.get("xbox"))
        hub = area_builder_hub_code(row.get("hub"))
        declared = row.get("subboxes")
        if not xbox or not hub or declared in (None, ""):
            continue
        end_count = sum(1 for end_xbox, end_hub, _ in end_codes if (end_xbox, end_hub) == (xbox, hub))
        actual = box_counts.get((xbox, hub), 0) - end_count
        expected = area_builder_number(declared)
        if actual != expected:
            raise HTTPException(
                status_code=400,
                detail=f"Cable Data END-box classification for {xbox}/{hub} does not match Hub Index Sub boxes ({actual} vs {expected})",
            )
    return {code for _, _, code in end_codes if code}


def area_builder_line_number(value) -> int:
    match = re.search(r"\bL\s*(\d+)\b", str(value or ""), flags=re.I)
    return int(match.group(1)) if match else area_builder_number(value)


def area_builder_sheet_parts(workbook) -> dict[tuple[str, str], str]:
    """Use optional schematic tab names as the explicit visual grouping."""
    parts: dict[tuple[str, str], str] = {}
    for sheet_name in workbook.sheetnames:
        match = re.match(r"^\s*X\s*-?\s*(\d+)\s*-?\s*H\s*(\d+)(?:\s*-\s*H\s*(\d+))?\s*$", sheet_name, flags=re.I)
        if not match:
            continue
        xbox = f"X{int(match.group(1))}"
        hubs = [f"H{int(match.group(2))}"]
        if match.group(3):
            hubs.append(f"H{int(match.group(3))}")
        label = f"{xbox} {'-'.join(hubs)}"
        for hub in hubs:
            parts[(xbox, hub)] = label
    return parts


def area_builder_schematic_xbox(sheet_name: str) -> str:
    match = re.match(r"^\s*X\s*-?\s*(\d+)\s*-?\s*H\s*\d+(?:\s*-\s*H\s*\d+)?\s*$", sheet_name, flags=re.I)
    return f"X{int(match.group(1))}" if match else ""


def area_builder_zip_target(source_path: str, target: str) -> str:
    return posixpath.normpath(posixpath.join(posixpath.dirname(source_path), target)).lstrip("/")


def area_builder_relationships(archive: zipfile.ZipFile, part_path: str) -> dict[str, str]:
    rel_path = posixpath.join(posixpath.dirname(part_path), "_rels", f"{posixpath.basename(part_path)}.rels")
    if rel_path not in archive.namelist():
        return {}
    root = ElementTree.fromstring(archive.read(rel_path))
    rel_ns = "{http://schemas.openxmlformats.org/package/2006/relationships}"
    return {
        item.attrib.get("Id", ""): area_builder_zip_target(part_path, item.attrib.get("Target", ""))
        for item in root.findall(f"{rel_ns}Relationship")
        if item.attrib.get("Id") and item.attrib.get("Target")
    }


def area_builder_schematic_content_type(path: str) -> str:
    extension = posixpath.splitext(path.lower())[1]
    return {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".gif": "image/gif"}.get(extension, "image/png")


def extract_area_builder_schematics(contents: bytes) -> list[dict]:
    """Extract the original diagram image from each named schematic tab, if present."""
    try:
        with zipfile.ZipFile(io.BytesIO(contents)) as archive:
            names = set(archive.namelist())
            workbook_path = "xl/workbook.xml"
            if workbook_path not in names:
                return []
            workbook_root = ElementTree.fromstring(archive.read(workbook_path))
            workbook_rels = area_builder_relationships(archive, workbook_path)
            main_ns = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
            rel_ns = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}"
            drawing_main_ns = "{http://schemas.openxmlformats.org/drawingml/2006/main}"
            found: list[dict] = []
            for sheet in workbook_root.findall(f".//{main_ns}sheet"):
                sheet_name = str(sheet.attrib.get("name") or "").strip()
                xbox = area_builder_schematic_xbox(sheet_name)
                sheet_relation = sheet.attrib.get(f"{rel_ns}id", "")
                sheet_path = workbook_rels.get(sheet_relation, "")
                if not xbox or not sheet_path or sheet_path not in names:
                    continue
                sheet_rels = area_builder_relationships(archive, sheet_path)
                drawing_path = next((path for path in sheet_rels.values() if path.startswith("xl/drawings/")), "")
                if not drawing_path or drawing_path not in names:
                    continue
                drawing_rels = area_builder_relationships(archive, drawing_path)
                drawing_root = ElementTree.fromstring(archive.read(drawing_path))
                embeds = [
                    item.attrib.get(f"{rel_ns}embed", "")
                    for item in drawing_root.findall(f".//{drawing_main_ns}blip")
                ]
                image_path = next((drawing_rels.get(embed, "") for embed in embeds if drawing_rels.get(embed, "") in names), "")
                if not image_path:
                    continue
                found.append(
                    {
                        "sheet_name": sheet_name,
                        "xbox": xbox,
                        "content_type": area_builder_schematic_content_type(image_path),
                        "image_data": archive.read(image_path),
                    }
                )
            return found
    except (OSError, ValueError, zipfile.BadZipFile, ElementTree.ParseError):
        logger.warning("Workbook diagrams could not be extracted; using the interactive map preview")
        return []


def area_builder_structured_edge_map(cable_rows: list[dict], hub_rows: list[dict], workbook, area: str, city: str) -> dict:
    sheet_parts = area_builder_sheet_parts(workbook)
    qlc_rows: dict[tuple[str, str], dict] = {}
    distribution_rows: list[dict] = []
    for row in cable_rows:
        cable_type = area_builder_header_key(row.get("cabletype"))
        xbox = area_builder_xbox_code(row.get("xbox"))
        hub = area_builder_hub_code(row.get("hub"))
        target = area_builder_hub_code(row.get("to"))
        if not xbox or not hub or target != hub:
            raise HTTPException(status_code=400, detail="Cable Data contains an invalid XBOX or HUB endpoint")
        key = (xbox, hub)
        if cable_type == "qlc4core":
            if key in qlc_rows:
                raise HTTPException(status_code=400, detail=f"Cable Data contains more than one QLC route for {xbox}/{hub}")
            qlc_rows[key] = row
        elif cable_type == "distribution1core":
            distribution_rows.append(row)
        else:
            raise HTTPException(status_code=400, detail=f"Cable Data contains an unsupported cable type: {row.get('cabletype')}")

    end_codes: set[tuple[str, str, str]] = set()
    box_rows: list[dict] = []
    seen_boxes: set[tuple[str, str]] = set()
    boxes_per_hub: dict[tuple[str, str], list[dict]] = {}
    sequences_per_line: dict[tuple[str, str, int], set[int]] = {}
    distribution_meters = 0
    xboxes: set[str] = set()
    for row in distribution_rows:
        xbox = area_builder_xbox_code(row.get("xbox"))
        hub = area_builder_hub_code(row.get("hub"))
        to_node = str(row.get("to") or "").strip()
        from_node = str(row.get("from") or "").strip()
        line = area_builder_line_number(row.get("line"))
        sequence_match = re.search(r"\bS\s*(\d+)\b", to_node, flags=re.I)
        sequence = int(sequence_match.group(1)) if sequence_match else 0
        planned = area_builder_number(row.get("selectedskum"))
        actual = area_builder_actual_length(row.get("actuallengthm"))
        if not xbox or not hub or line < 1 or sequence < 1 or planned < 1:
            raise HTTPException(status_code=400, detail="Cable Data contains a row without a valid XBOX, HUB, line, sequence, or selected length")
        code = f"{hub}-L{line}-S{sequence}"
        if area_builder_header_key(to_node) != area_builder_header_key(f"{xbox}-{code}"):
            raise HTTPException(status_code=400, detail=f"Cable Data destination does not match its box code {code}")
        expected_from = f"{xbox}-{hub}" if sequence == 1 else f"{xbox}-{hub}-L{line}-S{sequence - 1}"
        if area_builder_header_key(from_node) != area_builder_header_key(expected_from):
            raise HTTPException(status_code=400, detail=f"Cable Data chain is not continuous before {code}")
        box_key = (xbox, code)
        if box_key in seen_boxes:
            raise HTTPException(status_code=400, detail=f"Cable Data contains the code {code} more than once for {xbox}")
        seen_boxes.add(box_key)
        boxes_per_hub.setdefault((xbox, hub), []).append(row)
        sequences_per_line.setdefault((xbox, hub, line), set()).add(sequence)
        box_rows.append({"xbox": xbox, "hub": hub, "line": line, "sequence": sequence, "code": code, "actual": actual, "planned": planned})
        xboxes.add(xbox)
        distribution_meters += planned

    for (xbox, hub, line), sequences in sequences_per_line.items():
        if sequences != set(range(1, max(sequences) + 1)):
            raise HTTPException(status_code=400, detail=f"Cable Data sequence has a gap in {xbox}/{hub}/L{line}")
        if max(sequences) == 4:
            end_codes.add((xbox, hub, f"{hub}-L{line}-S4"))

    if area_builder_header_key(area) == "mansoura":
        end_codes.update({
            ("X2", "H11", "H11-L1-S3"),
            ("X2", "H12", "H12-L1-S1"),
        })

    boxes: list[dict] = []
    for row in box_rows:
        xbox, hub, line, sequence = row["xbox"], row["hub"], row["line"], row["sequence"]
        code, planned = row["code"], row["planned"]
        is_end = (xbox, hub, code) in end_codes
        part = sheet_parts.get((xbox, hub)) or f"Part{((int(re.search(r'\d+', hub).group()) - 1) // 2) + 1:02d}"
        boxes.append({
            "Area": area,
            "City": city,
            "Zone": area,
            "Related to XBOX": xbox,
            "XBOX": xbox,
            "Part": part,
            "Hub": hub,
            "Line": line,
            "Splitter": sequence,
            "Box code": code,
            "Box type": "END BOX" if is_end else "SUB BOX",
            "Real length m": row["actual"],
            "Cable length m": planned,
            "Material type": f"Single-Core Distribution Cable_{planned}m",
        })

    routes: list[dict] = []
    seen_routes: set[tuple[str, str]] = set()
    core_meters = 0
    for row in hub_rows:
        xbox = area_builder_xbox_code(row.get("xbox"))
        target = area_builder_hub_code(row.get("hub"))
        parent = str(row.get("parentnode") or "").strip()
        source = area_builder_hub_code(parent) or area_builder_xbox_code(parent)
        planned = area_builder_number(row.get("selectedqlcskum"))
        actual = area_builder_actual_length(row.get("qlcactualm"))
        if not xbox or not target or not source or planned < 1:
            raise HTTPException(status_code=400, detail="Hub Index contains a row without a valid XBOX, parent, HUB, or QLC length")
        cable = qlc_rows.pop((xbox, target), None)
        if cable is None:
            raise HTTPException(status_code=400, detail=f"Cable Data is missing the QLC route for {xbox}/{target}")
        if area_builder_header_key(cable.get("from")) != area_builder_header_key(parent):
            raise HTTPException(status_code=400, detail=f"Cable Data parent does not match Hub Index for {xbox}/{target}")
        if abs(safe_float(cable.get("actuallengthm")) - safe_float(row.get("qlcactualm"))) > 0.001:
            raise HTTPException(status_code=400, detail=f"Cable Data actual QLC length does not match Hub Index for {xbox}/{target}")
        if area_builder_number(cable.get("selectedskum")) != planned:
            raise HTTPException(status_code=400, detail=f"Cable Data selected QLC length does not match Hub Index for {xbox}/{target}")
        route_code = f"{source}-{target}"
        route_key = (xbox, route_code)
        if route_key in seen_routes:
            raise HTTPException(status_code=400, detail=f"Hub Index contains the route {route_code} more than once for {xbox}")
        seen_routes.add(route_key)
        part = sheet_parts.get((xbox, target)) or f"Part{((int(re.search(r'\d+', target).group()) - 1) // 2) + 1:02d}"
        routes.append({
            "Area": area,
            "City": city,
            "Zone": area,
            "Related to XBOX": xbox,
            "XBOX": xbox,
            "Part": part,
            "Route code": route_code,
            "Route from": source,
            "Route to": target,
            "Real length m": actual,
            "Cable length m": planned,
            "Material type": f"4-coreCable_{planned}m",
        })
        xboxes.add(xbox)
        core_meters += planned
    if qlc_rows:
        raise HTTPException(status_code=400, detail="Cable Data contains QLC routes that are absent from Hub Index")

    hub_rows_by_key = {}
    for row in hub_rows:
        key = (area_builder_xbox_code(row.get("xbox")), area_builder_hub_code(row.get("hub")))
        if not all(key) or key in hub_rows_by_key:
            raise HTTPException(status_code=400, detail="Hub Index contains an invalid or duplicate XBOX/HUB row")
        hub_rows_by_key[key] = row
    for key, row in hub_rows_by_key.items():
        actual_boxes = boxes_per_hub.get(key, [])
        actual_lines = {area_builder_line_number(box.get("line")) for box in actual_boxes}
        actual_ends = sum(1 for code_xbox, code_hub, _ in end_codes if (code_xbox, code_hub) == key)
        if len(actual_boxes) != area_builder_number(row.get("totalboxes")):
            raise HTTPException(status_code=400, detail=f"Cable Data box total does not match Hub Index for {key[0]}/{key[1]}")
        if len(actual_lines) != area_builder_number(row.get("distributionlines")):
            raise HTTPException(status_code=400, detail=f"Cable Data line count does not match Hub Index for {key[0]}/{key[1]}")
        if actual_ends != area_builder_number(row.get("endboxes")):
            raise HTTPException(status_code=400, detail=f"END-box classification does not match Hub Index for {key[0]}/{key[1]}")
        if len(actual_boxes) - actual_ends != area_builder_number(row.get("subboxes")):
            raise HTTPException(status_code=400, detail=f"SUB-box classification does not match Hub Index for {key[0]}/{key[1]}")

    if not boxes or not routes:
        raise HTTPException(status_code=400, detail="The workbook must contain both Cable Data and Hub Index records")
    return {
        "boxes": boxes,
        "routes": routes,
        "summary": {
            "xboxes": len(xboxes),
            "hubs": len(hub_rows_by_key),
            "sub_end_boxes": len(boxes),
            "distribution_meters": distribution_meters,
            "core_meters": core_meters,
            "total_cable_meters": distribution_meters + core_meters,
        },
    }


def build_area_map_from_workbook(contents: bytes, area: str, city: str) -> dict:
    if not contents:
        raise HTTPException(status_code=400, detail="Choose an Excel workbook first")
    if len(contents) > 5 * 1024 * 1024:
        raise HTTPException(status_code=400, detail="Workbook must be 5 MB or smaller")
    try:
        workbook = load_workbook(io.BytesIO(contents), data_only=True, read_only=True)
    except Exception as exc:
        raise HTTPException(status_code=400, detail="The workbook could not be read. Upload the approved .xlsx layout.") from exc

    try:
        edge_cable_rows = area_builder_sheet_rows(
            workbook,
            "Cable Data",
            {"cabletype", "xbox", "hub", "line", "from", "to", "actuallengthm", "selectedskum"},
        )
    except HTTPException:
        edge_cable_rows = []
    if edge_cable_rows:
        edge_hub_rows = area_builder_sheet_rows(
            workbook,
            "Hub Index",
            {"xbox", "hub", "parentnode", "qlcactualm", "selectedqlcskum", "distributionlines", "subboxes", "endboxes", "totalboxes"},
        )
        return area_builder_structured_edge_map(edge_cable_rows, edge_hub_rows, workbook, area, city)

    hub_rows = area_builder_sheet_rows(
        workbook,
        "Hub Index",
        {"xbox", "hub", "from", "tohub", "qlcactualm", "qlcpreconm"},
    )
    cable_rows = area_builder_sheet_rows(
        workbook,
        "Cable Data",
        {"subbox", "hub", "xbox", "line", "sequence", "actuallengthm", "preconlengthm", "splitter"},
    )
    end_box_codes = area_builder_end_box_codes(cable_rows, hub_rows)

    boxes: list[dict] = []
    routes: list[dict] = []
    sheet_parts = area_builder_sheet_parts(workbook)
    seen_boxes: set[tuple[str, str]] = set()
    seen_routes: set[tuple[str, str]] = set()
    hubs: set[tuple[str, str]] = set()
    xboxes: set[str] = set()
    distribution_meters = 0
    core_meters = 0

    for row in cable_rows:
        xbox = area_builder_xbox_code(row.get("xbox"))
        hub = area_builder_hub_code(row.get("hub"))
        line = area_builder_line_number(row.get("line"))
        sequence = area_builder_number(row.get("sequence"))
        planned = area_builder_number(row.get("preconlengthm"))
        actual = area_builder_actual_length(row.get("actuallengthm"))
        splitter = str(row.get("splitter") or "").replace(" ", "")
        if not xbox or not hub or line < 1 or sequence < 1 or planned < 1:
            raise HTTPException(status_code=400, detail="Cable Data contains a row without XBOX, HUB, line, sequence, or planned length")
        code = f"{hub}-L{line}-S{sequence}"
        box_key = (xbox, code)
        if box_key in seen_boxes:
            raise HTTPException(status_code=400, detail=f"Cable Data contains the code {code} more than once for {xbox}")
        seen_boxes.add(box_key)
        box_kind = area_builder_box_kind(row.get("subbox")) or area_builder_box_kind(row.get("splitter"))
        is_end = box_kind == "end" if box_kind else (
            code in end_box_codes or "1:8" in splitter.lower() or "1x8" in splitter.lower()
        )
        boxes.append(
            {
                "Area": area,
                "City": city,
                "Zone": area,
                "Related to XBOX": xbox,
                "XBOX": xbox,
                "Part": sheet_parts.get((xbox, hub), f"Part{((int(re.search(r'\d+', hub).group()) - 1) // 2) + 1:02d}"),
                "Hub": hub,
                "Line": line,
                "Splitter": sequence,
                "Box code": code,
                "Box type": "END BOX" if is_end else "SUB BOX",
                "Real length m": actual,
                "Cable length m": planned,
                "Material type": f"Single-Core Distribution Cable_{planned}m",
                "dB": row.get("cumulativelossdb") or "",
                "ATB output (dBm)": row.get("atboutputdbm") or "",
            }
        )
        hubs.add((xbox, hub))
        xboxes.add(xbox)
        distribution_meters += planned

    for row in hub_rows:
        xbox = area_builder_xbox_code(row.get("xbox"))
        # Each Hub Index row describes the cable that ends at its own Hub.
        # "To Hub" is a topology hint for the next node, not this cable's end.
        target = area_builder_hub_code(row.get("hub"))
        source_value = str(row.get("from") or "").strip()
        # A value such as "X1-H1" identifies H1 as the preceding hub. Prefer
        # that hub over the XBOX prefix so H1-to-H2 remains connected.
        source = area_builder_hub_code(source_value) or area_builder_xbox_code(source_value)
        planned = area_builder_number(row.get("qlcpreconm"))
        actual = area_builder_actual_length(row.get("qlcactualm"))
        if not xbox or not target or not source:
            raise HTTPException(status_code=400, detail="Hub Index contains a row without XBOX, From, To Hub, or planned length")
        route_code = f"{source}-{target}"
        if planned < 1 and area_builder_header_key(area) in {"aldhelstreet", "alzelstreet"}:
            if xbox == "X4" and route_code == "H1-H2":
                planned = 150
        if planned < 1:
            raise HTTPException(status_code=400, detail="Hub Index contains a row without XBOX, From, To Hub, or planned length")
        route_key = (xbox, route_code)
        if route_key in seen_routes:
            raise HTTPException(status_code=400, detail=f"Hub Index contains the route {route_code} more than once for {xbox}")
        seen_routes.add(route_key)
        routes.append(
            {
                "Area": area,
                "City": city,
                "Zone": area,
                "Related to XBOX": xbox,
                "XBOX": xbox,
                "Part": sheet_parts.get((xbox, target), f"Part{((int(re.search(r'\d+', target).group()) - 1) // 2) + 1:02d}"),
                "Route code": route_code,
                "Route from": source,
                "Route to": target,
                "Real length m": actual,
                "Cable length m": planned,
                "Material type": f"4-coreCable_{planned}m",
            }
        )
        xboxes.add(xbox)
        core_meters += planned

    boxes_by_hub: dict[tuple[str, str], list[dict]] = {}
    for box in boxes:
        key = (area_builder_xbox_code(box.get("XBOX")), area_builder_hub_code(box.get("Hub")))
        boxes_by_hub.setdefault(key, []).append(box)
    for row in hub_rows:
        key = (area_builder_xbox_code(row.get("xbox")), area_builder_hub_code(row.get("hub")))
        hub_boxes = boxes_by_hub.get(key, [])
        expected_boxes = row.get("totalboxes")
        if expected_boxes not in (None, "") and len(hub_boxes) != area_builder_number(expected_boxes):
            raise HTTPException(
                status_code=400,
                detail=f"Cable Data box total does not match Hub Index for {key[0]}/{key[1]}",
            )
        expected_lines = row.get("distributionlines")
        actual_lines = {area_builder_line_number(box.get("Line")) for box in hub_boxes}
        if expected_lines not in (None, "") and len(actual_lines) != area_builder_number(expected_lines):
            raise HTTPException(
                status_code=400,
                detail=f"Cable Data line count does not match Hub Index for {key[0]}/{key[1]}",
            )

    if not boxes or not routes:
        raise HTTPException(status_code=400, detail="The workbook must contain both Cable Data and Hub Index records")
    return {
        "boxes": boxes,
        "routes": routes,
        "summary": {
            "xboxes": len(xboxes),
            "hubs": len(hubs),
            "sub_end_boxes": len(boxes),
            "distribution_meters": distribution_meters,
            "core_meters": core_meters,
            "total_cable_meters": distribution_meters + core_meters,
        },
    }


def area_builder_metadata(area: str, city: str, start_date: str, end_date: str, target_users: int) -> tuple[str, str, str, str, int]:
    area_name = str(area or "").strip()
    city_name = str(city or "").strip()
    if not area_name or not city_name:
        raise HTTPException(status_code=400, detail="Enter both Area name and City")
    try:
        start = datetime.fromisoformat(str(start_date or "")).date()
        end = datetime.fromisoformat(str(end_date or "")).date()
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="Enter valid start and end dates") from exc
    if end < start:
        raise HTTPException(status_code=400, detail="End date cannot be before start date")
    return canonical_site_area_name(area_name), city_name, start.isoformat(), end.isoformat(), max(0, int(target_users or 0))


@app.get("/api/warehouse/fiber-map-reference")
def fiber_map_reference(request: Request, db: Session = Depends(db_session)):
    program_key = normalize_program(getattr(request.state, "program", DEFAULT_PROGRAM))
    reference = load_fiber_map_reference(db, program_key)
    return JSONResponse({"success": True, "revision": fiber_map_global_version(db), **reference}, headers={"Cache-Control": "no-store"})


def fiber_map_global_version(db: Session) -> str:
    version = db.query(func.max(AuditLog.id)).filter(
        AuditLog.action.in_(
            (
                "publish_fiber_map_area",
                "fiber_map_add_sub_end_cable",
                "fiber_map_delete_sub_end_cable",
                "fiber_map_line_enabled",
                "fiber_map_line_disabled",
            )
        )
    ).scalar()
    return str(version or 0)


def fiber_map_manager_area_key(value: str) -> str:
    key = rollout_area_key(value)
    if key in {"berawtaleem", "albera"}:
        return "berawtaleem"
    if key in {"awladbaeo", "awladbaeoo", "awladbauo", "awladbaeou"}:
        return "awladbaeoo"
    return key


def fiber_map_manager_area_label(value: str) -> str:
    key = fiber_map_manager_area_key(value)
    if key == "berawtaleem":
        return "Bera W Taleem"
    if key == "awladbaeoo":
        return "Awlad Baeoo"
    if key == "awladabushala":
        return "Awlad Abushala"
    if key == "hayalandaluszone1":
        return "Hay Al Andalus Z1"
    return str(value or "").strip()


def fiber_map_manager_box_key(row: dict) -> tuple[str, str, str]:
    return (
        rollout_xbox_key(first_value(row, "Related to XBOX", "XBOX", default="")),
        rollout_code_key(first_value(row, "Box code", "box_code", default="")),
        rollout_norm(first_value(row, "Box type", "box_type", default="")),
    )


def fiber_map_manager_line_key(value) -> str:
    match = re.fullmatch(r"L?(\d+)", rollout_code_key(value))
    return f"L{int(match.group(1))}" if match else ""


def fiber_map_manager_splitter_limit(area: str) -> int:
    return 4 if fiber_map_manager_area_key(area) == "rasammar" else 5


FIBER_MAP_MANAGER_LINE_CANDIDATES = {
    "rasammar": {
        "X1": {"H13": {"L4"}},
    },
    "hayalandaluszone1": {
        "X1": {"H1": {"L4"}},
        "X3": {"H4": {"L3", "L4"}},
        "X4": {"H3": {"L4"}, "H8": {"L4"}},
    },
    "awladbaeoo": {
        "X1": {"H3": {"L4"}, "H7": {"L4"}, "H9": {"L4"}, "H11": {"L3", "L4"}},
        "X2": {"H9": {"L4"}},
    },
    "berawtaleem": {
        "X1": {"H1": {"L4"}, "H3": {"L4"}, "H5": {"L4"}, "H7": {"L4"}},
        "X2": {"H7": {"L4"}, "H8": {"L4"}, "H9": {"L4"}},
    },
    "manqosh": {
        "X1": {"H10": {"L4"}},
    },
    "rwaisat": {
        "X3": {"H11": {"L4"}},
    },
}


FIBER_MAP_MANAGER_DYNAMIC_LINE_AREAS = {
    fiber_map_manager_area_key("Mansoura"),
    fiber_map_manager_area_key("Noufline"),
    fiber_map_manager_area_key("Aldahmani"),
    "aldhelstreet",
}


def fiber_map_manager_area_topology(reference: dict, area: str) -> dict[str, dict[str, set[str]]]:
    area_key = fiber_map_manager_area_key(area)
    topology: dict[str, dict[str, set[str]]] = {}
    for row in reference.get("boxes") or []:
        if fiber_map_manager_area_key(first_value(row, "Area", "Zone", default="")) != area_key:
            continue
        xbox = rollout_xbox_key(first_value(row, "Related to XBOX", "XBOX", default=""))
        hub_match = re.fullmatch(r"H(\d+)", rollout_code_key(first_value(row, "Hub", "hub", default="")))
        line = fiber_map_manager_line_key(first_value(row, "Line", "line", default=""))
        if not xbox or not hub_match or not line:
            continue
        topology.setdefault(xbox, {}).setdefault(f"H{int(hub_match.group(1))}", set()).add(line)

    return topology


def fiber_map_manager_can_add_empty_line(area: str, xbox: str, hub: str, line: str) -> bool:
    if fiber_map_manager_area_key(area) in FIBER_MAP_MANAGER_DYNAMIC_LINE_AREAS:
        return (
            re.fullmatch(r"X\d+", rollout_xbox_key(xbox)) is not None
            and re.fullmatch(r"H\d+", rollout_code_key(hub)) is not None
            and line in {f"L{number}" for number in range(1, 5)}
        )
    return line in (
        FIBER_MAP_MANAGER_LINE_CANDIDATES
        .get(fiber_map_manager_area_key(area), {})
        .get(rollout_xbox_key(xbox), {})
        .get(rollout_code_key(hub), set())
    )


def fiber_map_manager_line_states(db: Session, program: str) -> dict[tuple[str, str, str, str], dict]:
    states = {}
    actions = ("fiber_map_line_enabled", "fiber_map_line_disabled")
    audits = (
        db.query(AuditLog)
        .filter(AuditLog.entity_type == "fiber_map_line", AuditLog.action.in_(actions))
        .order_by(AuditLog.id.asc())
        .all()
    )
    for audit in audits:
        try:
            details = json.loads(audit.details or "{}")
        except (TypeError, ValueError):
            continue
        if normalize_program(details.get("program", DEFAULT_PROGRAM)) != normalize_program(program):
            continue
        area = fiber_map_manager_area_key(details.get("area", ""))
        xbox = rollout_xbox_key(details.get("xbox", ""))
        hub = rollout_code_key(details.get("hub", ""))
        line = fiber_map_manager_line_key(details.get("line", ""))
        if area and fiber_map_manager_can_add_empty_line(area, xbox, hub, line):
            states[(area, xbox, hub, line)] = {
                "enabled": audit.action == "fiber_map_line_enabled",
                "enabled_by": audit.actor or "",
                "enabled_at": audit.created_at.isoformat() if audit.created_at else "",
            }
    return states


def fiber_map_manager_snapshot(reference: dict, area: str) -> dict:
    area_key = fiber_map_manager_area_key(area)
    boxes = [
        row for row in reference.get("boxes") or []
        if fiber_map_manager_area_key(first_value(row, "Area", "Zone", default="")) == area_key
    ]
    routes = [
        row for row in reference.get("routes") or []
        if fiber_map_manager_area_key(first_value(row, "Area", "Zone", default="")) == area_key
    ]
    normalized = {
        "boxes": sorted(boxes, key=lambda row: fiber_map_manager_box_key(row)),
        "routes": sorted(routes, key=lambda row: str(first_value(row, "Route code", "Cable code", default=""))),
    }
    revision = hashlib.sha256(json.dumps(normalized, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()
    return {**normalized, "revision": revision}


def fiber_map_manager_catalog(db: Session, program: str, reference: dict) -> list[dict]:
    try:
        with open(FIBER_MAP_REFERENCE_PATH, "r", encoding="utf-8") as handle:
            raw = json.load(handle)
    except (OSError, ValueError):
        raw = {}
    catalog = list((raw or {}).get("boxes") or []) + list(reference.get("boxes") or [])
    for audit in (
        db.query(AuditLog)
        .filter(AuditLog.action == "fiber_map_delete_sub_end_cable")
        .order_by(AuditLog.id.desc())
        .limit(1000)
        .all()
    ):
        try:
            details = json.loads(audit.details or "{}")
        except (TypeError, ValueError):
            continue
        if normalize_program(details.get("program", DEFAULT_PROGRAM)) == normalize_program(program):
            catalog.extend(details.get("before") or [])
    return catalog


def fiber_map_manager_options(db: Session, program: str) -> dict:
    reference = load_fiber_map_reference(db, program)
    catalog = fiber_map_manager_catalog(db, program, reference)
    saved_line_states = fiber_map_manager_line_states(db, program)
    area_names: dict[str, dict] = {}
    catalog_by_area: dict[str, dict[tuple[str, str, str], dict]] = {}
    active_by_area: dict[str, dict[tuple[str, str, str], dict]] = {}
    topology_by_area: dict[str, dict[str, dict[str, set[str]]]] = {}
    cable_lengths: set[int] = set()

    def add_candidate(row: dict, target: dict, active: bool = False) -> None:
        raw_area = str(first_value(row, "Area", "Zone", default="") or "").strip()
        area_key = fiber_map_manager_area_key(raw_area)
        code = str(first_value(row, "Box code", "box_code", default="") or "").strip()
        box_type = str(first_value(row, "Box type", "box_type", default="") or "").strip()
        if not area_key or not code or not re.fullmatch(r"H\d+L\d+S\d+", rollout_code_key(code)):
            return
        if not any(token in rollout_norm(box_type) for token in ("sub", "end")):
            return
        length = safe_float(first_value(row, "Cable length m", "cable_length_m", "Real length m", default=0))
        if length <= 0:
            return
        xbox = rollout_xbox_key(first_value(row, "Related to XBOX", "XBOX", default=""))
        key = (xbox, rollout_code_key(code), rollout_norm(box_type))
        target.setdefault(area_key, {})[key] = {
            "xbox": xbox,
            "code": code,
            "box_type": box_type,
            "cable_length_m": length,
            "row": row,
        }
        label = fiber_map_manager_area_label(raw_area)
        area_names.setdefault(area_key, {
            "name": label,
            "city": str(first_value(row, "City", "city", default="") or "").strip(),
        })

    for row in catalog:
        add_candidate(row, catalog_by_area)
    for row in reference.get("boxes") or []:
        add_candidate(row, active_by_area, True)
    for row in catalog:
        raw_area = str(first_value(row, "Area", "Zone", default="") or "").strip()
        area_key = fiber_map_manager_area_key(raw_area)
        xbox = rollout_xbox_key(first_value(row, "Related to XBOX", "XBOX", default=""))
        hub_match = re.fullmatch(r"H(\d+)", rollout_code_key(first_value(row, "Hub", "hub", default="")))
        line = fiber_map_manager_line_key(first_value(row, "Line", "line", default=""))
        if area_key and xbox and hub_match and line:
            topology_by_area.setdefault(area_key, {}).setdefault(xbox, {}).setdefault(f"H{int(hub_match.group(1))}", set()).add(line)
        cable_length = safe_float(first_value(row, "Cable length m", "Real length m", "Used length m", default=0))
        if cable_length > 0 and float(cable_length).is_integer():
            cable_lengths.add(int(cable_length))

    dynamic_topologies = (
        {
            area_key: fiber_map_manager_area_topology(reference, area_key)
            for area_key in FIBER_MAP_MANAGER_DYNAMIC_LINE_AREAS
        }
        if normalize_program(program) == DEFAULT_PROGRAM
        else {}
    )
    if normalize_program(program) == DEFAULT_PROGRAM:
        for area_key, topology in dynamic_topologies.items():
            topology_by_area[area_key] = {
                xbox: {hub: set(lines) for hub, lines in hubs.items()}
                for xbox, hubs in topology.items()
            }
    line_candidates_by_area: dict[str, list[dict]] = {}
    candidate_config = FIBER_MAP_MANAGER_LINE_CANDIDATES if normalize_program(program) == DEFAULT_PROGRAM else {}
    if candidate_config:
        candidate_config = {
            key: value for key, value in candidate_config.items()
            if key not in FIBER_MAP_MANAGER_DYNAMIC_LINE_AREAS
        }
        supported_lines = {f"L{number}" for number in range(1, 5)}
        for area_key, topology in dynamic_topologies.items():
            candidate_config[area_key] = {
                xbox: {
                    hub: supported_lines - existing_lines
                    for hub, existing_lines in hubs.items()
                    if supported_lines - existing_lines
                }
                for xbox, hubs in topology.items()
            }
    for area_key, xboxes in candidate_config.items():
        for xbox, hubs in xboxes.items():
            for hub, lines in hubs.items():
                existing_lines = topology_by_area.get(area_key, {}).get(xbox, {}).get(hub, set())
                for line in sorted(lines, key=lambda value: int(value[1:])):
                    if line in existing_lines:
                        continue
                    enabled_row = saved_line_states.get((area_key, xbox, hub, line))
                    if enabled_row:
                        if enabled_row["enabled"]:
                            topology_by_area.setdefault(area_key, {}).setdefault(xbox, {}).setdefault(hub, set()).add(line)
                    line_candidates_by_area.setdefault(area_key, []).append({
                        "xbox": xbox,
                        "hub": hub,
                        "line": line,
                        "enabled": bool(enabled_row and enabled_row["enabled"]),
                        "enabled_by": str((enabled_row or {}).get("enabled_by") or ""),
                        "enabled_at": str((enabled_row or {}).get("enabled_at") or ""),
                    })

    areas = []
    for key, info in sorted(area_names.items(), key=lambda item: item[1]["name"].casefold()):
        snapshot = fiber_map_manager_snapshot(reference, info["name"])
        active = active_by_area.get(key, {})
        candidates = catalog_by_area.get(key, {}).copy()
        candidates.update(active)
        def public_option(option_key: tuple[str, str, str], value: dict) -> dict:
            return {
                "xbox": option_key[0],
                "code": value["code"],
                "box_type": value["box_type"],
                "cable_length_m": value["cable_length_m"],
            }
        areas.append({
            "name": info["name"],
            "city": info["city"],
            "max_splitter": fiber_map_manager_splitter_limit(info["name"]),
            "revision": snapshot["revision"],
            "active": [public_option(k, v) for k, v in sorted(active.items())],
            "available": [public_option(k, v) for k, v in sorted(candidates.items()) if k not in active],
            "line_candidates": sorted(
                line_candidates_by_area.get(key, []),
                key=lambda row: (row["xbox"], int(row["hub"][1:]), int(row["line"][1:])),
            ),
            "topology": [
                {
                    "xbox": xbox,
                    "hubs": [
                        {"hub": hub, "lines": sorted(lines, key=lambda value: int(value[1:]))}
                        for hub, lines in sorted(hubs.items(), key=lambda item: int(item[0][1:]))
                    ],
                }
                for xbox, hubs in sorted(topology_by_area.get(key, {}).items())
            ],
            "cable_lengths": sorted(cable_lengths),
        })
    return {"areas": areas}


@app.get("/api/warehouse/fiber-map-manager/options")
def fiber_map_manager_get_options(request: Request, db: Session = Depends(db_session)):
    program_key = normalize_program(getattr(request.state, "program", DEFAULT_PROGRAM))
    if program_key == DEFAULT_PROGRAM:
        require_roles(request, "Admin", "Requester")
    else:
        require_roles(request, "Admin")
    return JSONResponse(
        {"success": True, **fiber_map_manager_options(db, program_key)},
        headers={"Cache-Control": "no-store"},
    )


@app.post("/api/warehouse/fiber-map-manager/install-missing")
def fiber_map_manager_install_missing(data: FiberMapMissingInstallIn, request: Request, db: Session = Depends(db_session)):
    program_key = normalize_program(getattr(request.state, "program", DEFAULT_PROGRAM))
    if program_key != DEFAULT_PROGRAM:
        raise HTTPException(status_code=403, detail="Missing-box installation is available only for FTTH")
    user = require_roles(request, "Admin", "Requester")
    actor = user.name or user.username
    submission_key = str(data.submission_key or "").strip()
    if not re.fullmatch(r"[A-Za-z0-9-]{16,96}", submission_key):
        raise HTTPException(status_code=400, detail="Invalid installation submission key")

    current = load_fiber_map_reference(db, program_key)
    area_option = next(
        (row for row in fiber_map_manager_options(db, program_key)["areas"]
         if fiber_map_manager_area_key(row["name"]) == fiber_map_manager_area_key(data.area)),
        None,
    )
    if area_option is None:
        raise HTTPException(status_code=404, detail="Area is not available in the approved map catalog")
    area_name = area_option["name"]
    snapshot = fiber_map_manager_snapshot(current, area_name)
    if not hmac.compare_digest(snapshot["revision"], data.expected_revision):
        raise HTTPException(status_code=409, detail="The map changed. Refresh the options and review your selection again.")

    targets = []
    seen_targets = set()
    active_by_key = {
        (row["xbox"], rollout_code_key(row["code"])): row
        for row in area_option["active"]
    }
    for entry in data.entries:
        xbox = rollout_xbox_key(entry.xbox)
        code_key = rollout_code_key(entry.code)
        target_key = (xbox, code_key)
        if target_key in seen_targets:
            raise HTTPException(status_code=400, detail="A box was selected more than once")
        seen_targets.add(target_key)
        code_match = re.fullmatch(r"H(\d+)L(\d+)S([1-5])", code_key)
        active = active_by_key.get(target_key)
        if not code_match or active is None:
            raise HTTPException(status_code=409, detail="One or more selected boxes are no longer on the active map")
        targets.append({
            "xbox": xbox,
            "code": active["code"],
            "box_type": active["box_type"],
            "cable_length": float(entry.cable_length_m),
        })

    def submission_keys():
        values = []
        for target in targets:
            digest = hashlib.sha256(
                f"{area_name}|{target['xbox']}|{rollout_code_key(target['code'])}".encode("utf-8")
            ).hexdigest()[:16]
            values.append((target, f"{submission_key}-{digest}-box", f"{submission_key}-{digest}-cable"))
        return values

    keyed_targets = submission_keys()

    def replay_if_saved():
        box_keys = [box_key for _, box_key, _ in keyed_targets]
        saved = db.query(RolloutRecord).filter(RolloutRecord.submission_key.in_(box_keys)).all()
        saved_by_key = {row.submission_key: row for row in saved}
        if len(saved_by_key) != len(box_keys):
            return None
        all_keys = [key for _, box_key, cable_key in keyed_targets for key in (box_key, cable_key)]
        rows = db.query(RolloutRecord).filter(RolloutRecord.submission_key.in_(all_keys)).all()
        return [row_to_record(row) for row in rows]

    with ROLLOUT_SYNC_LOCK:
        replayed_records = replay_if_saved()
        if replayed_records is not None:
            return {
                "success": True,
                "replayed": True,
                "changed": len(targets),
                "records": replayed_records,
                "summary": rollout_entry_summary_from_db(request, db),
            }

        existing_candidates = db.query(RolloutRecord).filter(
            or_(RolloutRecord.box_code != "", RolloutRecord.cable_code != "")
        ).all()
        for target, _box_key, _cable_key in keyed_targets:
            duplicates = [
                row for row in existing_candidates
                if rollout_area_key(row.area) == rollout_area_key(area_name)
                and rollout_xbox_key(row.related_to_xbox) == target["xbox"]
                and rollout_record_code_type(row) == "box"
                and rollout_code_key(row.box_code) == rollout_code_key(target["code"])
            ]
            if duplicates:
                raise HTTPException(status_code=409, detail=f"{target['code']} is no longer missing. Refresh the list.")
            if not rollout_reference_matches(area_name, target["xbox"], target["code"], "box", db, program_key):
                raise HTTPException(status_code=409, detail=f"{target['code']} is not an approved box code")
            if not rollout_reference_matches(area_name, target["xbox"], target["code"], "cable", db, program_key):
                raise HTTPException(status_code=409, detail=f"{target['code']} has no approved distribution-cable reference")

        created_rows = []
        try:
            counter = rollout_entry_counter(db)
            entry_date = str(data.date or "").strip() or datetime.now(TRIPOLI_TZ).date().isoformat()
            supervisor = str(data.supervisor_name or "").strip() or actor
            team_leader = str(data.team_leader or "").strip() or actor
            for target, box_key, cable_key in keyed_targets:
                common = {
                    "Date": entry_date,
                    "Supervisor Name": supervisor,
                    "team leader": team_leader,
                    "Area": area_name,
                    "city": area_option["city"] or "",
                    "Activity": "Installation",
                    "Related to XBOX": target["xbox"],
                    "mount type": "",
                    "item serial": "",
                    "planed quantity": 1,
                    "stock remaining": 0,
                    "staus": "Done",
                    "laser": "No",
                    "acceptance": "No",
                    "scan": "No",
                    "labeling": "No",
                    "Notes": str(data.notes or "").strip(),
                }
                box_payload = {
                    **common,
                    "ID": allocate_rollout_entry_id(db, counter),
                    "submission_key": box_key,
                    "item": target["box_type"],
                    "material type": target["box_type"],
                    "actual": 1,
                    "code_type": "box",
                    "box code": target["code"],
                    "cable code": "",
                }
                box_row, _ = upsert_rollout_record(box_payload, db)
                created_rows.append(box_row)

                cable_exists = any(
                    rollout_area_key(row.area) == rollout_area_key(area_name)
                    and rollout_xbox_key(row.related_to_xbox) == target["xbox"]
                    and rollout_record_code_type(row) == "cable"
                    and rollout_code_key(row.cable_code) == rollout_code_key(target["code"])
                    for row in existing_candidates
                )
                if cable_exists:
                    continue
                actual_length = target["cable_length"]
                length_label = f"{actual_length:g}"
                cable_payload = {
                    **common,
                    "ID": allocate_rollout_entry_id(db, counter),
                    "submission_key": cable_key,
                    "item": "Cable",
                    "material type": f"Single-Core Distribution Cable_{length_label}m",
                    "actual": 1,
                    "code_type": "cable",
                    "box code": "",
                    "cable code": target["code"],
                    "Cable route": str(data.cable_route or "Aerial").strip() or "Aerial",
                }
                cable_row, _ = upsert_rollout_record(cable_payload, db)
                created_rows.append(cable_row)
            db.commit()
        except IntegrityError as exc:
            db.rollback()
            raise HTTPException(status_code=409, detail="An installation was saved concurrently. Refresh the map before retrying.") from exc
        except Exception:
            db.rollback()
            raise

    clear_warehouse_cache()
    clear_rollout_db_cache()
    for row in created_rows:
        db.refresh(row)
    return {
        "success": True,
        "replayed": False,
        "changed": len(targets),
        "records": [row_to_record(row) for row in created_rows],
        "summary": rollout_entry_summary_from_db(request, db),
    }


@app.post("/api/warehouse/fiber-map-manager/line")
def fiber_map_manager_toggle_line(data: FiberMapLineToggleIn, request: Request, db: Session = Depends(db_session)):
    program_key = normalize_program(getattr(request.state, "program", DEFAULT_PROGRAM))
    if program_key != DEFAULT_PROGRAM:
        raise HTTPException(status_code=403, detail="Missing-line activation is available only for FTTH")
    user = require_roles(request, "Admin", "Requester")
    actor = user.name or user.username
    current = load_fiber_map_reference(db, program_key)
    area_option = next(
        (row for row in fiber_map_manager_options(db, program_key)["areas"]
         if fiber_map_manager_area_key(row["name"]) == fiber_map_manager_area_key(data.area)),
        None,
    )
    if area_option is None:
        raise HTTPException(status_code=404, detail="Area is not available in the approved map catalog")

    area_name = area_option["name"]
    snapshot = fiber_map_manager_snapshot(current, area_name)
    if not hmac.compare_digest(snapshot["revision"], data.expected_revision):
        raise HTTPException(status_code=409, detail="The map changed. Refresh the options and try again.")

    xbox = rollout_xbox_key(data.xbox)
    hub_match = re.fullmatch(r"H(\d+)", rollout_code_key(data.hub))
    line = fiber_map_manager_line_key(data.line)
    hub = f"H{int(hub_match.group(1))}" if hub_match else ""
    approved_candidate = any(
        row["xbox"] == xbox and row["hub"] == hub and row["line"] == line
        for row in area_option["line_candidates"]
    )
    if not hub or not approved_candidate or not fiber_map_manager_can_add_empty_line(area_name, xbox, hub, line):
        raise HTTPException(status_code=400, detail="This line is not an approved activation candidate")

    already_has_boxes = any(
        fiber_map_manager_box_key(row)[0] == xbox
        and rollout_code_key(first_value(row, "Hub", "hub", default="")) == hub
        and fiber_map_manager_line_key(first_value(row, "Line", "line", default="")) == line
        for row in snapshot["boxes"]
    )
    if already_has_boxes:
        raise HTTPException(status_code=409, detail="This line already has map boxes; no activation is needed")

    states = fiber_map_manager_line_states(db, program_key)
    key = (fiber_map_manager_area_key(area_name), xbox, hub, line)
    current_state = states.get(key, {}).get("enabled", False)
    changed = current_state != data.enabled
    if changed:
        action = "fiber_map_line_enabled" if data.enabled else "fiber_map_line_disabled"
        try:
            log_audit(
                db,
                action,
                "fiber_map_line",
                f"{area_name}:{xbox}:{hub}:{line}",
                actor,
                {"program": program_key, "area": area_name, "xbox": xbox, "hub": hub, "line": line, "enabled": data.enabled},
            )
            db.commit()
        except IntegrityError as exc:
            db.rollback()
            raise HTTPException(status_code=409, detail="Map changed concurrently. Refresh and try again.") from exc
        except Exception:
            db.rollback()
            raise

    return {
        "success": True,
        "changed": changed,
        "area": area_name,
        "xbox": xbox,
        "hub": hub,
        "line": line,
        "enabled": data.enabled,
        "revision": snapshot["revision"],
    }


@app.get("/api/warehouse/fiber-map-reference/version")
def fiber_map_reference_version(request: Request, db: Session = Depends(db_session)):
    current_user(request)
    return JSONResponse({"success": True, "revision": fiber_map_global_version(db)}, headers={"Cache-Control": "no-store"})


@app.post("/api/warehouse/fiber-map-manager/change")
def fiber_map_manager_change(data: FiberMapChangeIn, request: Request, db: Session = Depends(db_session)):
    program_key = normalize_program(getattr(request.state, "program", DEFAULT_PROGRAM))
    user = require_roles(request, "Admin", "Requester") if program_key == DEFAULT_PROGRAM else require_roles(request, "Admin")
    actor = user.name or user.username
    locked_saved_rows = db.query(FiberMapArea).filter(FiberMapArea.program == program_key).with_for_update().all()
    current = load_fiber_map_reference(db, program_key)
    options = fiber_map_manager_options(db, program_key)["areas"]
    area_option = next(
        (row for row in options if fiber_map_manager_area_key(row["name"]) == fiber_map_manager_area_key(data.area)),
        None,
    )
    if area_option is None:
        raise HTTPException(status_code=404, detail="Area is not available in the approved map catalog")
    area_name = area_option["name"]
    snapshot = fiber_map_manager_snapshot(current, area_name)
    if not hmac.compare_digest(snapshot["revision"], data.expected_revision):
        raise HTTPException(status_code=409, detail="The map changed. Refresh the options and review your selection again.")

    selected_keys = [(rollout_xbox_key(row.xbox), rollout_code_key(row.code)) for row in data.selections]
    if len(set(selected_keys)) != len(selected_keys):
        raise HTTPException(status_code=400, detail="A box code was selected more than once")
    area_boxes = list(snapshot["boxes"])
    before_rows = []
    after_rows = []
    if data.action == "delete":
        allowed_by_key = {
            (row["xbox"], rollout_code_key(row["code"])): row
            for row in area_option["active"]
        }
        if any(key not in allowed_by_key for key in selected_keys):
            raise HTTPException(status_code=409, detail="One or more selected boxes are no longer available for this action")
        selected = set(selected_keys)
        before_rows = [row for row in area_boxes if (fiber_map_manager_box_key(row)[0], fiber_map_manager_box_key(row)[1]) in selected]
        if len(before_rows) != len(selected_keys):
            raise HTTPException(status_code=409, detail="The selected box list no longer matches the current map")
        area_boxes = [row for row in area_boxes if row not in before_rows]
    else:
        topology = {
            row["xbox"]: {hub["hub"]: set(hub["lines"]) for hub in row["hubs"]}
            for row in area_option["topology"]
        }
        active_keys = {(fiber_map_manager_box_key(row)[0], fiber_map_manager_box_key(row)[1]) for row in area_boxes}
        area_rows = [row for row in current.get("boxes") or [] if fiber_map_manager_area_key(first_value(row, "Area", "Zone", default="")) == fiber_map_manager_area_key(area_name)]
        seed_rows = [row for row in fiber_map_manager_catalog(db, program_key, current) if fiber_map_manager_area_key(first_value(row, "Area", "Zone", default="")) == fiber_map_manager_area_key(area_name)]
        for selection, key in zip(data.selections, selected_keys):
            code_match = re.fullmatch(r"H(\d+)L(\d+)S([1-5])", key[1])
            if not code_match:
                raise HTTPException(status_code=400, detail="Generated box code must use H-L-S1 to S5 format")
            hub = f"H{int(code_match.group(1))}"
            line = f"L{int(code_match.group(2))}"
            splitter = int(code_match.group(3))
            max_splitter = fiber_map_manager_splitter_limit(area_name)
            if splitter > max_splitter:
                raise HTTPException(status_code=400, detail=f"This area supports splitters S1 to S{max_splitter}")
            if line not in topology.get(key[0], {}).get(hub, set()):
                raise HTTPException(status_code=400, detail="Selected XBOX, hub, and line do not exist in this area's map")
            box_type_key = rollout_norm(selection.box_type)
            if box_type_key not in {"subbox", "endbox"}:
                raise HTTPException(status_code=400, detail="Choose SUB BOX or END BOX")
            if selection.cable_length_m is None or not math.isfinite(selection.cable_length_m) or selection.cable_length_m < 1 or selection.cable_length_m > 100_000:
                raise HTTPException(status_code=400, detail="Cable length must be a positive number no greater than 100,000 m")
            if key in active_keys:
                raise HTTPException(status_code=409, detail="One or more selected boxes are already on the map")
            source = next(
                (row for row in area_rows + seed_rows
                 if rollout_xbox_key(first_value(row, "Related to XBOX", "XBOX", default="")) == key[0]
                 and rollout_code_key(first_value(row, "Hub", "hub", default="")) == hub
                 and fiber_map_manager_line_key(first_value(row, "Line", "line", default="")) == line),
                None,
            )
            if source is None and fiber_map_manager_can_add_empty_line(area_name, key[0], hub, line):
                source = next(
                    (row for row in area_rows + seed_rows
                     if rollout_xbox_key(first_value(row, "Related to XBOX", "XBOX", default="")) == key[0]
                     and rollout_code_key(first_value(row, "Hub", "hub", default="")) == hub),
                    None,
                )
            if source is None:
                raise HTTPException(status_code=409, detail="Map topology changed; reload the options and try again")
            added = json.loads(json.dumps(source))
            length = float(selection.cable_length_m)
            added.update({
                "Area": area_name,
                "Zone": area_name,
                "City": area_option["city"] or str(first_value(source, "City", "city", default="") or ""),
                "Related to XBOX": key[0],
                "Hub": hub,
                "Line": int(line[1:]),
                "Splitter": splitter,
                "Box code": f"{hub}-L{int(line[1:])}-S{splitter}",
                "Box type": "SUB BOX" if box_type_key == "subbox" else "END BOX",
                "Real length m": "",
                "Cable length m": length,
                "Material type": normalize_rollout_cable_material_type(f"Single-Core Distribution Cable_{length}m"),
                "dB": "",
            })
            area_boxes.append(added)
            after_rows.append(added)
            active_keys.add(key)

    area_rows = [row for row in current.get("boxes") or [] if fiber_map_manager_area_key(first_value(row, "Area", "Zone", default="")) == fiber_map_manager_area_key(area_name)]
    city = area_option["city"] or str(first_value(area_rows[0], "City", "city", default="") if area_rows else "")
    matching_saved = [row for row in locked_saved_rows if fiber_map_manager_area_key(row.area) == fiber_map_manager_area_key(area_name)]
    if len(matching_saved) > 1:
        raise HTTPException(status_code=409, detail="Multiple saved maps use this area name; resolve the duplicate before editing")
    saved = matching_saved[0] if matching_saved else None
    area_routes = list(snapshot["routes"])
    if saved is None:
        saved = FiberMapArea(
            program=program_key,
            area=area_name,
            city=city,
            start_date=data.start_date,
            end_date=data.end_date,
            target_users=data.target_users,
            design_data="{}",
            created_by=actor,
        )
        db.add(saved)
    else:
        saved.city = saved.city or city
        saved.start_date = saved.start_date or data.start_date
        saved.end_date = saved.end_date or data.end_date
        if not saved.target_users:
            saved.target_users = data.target_users
    saved.design_data = json.dumps({"boxes": area_boxes, "routes": area_routes}, ensure_ascii=False)
    action_rows = before_rows if data.action == "delete" else after_rows
    try:
        log_audit(
            db,
            f"fiber_map_{data.action}_sub_end_cable",
            "fiber_map_area",
            area_name,
            actor,
            {
                "city": city,
                "program": program_key,
                "codes": [{"xbox": row.xbox, "code": row.code} for row in data.selections],
                "before": action_rows if data.action == "delete" else [],
                "after": action_rows if data.action == "add" else [],
            },
        )
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        raise HTTPException(status_code=409, detail="Map changed concurrently. Refresh and try again.") from exc
    except Exception:
        db.rollback()
        raise
    clear_rollout_db_cache()
    updated = load_fiber_map_reference(db, program_key)
    return {
        "success": True,
        "area": area_name,
        "action": data.action,
        "changed": len(data.selections),
        "revision": fiber_map_manager_snapshot(updated, area_name)["revision"],
    }


@app.get("/api/warehouse/fiber-map-schematic")
def fiber_map_schematic(
    request: Request,
    area: str = "",
    sheet: str = "",
    db: Session = Depends(db_session),
):
    current_user(request)
    program_key = normalize_program(getattr(request.state, "program", DEFAULT_PROGRAM))
    row = (
        db.query(FiberMapSchematic)
        .filter(
            FiberMapSchematic.program == program_key,
            func.lower(FiberMapSchematic.area) == str(area or "").strip().lower(),
            FiberMapSchematic.sheet_name == str(sheet or "").strip(),
        )
        .first()
    )
    if row is None:
        raise HTTPException(status_code=404, detail="Map schematic not found")
    return Response(
        content=row.image_data,
        media_type=row.content_type or "image/png",
        headers={"Cache-Control": "private, max-age=300"},
    )


@app.post("/api/warehouse/area-builder/preview")
async def preview_area_builder(
    request: Request,
    area: str = Form(""),
    city: str = Form(""),
    start_date: str = Form(""),
    end_date: str = Form(""),
    target_users: int = Form(0),
    workbook: UploadFile = File(...),
):
    require_area_builder_access(request)
    if is_single_ran(getattr(request.state, "program", DEFAULT_PROGRAM)):
        raise HTTPException(status_code=400, detail="Area Builder is available for FTTH only")
    area_name, city_name, start, end, users = area_builder_metadata(area, city, start_date, end_date, target_users)
    if not str(workbook.filename or "").lower().endswith(".xlsx"):
        raise HTTPException(status_code=400, detail="Upload an .xlsx workbook")
    contents = await workbook.read()
    payload = build_area_map_from_workbook(contents, area_name, city_name)
    return {
        "success": True,
        "area": {"name": area_name, "city": city_name, "start_date": start, "end_date": end, "target_users": users},
        **payload,
        "schematics": [],
        "preview": {"boxes": payload["boxes"][:12], "routes": payload["routes"][:12]},
    }


@app.post("/api/warehouse/area-builder/publish")
async def publish_area_builder(
    request: Request,
    area: str = Form(""),
    city: str = Form(""),
    start_date: str = Form(""),
    end_date: str = Form(""),
    target_users: int = Form(0),
    confirmed: str = Form(""),
    workbook: UploadFile = File(...),
    db: Session = Depends(db_session),
):
    require_area_builder_access(request)
    program_key = normalize_program(getattr(request.state, "program", DEFAULT_PROGRAM))
    if is_single_ran(program_key):
        raise HTTPException(status_code=400, detail="Area Builder is available for FTTH only")
    if str(confirmed).strip().lower() != "publish":
        raise HTTPException(status_code=400, detail="Confirm publishing before creating the area")
    area_name, city_name, start, end, users = area_builder_metadata(area, city, start_date, end_date, target_users)
    if not str(workbook.filename or "").lower().endswith(".xlsx"):
        raise HTTPException(status_code=400, detail="Upload an .xlsx workbook")
    existing = load_fiber_map_reference(db, program_key)
    if any(rollout_area_key(first_value(row, "Area", "Zone", default="")) == rollout_area_key(area_name) for row in existing.get("boxes") or []):
        raise HTTPException(status_code=409, detail="This area already exists. Use the map editor for changes to an existing area.")
    contents = await workbook.read()
    payload = build_area_map_from_workbook(contents, area_name, city_name)
    actor = request_actor(request)
    saved = FiberMapArea(
        program=program_key,
        area=area_name,
        city=city_name,
        start_date=start,
        end_date=end,
        target_users=users,
        design_data=json.dumps({"boxes": payload["boxes"], "routes": payload["routes"]}, ensure_ascii=False),
        created_by=actor,
    )
    db.add(saved)
    if not any(
        canonical_site_area_name(site.name).casefold() == area_name.casefold()
        for site in db.query(Site).filter(Site.program == program_key).all()
    ):
        db.add(Site(
            program=program_key,
            name=area_name,
            site_inventory_enabled=(program_key == DEFAULT_PROGRAM),
        ))
    log_audit(db, "publish_fiber_map_area", "fiber_map_area", area_name, actor, {"city": city_name, **payload["summary"]})
    db.commit()
    clear_rollout_db_cache()
    return {"success": True, "message": f"{area_name} was published", "area": {"name": area_name, "city": city_name, "start_date": start, "end_date": end, "target_users": users}, "schematics": [], **payload}


def rollout_manual_hub_allowed(area: str, xbox: str, hub_code: str) -> bool:
    area_hubs = ROLLOUT_MANUAL_HUBS.get(rollout_area_key(area), {})
    allowed_hubs = area_hubs.get(rollout_xbox_key(xbox), [])
    return rollout_code_key(hub_code) in {rollout_code_key(code) for code in allowed_hubs}


def rollout_record_code_type(row: RolloutRecord) -> str:
    if str(row.cable_code or "").strip():
        return "cable"
    if str(row.box_code or "").strip():
        return "box"
    return rollout_entry_mode({"item": row.item, "material type": row.material_type})


def next_rollout_entry_id(db: Session) -> str:
    global ROLLOUT_ENTRY_ID_CACHE
    now = time.monotonic()
    if ROLLOUT_ENTRY_ID_CACHE and now - ROLLOUT_ENTRY_ID_CACHE[0] < ROLLOUT_ENTRY_ID_CACHE_TTL:
        return ROLLOUT_ENTRY_ID_CACHE[1]

    highest = 0
    for (record_id,) in db.query(RolloutRecord.record_id).filter(RolloutRecord.record_id.like("RDP-%")).all():
        match = re.match(r"^RDP-(\d+)$", str(record_id or "").strip(), flags=re.I)
        if match:
            highest = max(highest, int(match.group(1)))
    next_id = f"RDP-{highest + 1}"
    ROLLOUT_ENTRY_ID_CACHE = (now, next_id)
    return next_id


def rollout_entry_counter(db: Session) -> RolloutEntryCounter:
    """Lock the shared Field Entry counter for the current transaction."""
    counter = (
        db.query(RolloutEntryCounter)
        .filter(RolloutEntryCounter.name == "field_entry_rdp")
        .with_for_update()
        .first()
    )
    if counter is not None:
        return counter

    highest = 0
    for (record_id,) in db.query(RolloutRecord.record_id).filter(RolloutRecord.record_id.like("RDP-%")).all():
        match = re.match(r"^RDP-(\d+)$", str(record_id or "").strip(), flags=re.I)
        if match:
            highest = max(highest, int(match.group(1)))

    # PostgreSQL and supported SQLite versions both accept this conflict-safe insert.
    db.execute(
        text(
            "INSERT INTO rollout_entry_counters (name, next_value) "
            "VALUES ('field_entry_rdp', :next_value) ON CONFLICT(name) DO NOTHING"
        ),
        {"next_value": highest + 1},
    )
    return (
        db.query(RolloutEntryCounter)
        .filter(RolloutEntryCounter.name == "field_entry_rdp")
        .with_for_update()
        .one()
    )


def allocate_rollout_entry_id(db: Session, counter: RolloutEntryCounter) -> str:
    value = max(int(counter.next_value or 1), 1)
    while db.query(RolloutRecord.id).filter(RolloutRecord.record_id == f"RDP-{value}").first() is not None:
        value += 1
    counter.next_value = value + 1
    db.flush()
    return f"RDP-{value}"


def rollout_entry_summary(rows: list[dict]) -> dict:
    summary = {"cable": 0, "end_box": 0, "sub_box": 0, "hub_box": 0, "xbox": 0}
    for row in rows:
        status = rollout_norm(first_value(row, "staus", "status", default=""))
        if status and status != "done":
            continue
        qty = safe_float(first_value(row, "actual", default=0)) or 0
        if qty <= 0:
            qty = 1
        text_value = rollout_norm(f"{first_value(row, 'item', default='')} {first_value(row, 'material type', default='')}")
        if "cable" in text_value:
            summary["cable"] += qty
        elif "xbox" in text_value:
            summary["xbox"] += qty
        elif "hubbox" in text_value or text_value == "hub":
            summary["hub_box"] += qty
        elif "endbox" in text_value or text_value.startswith("end"):
            summary["end_box"] += qty
        elif "subbox" in text_value or text_value.startswith("sub"):
            summary["sub_box"] += qty
    return summary


def rollout_entry_summary_from_db(request: Request, db: Session) -> dict:
    user = current_user(request)
    query = db.query(
        RolloutRecord.item.label("item"),
        RolloutRecord.material_type.label("material_type"),
        RolloutRecord.status.label("status"),
        func.sum(case((RolloutRecord.actual > 0, RolloutRecord.actual), else_=1.0)).label("actual"),
    )
    if user.role.strip().lower() == "warehouse manager":
        scope = user.warehouse_name or user.name or user.username
        query = query.filter(rollout_scope_sql_clause(scope, db.get_bind().dialect.name))
    rows = query.group_by(RolloutRecord.item, RolloutRecord.material_type, RolloutRecord.status).all()
    return rollout_entry_summary([
        {"item": row.item or "", "material type": row.material_type or "", "status": row.status or "", "actual": float(row.actual or 0)}
        for row in rows
    ])


def rollout_entry_code_states_from_db(
    request: Request,
    db: Session,
    *,
    area: str = "",
    xbox: str = "",
) -> dict[tuple[str, str, str, str], str]:
    has_cable_code = func.trim(func.coalesce(RolloutRecord.cable_code, "")) != ""
    has_box_code = func.trim(func.coalesce(RolloutRecord.box_code, "")) != ""
    code_type = case(
        (has_cable_code, "cable"),
        (has_box_code, "box"),
        else_="",
    )
    code_value = case(
        (has_cable_code, RolloutRecord.cable_code),
        else_=RolloutRecord.box_code,
    )
    query = db.query(
        RolloutRecord.area,
        RolloutRecord.related_to_xbox,
        code_type.label("code_type"),
        code_value.label("code"),
        RolloutRecord.status,
    ).filter(or_(has_cable_code, has_box_code))
    if area:
        area_values = rollout_area_query_values(area)
        query = query.filter(func.lower(func.trim(func.coalesce(RolloutRecord.area, ""))).in_(area_values))
    if xbox:
        query = query.filter(rollout_xbox_filter_clause(RolloutRecord.related_to_xbox, xbox))
    user = current_user(request)
    if user.role.strip().lower() == "warehouse manager":
        scope = user.warehouse_name or user.name or user.username
        query = query.filter(rollout_scope_sql_clause(scope, db.get_bind().dialect.name))
    rows = query.group_by(
        RolloutRecord.area,
        RolloutRecord.related_to_xbox,
        code_type,
        code_value,
        RolloutRecord.status,
    ).all()
    states = {}
    for row in rows:
        if row.code_type not in {"cable", "box"} or not str(row.code or "").strip():
            continue
        key = (
            rollout_area_key(row.area or ""),
            rollout_xbox_key(row.related_to_xbox or ""),
            row.code_type,
            rollout_code_key(row.code),
        )
        status = "done" if rollout_norm(row.status or "") == "done" else "in_progress"
        if status == "done" or key not in states:
            states[key] = status
    return states


def rollout_duplicate_details(row: RolloutRecord) -> dict:
    return {
        "ID": row.record_id,
        "Date": row.date,
        "entry time": row.entry_time,
        "Supervisor Name": row.supervisor_name,
        "team leader": row.team_leader,
        "Area": row.area,
        "Related to XBOX": row.related_to_xbox,
        "item": row.item,
        "material type": row.material_type,
        "staus": row.status,
        "cable code": row.cable_code,
        "box code": row.box_code,
    }


def rollout_duplicate_code_candidates(db: Session, code_column, area: str, xbox: str) -> list[RolloutRecord]:
    dialect_name = db.get_bind().dialect.name
    area_keys = {rollout_norm(value) for value in rollout_area_query_values(area)}
    query = db.query(RolloutRecord).filter(code_column != "")
    if area_keys:
        query = query.filter(rollout_sql_normalized(RolloutRecord.area, dialect_name).in_(area_keys))
    if xbox:
        query = query.filter(rollout_xbox_filter_clause(RolloutRecord.related_to_xbox, xbox))
    return query.all()


def rollout_consumption_movement(db: Session, row: RolloutRecord):
    return (
        db.query(SiteMaterialMovement)
        .filter(
            SiteMaterialMovement.document_type == "rollout_record",
            SiteMaterialMovement.document_id == str(row.id),
            SiteMaterialMovement.event_type == "rollout_consumption_confirmed",
        )
        .first()
    )


def reject_confirmed_rollout_edit(db: Session, row: RolloutRecord) -> None:
    if rollout_consumption_movement(db, row) is not None:
        raise HTTPException(
            status_code=409,
            detail="This Field Entry has confirmed consumption history; use a controlled Site Inventory reversal instead of editing or deleting it",
        )


def upsert_rollout_record(data: dict, db: Session, existing_by_id: dict[str, RolloutRecord] | None = None) -> tuple[RolloutRecord, bool]:
    record_id = stable_rollout_record_id(data)
    row = existing_by_id.get(record_id) if existing_by_id is not None else db.query(RolloutRecord).filter(RolloutRecord.record_id == record_id).first()
    created = row is None
    if row is not None:
        row = db.query(RolloutRecord).filter_by(id=row.id).with_for_update().populate_existing().one()
        if existing_by_id is not None:
            existing_by_id[record_id] = row
        reject_confirmed_rollout_edit(db, row)
    if row is None:
        row = RolloutRecord(record_id=record_id, site_inventory_recorded_at=datetime.now(timezone.utc))
        db.add(row)
        if existing_by_id is not None:
            existing_by_id[record_id] = row

    row.date = str(first_value(data, "Date", "date", default="") or "")
    row.supervisor_name = str(first_value(data, "Supervisor Name", "supervisor_name", default="") or "")
    row.team_leader = str(first_value(data, "team leader", "Team Leader", "team_leader", default="") or "")
    row.area = str(first_value(data, "Area", "area", default="") or "")
    row.city = str(first_value(data, "city", "City", default="") or "")
    row.activity = str(first_value(data, "Activity", "activity", default="") or "")
    row.item = str(first_value(data, "item", "Item", default="") or "")
    row.material_type = normalize_rollout_cable_material_type(
        first_value(data, "material type", "Material Type", "material_type", default="")
    )
    row.mount_type = str(first_value(data, "mount type", "Mount Type", "mount_type", default="") or "")
    row.item_serial = str(first_value(data, "item serial", "Item Serial", "item_serial", default="") or "")
    row.planned_quantity = safe_float(first_value(data, "planed quantity", "planned quantity", "planned_quantity", default=0))
    row.actual = safe_float(first_value(data, "actual", "Actual", default=0))
    row.stock_remaining = safe_float(first_value(data, "stock remaining", "Stock Remaining", "stock_remaining", default=0))
    row.status = str(first_value(data, "staus", "status", "Status", default="") or "")
    row.laser = str(first_value(data, "laser", "Laser", default="") or "")
    row.acceptance = str(first_value(data, "acceptance", "Acceptance", default="") or "")
    row.scan = str(first_value(data, "scan", "Scan", default="") or "")
    row.labeling = str(first_value(data, "labeling", "Labeling", default="") or "")
    row.related_to_xbox = str(first_value(data, "Related to XBOX", "related to xbox", "related_to_xbox", default="") or "")
    row.entry_time = str(first_value(data, "entry time", "Entry Time", "entry_time", default="") or "")
    row.cable_code = str(first_value(data, "cable code", "Cable Code", "cable_code", default="") or "")
    row.box_code = str(first_value(data, "box code", "Box Code", "box_code", default="") or "")
    row.olt = str(first_value(data, "OLT", "olt", default="") or "")
    row.cable_route = str(first_value(data, "Cable route", "Cable Route", "cable_route", default="") or "")
    row.notes = str(first_value(data, "Notes", "notes", default="") or "")
    submission_key = str(first_value(data, "submission_key", default="") or "").strip()
    if submission_key:
        row.submission_key = submission_key
    return row, created


FOUR_CORE_CABLE_NAMES = {
    "EOSDC309I": "4-coreCable_70m",
    "EOSDC309J": "4-coreCable_100m",
    "EOSDC309K": "4-coreCable_150m",
    "EOSDC309L": "4-coreCable_200m",
    "EOSDC309M": "4-coreCable_300m",
    "EOSDC309N": "4-coreCable_500m",
}

PART_NUMBER_BY_SKU = {
    "ITC3103-A1": "52590161",
    "E0SDC309J": "14130BQC-010",
    "E0SDC309K": "#N/A",
    "E0SDC309L": "14130BQC-012",
    "E0SDC309M": "14130BQC",
    "E0SDC309N": "14130BQC-001",
    "E0SDC309I": "14130BQC-009",
    "E00ATB101": "14260372",
    "FAT2810-SE-8-A": "14261299",
    "SSC2814-TM-2": "14261384",
    "SSC2812": "#N/A",
    "FAT2811-SH-4-B": "14261785",
    "ITC3301-P1_03": "52590919",
    "E0SDC309F": "#N/A",
    "ITC2102-P2": "14261388",
    "ITC3301-P1": "52590160",
    "E00DKBA04": "21150804",
    "L05-24VDD": "#N/A",
    "E0SDC030": "14137938-002",
    "E0SDC032": "14137938-004",
    "E0SDC034": "14137938-006",
    "E0SDC035": "14137938-007",
    "E0SDC024": "14137938",
    "E0SDC038": "14137938-011",
    "E0SDC029": "14137938-001",
    "E0SDC2155": "14130ALQ-003",
    "E0SDC2157": "14130ALQ-005",
    "E0SDC2171": "14130ALQ-007",
    "E0SDC2172": "14130ALQ-008",
    "E0SDC2173": "14130ALQ-009",
    "E0SDC2147": "14130ALQ",
    "E0SDC2153": "14130ALQ-001",
    "E0SDC2154": "14130ALQ-002",
    "FAT2810-SS-8-A": "14261298",
    "SSC2814-TM-2U": "14261383",
    "SSC2802-TX-8-B": "14261816",
}


def material_display_name(name: str = "", sku: str = "") -> str:
    sku_key = (sku or "").strip().upper()
    if sku_key in FOUR_CORE_CABLE_NAMES:
        return FOUR_CORE_CABLE_NAMES[sku_key]
    text = (name or "").strip()
    match = re.fullmatch(r"coreCable_(\d+m)-4", text, flags=re.IGNORECASE)
    if match:
        return f"4-coreCable_{match.group(1)}"
    return text


def product_part_number(sku: str = "", explicit: str = "") -> str:
    explicit_value = str(explicit or "").strip()
    if explicit_value:
        return explicit_value
    return PART_NUMBER_BY_SKU.get(str(sku or "").strip().upper(), "")


def validate_material_requisition_part_numbers(
    db: Session, items: list[MaterialRequisitionItemIn], program: str
) -> dict[int, Product]:
    products: dict[int, Product] = {}
    for item in items:
        if not item.product_id:
            raise HTTPException(status_code=400, detail="Choose a material from the catalog for every MR line")
        product = products.get(item.product_id)
        if product is None:
            product = require_product(db, item.product_id, program)
            products[item.product_id] = product
        expected = product_part_number(product.sku, product.part_number)
        submitted = str(item.part_nbr or "").strip()
        if submitted and submitted.casefold() != expected.casefold():
            raise HTTPException(
                status_code=400,
                detail=(
                    f"Part number does not match selected material "
                    f"{product_display_name(product)} (SKU {product.sku}). "
                    f"Expected {expected or 'blank'}; received {submitted}."
                ),
            )
    return products


sync_product_part_numbers()


def product_display_name(product: Product | None) -> str:
    return material_display_name(product.name, product.sku) if product else ""


def product_to_dict(row: Product) -> dict:
    return {
        "id": row.id,
        "program": normalize_program(getattr(row, "program", DEFAULT_PROGRAM)),
        "sku": row.sku,
        "part_number": product_part_number(row.sku, row.part_number),
        "category": row.category,
        "name": material_display_name(row.name, row.sku),
        "item_detail": row.item_detail,
        "vendor": row.vendor,
        "qr_code": row.qr_code,
        "unit": row.unit,
        "tracking_type": row.tracking_type,
        "min_stock": row.min_stock,
        "status": row.status,
    }


def balance_to_dict(row: StockBalance, reserved_quantity: float = 0) -> dict:
    quantity = float(row.quantity or 0)
    reserved = float(reserved_quantity or 0)
    return {
        "program": normalize_program(getattr(row, "program", DEFAULT_PROGRAM)),
        "warehouse_id": row.warehouse_id,
        "warehouse": row.warehouse.name if row.warehouse else "",
        "product_id": row.product_id,
        "sku": row.product.sku if row.product else "",
        "part_number": product_part_number(row.product.sku if row.product else "", row.product.part_number if row.product else ""),
        "product": product_display_name(row.product),
        "unit": row.product.unit if row.product else "",
        "quantity": quantity,
        "reserved_quantity": reserved,
        "available_quantity": max(quantity - reserved, 0),
    }


def technician_balance_to_dict(row: TechnicianBalance) -> dict:
    return {
        "program": normalize_program(getattr(row, "program", DEFAULT_PROGRAM)),
        "technician_id": row.technician_id,
        "technician": row.technician.name if row.technician else "",
        "product_id": row.product_id,
        "sku": row.product.sku if row.product else "",
        "part_number": product_part_number(row.product.sku if row.product else "", row.product.part_number if row.product else ""),
        "product": product_display_name(row.product),
        "unit": row.product.unit if row.product else "",
        "quantity": row.quantity,
    }


def movement_to_dict(row: StockMovement) -> dict:
    return {
        "id": row.id,
        "program": normalize_program(getattr(row, "program", DEFAULT_PROGRAM)),
        "type": row.movement_type,
        "reference": row.reference,
        "warehouse": row.warehouse.name if row.warehouse else "",
        "technician": row.technician.name if row.technician else "",
        "sku": row.product.sku if row.product else "",
        "product": product_display_name(row.product),
        "quantity": row.quantity,
        "serial_number": row.serial_number,
        "created_by": row.created_by,
        "created_at": row.created_at.isoformat() if row.created_at else "",
    }


def scan_log_to_dict(row: MaterialScanLog) -> dict:
    requisition = row.requisition
    product = row.product
    warehouse = row.warehouse
    return {
        "id": row.id,
        "program": normalize_program(getattr(row, "program", DEFAULT_PROGRAM)),
        "material_requisition_id": row.material_requisition_id,
        "mr_order": requisition.order_number if requisition else "Stock Scan",
        "mr_status": requisition.status if requisition else row.status,
        "site_id": canonical_mr_history_area(requisition.site_id) if requisition else "",
        "site_address": requisition.site_address if requisition else "",
        "warehouse_id": row.warehouse_id,
        "warehouse": warehouse.name if warehouse else "",
        "product_id": row.product_id,
        "sku": product.sku if product else "",
        "material": product_display_name(product),
        "scan_code": row.scan_code,
        "serial_number": row.serial_number,
        "match_type": row.match_type,
        "status": row.status,
        "scanned_by": row.scanned_by,
        "note": row.note,
        "created_at": row.created_at.isoformat() if row.created_at else "",
    }


def receive_order_to_dict(row: ReceiveOrder) -> dict:
    items = []
    for item in row.items:
        product = item.product
        items.append(
            {
                "product_id": item.product_id,
                "sku": product.sku if product else "",
                "part_number": product_part_number(product.sku if product else "", product.part_number if product else ""),
                "name": product_display_name(product),
                "unit": product.unit if product else "",
                "qr_code": product.qr_code if product else "",
                "quantity": item.quantity,
                "serial_number": item.serial_number,
            }
        )
    return {
        "id": row.id,
        "program": normalize_program(getattr(row, "program", DEFAULT_PROGRAM)),
        "order_number": row.order_number,
        "receipt_date": row.receipt_date,
        "invoice_number": row.invoice_number,
        "invoice_file_name": row.invoice_file_name,
        "has_invoice_file": bool(row.has_invoice_file),
        "supplier": row.supplier,
        "warehouse_id": row.warehouse_id,
        "warehouse": row.warehouse.name if row.warehouse else "",
        "status": row.status,
        "created_by": row.created_by,
        "created_at": row.created_at.isoformat() if row.created_at else "",
        "items": items,
    }


def receive_order_header_to_dict(row: ReceiveOrder) -> dict:
    return {
        "id": row.id,
        "program": normalize_program(getattr(row, "program", DEFAULT_PROGRAM)),
        "order_number": row.order_number,
        "receipt_date": row.receipt_date,
        "invoice_number": row.invoice_number,
        "invoice_file_name": row.invoice_file_name,
        "has_invoice_file": bool(row.has_invoice_file),
        "supplier": row.supplier,
        "warehouse_id": row.warehouse_id,
        "warehouse": row.warehouse.name if row.warehouse else "",
        "status": row.status,
        "created_by": row.created_by,
        "created_at": row.created_at.isoformat() if row.created_at else "",
        "items": [],
    }


def requisition_to_dict(row: MaterialRequisition) -> dict:
    return {
        "id": row.id,
        "program": normalize_program(getattr(row, "program", DEFAULT_PROGRAM)),
        "order_number": row.order_number,
        "creation_date": row.creation_date,
        "warehouse_id": row.warehouse_id,
        "warehouse": row.warehouse.name if row.warehouse else "",
        "entity": row.entity,
        "project_name": row.project_name,
        "site_id": canonical_mr_history_area(row.site_id),
        "site_address": row.site_address,
        "wo_no": row.wo_no,
        "product_domain": row.product_domain,
        "team_leader": row.team_leader,
        "receiver_tel": row.receiver_tel,
        "request_shipment_time": row.request_shipment_time,
        "request_arrived_site_time": row.request_arrived_site_time,
        "requester_name": row.requester_name,
        "requester_title": row.requester_title,
        "requester_signature": row.requester_signature,
        "requester_date": row.requester_date,
        "requester_comment": row.requester_comment,
        "receiver_name": row.receiver_name,
        "receiver_title": row.receiver_title,
        "receiver_signature": row.receiver_signature,
        "receiver_date": row.receiver_date,
        "receiver_comment": row.receiver_comment,
        "return_reason": row.return_reason,
        "status": row.status,
        "created_by": row.created_by,
        "created_at": row.created_at.isoformat() if row.created_at else "",
        "items": [
            {
                "id": item.id,
                "line_no": item.line_no,
                "product_id": item.product_id,
                "part_nbr": item.part_nbr,
                "model": item.model,
                "description": item.description,
                "vendor": item.vendor,
                "uom": item.uom,
                "quantity": item.quantity,
                "remark": item.remark,
            }
            for item in row.items
        ],
    }


def issue_material_requisition_row(db: Session, row: MaterialRequisition, actor: str = "") -> str:
    program_key = normalize_program(getattr(row, "program", DEFAULT_PROGRAM))
    db.flush()
    row = (
        db.query(MaterialRequisition)
        .filter(MaterialRequisition.id == row.id, MaterialRequisition.program == program_key)
        .with_for_update()
        .populate_existing()
        .first()
    )
    if row is None:
        raise HTTPException(status_code=404, detail="Material requisition not found")
    if row.status == "issued":
        raise HTTPException(status_code=400, detail="Material requisition is already issued")
    if row.status not in {"approved", "signed"}:
        raise HTTPException(status_code=400, detail="MR must be approved before warehouse issue")
    if not (row.receiver_name or "").strip():
        raise HTTPException(status_code=400, detail="Approver Name is required before warehouse issue")

    site_inventory_enabled = site_inventory_integration_enabled(
        "SITE_INVENTORY_MR_ENABLED", program_key, normalize_program
    )

    items = (
        db.query(MaterialRequisitionItem)
        .filter(MaterialRequisitionItem.requisition_id == row.id)
        .order_by(MaterialRequisitionItem.id.asc())
        .with_for_update()
        .all()
    )
    site, prepared_items = (None, [])
    if items and site_inventory_enabled:
        site, prepared_items = prepare_material_requisition_issue(
            db, program_key, row.site_id, items
        )
        if site is None:
            site_inventory_enabled = False
    if items and not site_inventory_enabled:
        prepared_items = []
        for item in items:
            product = db.query(Product).filter(
                Product.id == item.product_id, Product.program == program_key
            ).first()
            if product is None:
                raise HTTPException(status_code=404, detail="A material requisition item has no valid product")
            prepared_items.append((item, product, item.quantity, product.unit))

    technician_name = (row.team_leader or row.requester_name or row.receiver_name or "").strip()
    technician = db.query(Technician).filter(Technician.name == technician_name, Technician.program == program_key).first()
    if technician is None:
        technician = Technician(program=program_key, name=technician_name, phone=row.receiver_tel)
        db.add(technician)
        db.flush()

    issued_by = actor.strip() or row.created_by or "warehouse"
    issue = IssueOrder(
        program=program_key,
        order_number=next_number(db, IssueOrder, "MR-ISS"),
        warehouse_id=row.warehouse_id,
        technician_id=technician.id,
        status="confirmed",
        created_by=issued_by,
    )
    db.add(issue)
    db.flush()

    for item, product, quantity, unit in prepared_items:
        balance = locked_stock_balance(db, row.warehouse_id, item.product_id, program_key)
        if balance.quantity < item.quantity:
            warehouse_name = row.warehouse.name if row.warehouse else str(row.warehouse_id)
            material_name = product_display_name(product) or product.sku or f"product {product.id}"
            raise HTTPException(
                status_code=400,
                detail=(
                    f"Insufficient stock for {material_name} in {warehouse_name}. "
                    f"Requested {item.quantity}, available {balance.quantity}."
                ),
            )
        balance.quantity -= item.quantity
        technician_balance(db, technician.id, item.product_id, program_key).quantity += item.quantity
        db.add(IssueOrderItem(issue_order_id=issue.id, product_id=item.product_id, quantity=item.quantity, serial_number=""))
        db.add(
            StockMovement(
                program=program_key,
                movement_type="issue_to_technician",
                product_id=item.product_id,
                warehouse_id=row.warehouse_id,
                technician_id=technician.id,
                quantity=-item.quantity,
                reference=row.order_number,
                note="Issued from material requisition",
                created_by=issued_by,
            )
        )
        if site_inventory_enabled:
            post_material_requisition_site_movement(
                db,
                program=program_key,
                site_id=site.id,
                requisition_id=row.id,
                order_number=row.order_number,
                line_id=item.id,
                product_id=product.id,
                quantity=quantity,
                uom=unit,
                actor=issued_by,
                effective_date=local_today(),
            )

    row.status = "issued"
    log_audit(db, "issue_material_requisition", "material_requisition", row.order_number, issued_by, {"issue_order": issue.order_number})
    return issue.order_number


def material_requisition_has_issue_history(db: Session, row: MaterialRequisition) -> bool:
    program_key = normalize_program(getattr(row, "program", DEFAULT_PROGRAM))
    has_site_issue = db.query(SiteMaterialMovement.id).filter(
        SiteMaterialMovement.program == program_key,
        SiteMaterialMovement.document_type == "material_requisition",
        SiteMaterialMovement.document_id == str(row.id),
    ).first() is not None
    has_warehouse_issue = db.query(StockMovement.id).filter(
        StockMovement.program == program_key,
        StockMovement.reference == row.order_number,
        StockMovement.movement_type == "issue_to_technician",
    ).first() is not None
    has_issue_audit = db.query(AuditLog.id).filter(
        AuditLog.action == "issue_material_requisition",
        AuditLog.entity_type == "material_requisition",
        AuditLog.entity_id == row.order_number,
    ).first() is not None
    return has_site_issue or has_warehouse_issue or has_issue_audit


def delete_material_requisition_row(db: Session, row: MaterialRequisition, actor: str = "admin") -> dict:
    program_key = normalize_program(getattr(row, "program", DEFAULT_PROGRAM))
    has_site_inventory_history = db.query(SiteMaterialMovement.id).filter(
        SiteMaterialMovement.program == program_key,
        SiteMaterialMovement.document_type == "material_requisition",
        SiteMaterialMovement.document_id == str(row.id),
    ).first() is not None
    site_inventory_mr_enabled = site_inventory_integration_enabled(
        "SITE_INVENTORY_MR_ENABLED", program_key, normalize_program
    )
    has_legacy_issue = (
        str(row.status or "").strip().lower() == "issued"
        or material_requisition_has_issue_history(db, row)
    )
    if has_site_inventory_history or (site_inventory_mr_enabled and has_legacy_issue):
        raise HTTPException(
            status_code=409,
            detail=(
                "An issued or inventory-posted material requisition cannot be hard-deleted. "
                "Use a controlled reversal/void workflow; inventory history must be preserved."
            ),
        )

    if program_key == SINGLE_RAN_PROGRAM:
        db.query(SrMaterialRequisitionSignedCopy).filter(
            SrMaterialRequisitionSignedCopy.requisition_id == row.id
        ).delete(synchronize_session=False)
    restored = 0.0
    movements = (
        db.query(StockMovement)
        .filter(StockMovement.reference == row.order_number, StockMovement.movement_type == "issue_to_technician", StockMovement.program == program_key)
        .all()
    )
    for movement in movements:
        qty = abs(movement.quantity or 0)
        if movement.warehouse_id and movement.product_id:
            stock_balance(db, movement.warehouse_id, movement.product_id, program_key).quantity += qty
            restored += qty
        if movement.technician_id and movement.product_id:
            tech_balance = technician_balance(db, movement.technician_id, movement.product_id, program_key)
            tech_balance.quantity = max(0, (tech_balance.quantity or 0) - qty)
        db.delete(movement)

    issue_numbers: set[str] = set()
    audits = (
        db.query(AuditLog)
        .filter(
            AuditLog.action == "issue_material_requisition",
            AuditLog.entity_type == "material_requisition",
            AuditLog.entity_id == row.order_number,
        )
        .all()
    )
    for audit in audits:
        try:
            details = json.loads(audit.details or "{}")
        except Exception:
            details = {}
        issue_order = str(details.get("issue_order") or "").strip()
        if issue_order:
            issue_numbers.add(issue_order)
    if issue_numbers:
        for issue in db.query(IssueOrder).filter(IssueOrder.order_number.in_(issue_numbers)).all():
            db.delete(issue)

    db.query(MaterialScanLog).filter(MaterialScanLog.material_requisition_id == row.id).delete(synchronize_session=False)
    order_number = row.order_number
    status = row.status
    db.delete(row)
    log_audit(
        db,
        "delete_material_requisition",
        "material_requisition",
        order_number,
        actor or "admin",
        {"status": status, "restored_quantity": restored, "deleted_issue_orders": sorted(issue_numbers)},
    )
    clear_warehouse_cache()
    return {"order_number": order_number, "restored_quantity": restored, "deleted_issue_orders": sorted(issue_numbers)}


@app.get("/")
def home():
    return FileResponse("static/materials_inventory.html", headers={"Cache-Control": "no-store"})


@app.get("/rollout")
def rollout_home():
    return FileResponse("static/ftth_rollout.html", headers={"Cache-Control": "no-store"})


@app.get("/warehouse")
def warehouse_home():
    return FileResponse("static/materials_inventory.html", headers={"Cache-Control": "no-store"})


@app.post("/api/auth/login")
def login(data: LoginIn, response: Response, db: Session = Depends(db_session)):
    key = data.username.strip().lower()
    program_key = normalize_program(data.program)
    try:
        db_user = (
            db.query(AppUser)
            .filter(func.lower(AppUser.username) == key, AppUser.status == "active")
            .all()
        )
        user = next(
            (
                row
                for row in db_user
                if app_user_matches_program(row, program_key) and verify_password(data.password, row.password_hash)
            ),
            None,
        )
        if user:
            if user.password_hash and not is_bcrypt_hash(user.password_hash):
                user.password_hash = hash_password(data.password)
                db.commit()
            token, csrf_token = create_app_session(db, user, program_key)
            response.set_cookie(key=SESSION_COOKIE_NAME, value=token, max_age=SESSION_TTL_HOURS * 60 * 60, httponly=True, secure=SESSION_COOKIE_SECURE, samesite="lax", path="/")
            return {"success": True, "user": session_user_payload(user, program_key), "csrf_token": csrf_token}

        deleted_fallback = (
            db.query(AppUser)
            .filter(func.lower(AppUser.username) == key, AppUser.status == "inactive")
            .all()
        )
        if any(
            not is_admin_role(row.role)
            and app_user_matches_program(row, program_key)
            and verify_password(data.password, row.password_hash)
            for row in deleted_fallback
        ):
            raise HTTPException(status_code=401, detail="Invalid username or password")
    except HTTPException:
        raise
    except Exception:
        db.rollback()

    raise HTTPException(status_code=401, detail="Invalid username or password")


@app.get("/api/auth/me")
def current_session(request: Request):
    return {"success": True, "user": session_user_payload(current_user(request), request.state.session_program), "csrf_token": request.state.csrf_token}


@app.post("/api/auth/heartbeat")
def heartbeat(request: Request, db: Session = Depends(db_session)):
    token = request.cookies.get(SESSION_COOKIE_NAME, "")
    if not token:
        raise HTTPException(status_code=401, detail="Authentication required")
    db.query(AppSession).filter(AppSession.token_hash == session_token_hash(token)).update(
        {AppSession.last_seen_at: datetime.now(timezone.utc)},
        synchronize_session=False,
    )
    db.commit()
    return {"success": True}


@app.get("/api/auth/active-users")
def active_users(request: Request):
    require_roles(request, "Admin")
    now = datetime.now(timezone.utc)
    cutoff = now - timedelta(seconds=ACTIVE_USER_WINDOW_SECONDS)
    latest_by_user: dict[tuple[str, str], dict] = {}
    for program_key, session_factory in all_sessionmakers():
        with session_factory() as db:
            rows = (
                db.query(AppSession)
                .options(joinedload(AppSession.user))
                .filter(
                    AppSession.expires_at > now,
                    AppSession.last_seen_at >= cutoff,
                )
                .all()
            )
            for session in rows:
                user = session.user
                if user is None or user.status != "active":
                    continue
                key = (user.username.strip().lower(), normalize_program(session.program))
                current = latest_by_user.get(key)
                if current and current["last_seen_at"] >= session.last_seen_at:
                    continue
                latest_by_user[key] = {
                    "name": user.name or user.username,
                    "username": user.username,
                    "role": user.role,
                    "program": normalize_program(session.program),
                    "last_seen_at": session.last_seen_at.isoformat() if session.last_seen_at else "",
                }
    users = sorted(latest_by_user.values(), key=lambda row: (row["name"].lower(), row["program"]))
    return {"success": True, "count": len(users), "users": users}


@app.post("/api/auth/logout")
def logout(request: Request, response: Response, db: Session = Depends(db_session)):
    clear_app_session(db, request.cookies.get(SESSION_COOKIE_NAME, ""))
    response.delete_cookie(key=SESSION_COOKIE_NAME, path="/")
    return {"success": True}


def requisition_header_to_dict(row: MaterialRequisition) -> dict:
    return {
        "id": row.id,
        "program": normalize_program(getattr(row, "program", DEFAULT_PROGRAM)),
        "order_number": row.order_number,
        "creation_date": row.creation_date,
        "warehouse_id": row.warehouse_id,
        "warehouse": row.warehouse.name if row.warehouse else "",
        "entity": row.entity,
        "project_name": row.project_name,
        "site_id": canonical_mr_history_area(row.site_id),
        "site_address": row.site_address,
        "wo_no": row.wo_no,
        "product_domain": row.product_domain,
        "team_leader": row.team_leader,
        "receiver_tel": row.receiver_tel,
        "request_shipment_time": row.request_shipment_time,
        "request_arrived_site_time": row.request_arrived_site_time,
        "requester_name": row.requester_name,
        "requester_title": row.requester_title,
        "requester_date": row.requester_date,
        "requester_comment": row.requester_comment,
        "receiver_name": row.receiver_name,
        "receiver_title": row.receiver_title,
        "receiver_date": row.receiver_date,
        "receiver_comment": row.receiver_comment,
        "return_reason": row.return_reason,
        "status": row.status,
        "created_by": row.created_by,
        "created_at": row.created_at.isoformat() if row.created_at else "",
        "items": [],
    }


def user_can_view_requisition(
    row: MaterialRequisition,
    viewer: str = "",
    role: str = "",
    requester_identity: str = "",
    manager_can_request: bool = False,
) -> bool:
    role_key = normalize_usage_key(role)
    viewer_key = normalize_usage_key(viewer)
    if role_key in {"admin", "management"}:
        return True
    if role_key == "warehousemanager":
        requester_key = normalize_usage_key(requester_identity)
        owns_request = manager_can_request and bool(requester_key) and normalize_usage_key(row.created_by) == requester_key
        manages_warehouse_request = row.status in {"approved", "signed", "issued"} and warehouse_manager_handles_mr(viewer, row)
        return owns_request or manages_warehouse_request
    if role_key in {"approval", "approver"}:
        return row.status == "pending_approval" or normalize_usage_key(row.receiver_name) == viewer_key
    if role_key == "requester":
        return normalize_usage_key(row.requester_name) == viewer_key or normalize_usage_key(row.created_by) == viewer_key
    return normalize_usage_key(row.created_by) == viewer_key


def user_can_view_transfer(row: MaterialTransfer, viewer: str = "", role: str = "") -> bool:
    role_key = normalize_usage_key(role)
    viewer_key = normalize_usage_key(viewer)
    if role_key in {"admin", "management"}:
        return True
    if role_key == "warehousemanager":
        return warehouse_scope_matches(viewer, row.from_warehouse.name if row.from_warehouse else "") or warehouse_scope_matches(
            viewer, row.to_warehouse.name if row.to_warehouse else ""
        )
    if role_key in {"approval", "approver"}:
        return row.status == "pending_approval" or normalize_usage_key(row.approver_name) == viewer_key
    if role_key == "requester":
        return normalize_usage_key(row.requester_name) == viewer_key or normalize_usage_key(row.created_by) == viewer_key
    return normalize_usage_key(row.created_by) == viewer_key


def canonical_area_name(value: str) -> str:
    text_value = canonical_site_area_name(value)
    key = normalize_usage_key(text_value)
    if key in {"awladbaeo", "awladbaeoo", "awladbauo", "awladbaeou"}:
        return "Awlad Baeoo"
    if key in {"haydamascus", "haydemascus", "haydemashq"}:
        return "Hay Demascus"
    if key in {"maqawba", "magawba"}:
        return "Maqawba"
    if key in {"mansoura", "almansoura"}:
        return "Al-Mansoura"
    if key in {"hayalandalusz3", "hayalandaluszone3"}:
        return "Hay Al Andalus Z3"
    if key in {"hayandalus", "hayalandalus", "hayalandalusz2", "hayalandaluszone2"}:
        return "Hay Al Andalus Z2"
    return text_value


def canonical_rollout_usage_area(value: str) -> str:
    if normalize_usage_key(value) in {"berawtaleem", "albera"}:
        return "Bera W Taleem"
    return canonical_area_name(value)


def rollout_usage_area_aliases(value: str) -> set[str]:
    key = normalize_usage_key(canonical_rollout_usage_area(value))
    aliases = {
        "awladbaeoo": {"awladbaeo", "awladbaeoo", "awladbauo", "awladbaeou"},
        "berawtaleem": {"berawtaleem", "albera"},
        "haydemascus": {"haydemascus", "haydamascus", "haydemashq"},
        "maqawba": {"maqawba", "magawba"},
        "almansoura": {"mansoura", "almansoura"},
        "hayalandaluszone2": {"hayalandalus", "hayandalus", "hayalandalusz2", "hayalandaluszone2"},
        "hayalandaluszone3": {"hayalandalusz3", "hayalandaluszone3"},
    }
    return {key} | aliases.get(key, set())


def canonical_mr_history_area(value: str) -> str:
    text_value = str(value or "").strip()
    if normalize_usage_key(text_value) in {"berawtaleem", "albera"}:
        return "Bera W Taleem"
    return canonical_area_name(text_value)


def requisition_history_row_to_dict(row: MaterialRequisition) -> dict:
    item_count = len(row.items or [])
    total_quantity = sum(float(item.quantity or 0) for item in row.items)
    materials = [item.description for item in row.items if str(item.description or "").strip()]
    return {
        "id": row.id,
        "program": normalize_program(getattr(row, "program", DEFAULT_PROGRAM)),
        "order_number": row.order_number,
        "creation_date": row.creation_date,
        "warehouse": row.warehouse.name if row.warehouse else "",
        "warehouse_id": row.warehouse_id,
        "site_id": canonical_mr_history_area(row.site_id),
        "site_address": row.site_address,
        "requester_name": row.requester_name,
        "team_leader": row.team_leader,
        "receiver_name": row.receiver_name,
        "status": row.status,
        "entity": row.entity,
        "project_name": row.project_name,
        "product_domain": row.product_domain,
        "created_by": row.created_by,
        "item_count": item_count,
        "total_quantity": total_quantity,
        "materials": materials,
        "materials_text": ", ".join(materials),
    }


def requisition_history_payload(
    db: Session,
    warehouse: str = "",
    area: str = "",
    technician: str = "",
    requester: str = "",
    status: str = "",
    date_from: str = "",
    date_to: str = "",
    viewer: str = "",
    role: str = "",
    requester_identity: str = "",
    manager_can_request: bool = False,
    program: str = DEFAULT_PROGRAM,
) -> dict:
    program_key = normalize_program(program)
    rows = (
        db.query(MaterialRequisition)
        .options(joinedload(MaterialRequisition.warehouse), selectinload(MaterialRequisition.items))
        .filter(MaterialRequisition.program == program_key)
        .order_by(MaterialRequisition.id.desc())
        .all()
    )
    visible_rows = [row for row in rows if user_can_view_requisition(row, viewer, role, requester_identity, manager_can_request)]
    options = {
        "warehouses": sorted({str(row.warehouse.name if row.warehouse else "").strip() for row in visible_rows if str(row.warehouse.name if row.warehouse else "").strip()}),
        "areas": sorted({canonical_mr_history_area(row.site_id) for row in visible_rows if str(row.site_id or "").strip()}),
        "technicians": sorted({str(row.team_leader or "").strip() for row in visible_rows if str(row.team_leader or "").strip()}),
        "requesters": sorted({str(row.requester_name or "").strip() for row in visible_rows if str(row.requester_name or "").strip()}),
        "statuses": sorted({str(row.status or "").strip() for row in visible_rows if str(row.status or "").strip()}),
    }

    def match_filter(value: str, target: str) -> bool:
        if not value:
            return True
        return normalize_usage_key(target) == normalize_usage_key(value)

    filtered_rows = []
    for row in visible_rows:
        if not match_filter(warehouse, row.warehouse.name if row.warehouse else ""):
            continue
        if not match_filter(area, canonical_mr_history_area(row.site_id)):
            continue
        if not match_filter(technician, row.team_leader):
            continue
        if not match_filter(requester, row.requester_name):
            continue
        if not match_filter(status, row.status):
            continue
        creation_date = str(row.creation_date or "").strip()
        if date_from and creation_date and creation_date < date_from:
            continue
        if date_to and creation_date and creation_date > date_to:
            continue
        if (date_from or date_to) and not creation_date:
            continue
        filtered_rows.append(row)

    items_total = sum(len(row.items or []) for row in filtered_rows)
    quantity_total = sum(sum(float(item.quantity or 0) for item in row.items) for row in filtered_rows)
    return {
        "rows": [requisition_history_row_to_dict(row) for row in filtered_rows],
        "summary": {
            "mr_count": len(filtered_rows),
            "item_count": items_total,
            "total_quantity": quantity_total,
        },
        "options": options,
    }


def transfer_to_dict(row: MaterialTransfer, include_items: bool = True) -> dict:
    items = []
    if include_items:
        items = [
            {
                "id": item.id,
                "line_no": item.line_no,
                "product_id": item.product_id,
                "part_nbr": item.part_nbr,
                "description": item.description,
                "vendor": str(item.product.vendor or "").strip() if item.product else "",
                "uom": item.uom,
                "quantity": item.quantity,
                "remark": item.remark,
            }
            for item in row.items
        ]
    return {
        "id": row.id,
        "program": normalize_program(getattr(row, "program", DEFAULT_PROGRAM)),
        "transfer_number": row.transfer_number,
        "transfer_date": row.transfer_date,
        "from_warehouse_id": row.from_warehouse_id,
        "from_warehouse": row.from_warehouse.name if row.from_warehouse else "",
        "to_warehouse_id": row.to_warehouse_id,
        "to_warehouse": row.to_warehouse.name if row.to_warehouse else "",
        "reference_no": row.reference_no,
        "reason": row.reason,
        "requester_name": row.requester_name,
        "requester_title": row.requester_title,
        "approver_name": row.approver_name,
        "approver_title": row.approver_title,
        "approver_date": row.approver_date,
        "approver_comment": row.approver_comment,
        "receiver_name": row.receiver_name,
        "receiver_date": row.receiver_date,
        "receiver_comment": row.receiver_comment,
        "status": row.status,
        "created_by": row.created_by,
        "created_at": row.created_at.isoformat() if row.created_at else "",
        "items": items,
    }


def material_return_to_dict(row: MaterialReturn, include_items: bool = True) -> dict:
    items = []
    if include_items:
        items = []
        for item in row.items:
            serial_number, display_remark = decode_sr_damage_remark(item.remark)
            items.append({
                "id": item.id,
                "line_no": item.line_no,
                "product_id": item.product_id,
                "part_nbr": item.part_nbr,
                "description": item.description,
                "uom": item.uom,
                "quantity": item.quantity,
                "condition": item.condition,
                "serial_number": serial_number,
                "remark": display_remark,
            })
    return {
        "id": row.id,
        "program": normalize_program(getattr(row, "program", DEFAULT_PROGRAM)),
        "return_number": row.return_number,
        "return_date": row.return_date,
        "site_id": canonical_mr_history_area(row.site_id),
        "site_address": row.site_address,
        "warehouse_id": row.warehouse_id,
        "warehouse": row.warehouse.name if row.warehouse else "",
        "returned_by": row.returned_by,
        "received_by": row.received_by,
        "reason": row.reason,
        "material_status": row.sr_material_status.status if is_single_ran(getattr(row, "program", DEFAULT_PROGRAM)) and row.sr_material_status else "",
        "status": row.status,
        "created_by": row.created_by,
        "created_at": row.created_at.isoformat() if row.created_at else "",
        "items": items,
    }


@app.get("/api/auth/users")
def list_app_users(request: Request, program: str = DEFAULT_PROGRAM, db: Session = Depends(db_session)):
    require_roles(request, "Admin")
    program_key = normalize_program(program)
    try:
        db_query = db.query(AppUser).filter(AppUser.status == "active")
        if is_single_ran(program_key):
            db_query = db_query.filter(AppUser.program == program_key, AppUser.role != "Admin")
        else:
            db_query = db_query.filter(or_(AppUser.program == program_key, AppUser.role == "Admin"))
        db_rows = db_query.order_by(AppUser.id.asc()).all()
        db_users = [serialize_app_user(row) for row in db_rows]
        seen = {app_user_key(row.username, row.role) for row in db_rows}
        deleted = {
            app_user_key(row.username, row.role)
            for row in db.query(AppUser).filter(AppUser.status == "inactive", AppUser.program == program_key).all()
        }
    except Exception:
        db.rollback()
        db_users = []
        seen = set()
        deleted = set()
    fallback_users = [
        serialize_app_user(row, fallback=True)
        for row in APP_USERS
        if not is_single_ran(program_key)
        and app_user_matches_program(row, program_key)
        if app_user_key(row["username"], row["role"]) not in seen
        and app_user_key(row["username"], row["role"]) not in deleted
    ]
    return {
        "success": True,
        "users": db_users + fallback_users,
    }


@app.post("/api/auth/users")
def create_app_user(data: AppUserIn, request: Request, db: Session = Depends(db_session)):
    require_roles(request, "Admin")
    username = data.username.strip()
    password = data.password.strip()
    role = data.role.strip()
    program_key = normalize_program(data.program)
    if not username:
        raise HTTPException(status_code=400, detail="User is required")
    filters = [
        func.lower(AppUser.username) == username.lower(),
        AppUser.role == role,
        AppUser.status == "active",
    ]
    if not is_admin_role(role):
        filters.append(AppUser.program == program_key)
    existing = (
        db.query(AppUser)
        .filter(*filters)
        .first()
    )
    if existing:
        existing.name = data.name.strip() or username
        existing.email = data.email.strip()
        existing.warehouse_name = data.warehouse_name.strip()
        existing.can_request_materials = bool(data.can_request_materials) and role.strip().lower() == "warehouse manager"
        if password:
            existing.password_hash = hash_password(password)
        user = existing
    else:
        fallback = fallback_user_template(username, role)
        password_hash = hash_password(password) if password else (fallback["password_hash"] if fallback else "")
        if not password_hash:
            raise HTTPException(status_code=400, detail="Password is required")
        user = AppUser(
            program=DEFAULT_PROGRAM if is_admin_role(role) else program_key,
            username=username,
            name=data.name.strip() or username,
            role=role,
            email=data.email.strip(),
            warehouse_name=data.warehouse_name.strip(),
            can_request_materials=bool(data.can_request_materials) and role.strip().lower() == "warehouse manager",
            password_hash=password_hash,
            status="active",
        )
        db.add(user)
    db.commit()
    db.refresh(user)
    return {
        "success": True,
        "user": serialize_app_user(user),
    }


@app.post("/api/auth/users/delete")
def delete_app_user(data: AppUserDeleteIn, request: Request, db: Session = Depends(db_session)):
    require_roles(request, "Admin")
    username = data.username.strip()
    role = data.role.strip()
    program_key = normalize_program(data.program)
    if not username or not role:
        raise HTTPException(status_code=400, detail="User and role are required")
    filters = [
        func.lower(AppUser.username) == username.lower(),
        AppUser.role == role,
        AppUser.status == "active",
    ]
    if not is_admin_role(role):
        filters.append(AppUser.program == program_key)
    user = db.query(AppUser).filter(*filters).first()
    if user:
        user.status = "inactive"
    else:
        fallback = fallback_user_template(username, role)
        if not fallback or is_single_ran(program_key):
            raise HTTPException(status_code=404, detail="User not found")
        db.add(
            AppUser(
                program=DEFAULT_PROGRAM,
                username=username,
                name=fallback.get("name") or username,
                role=role,
                email=fallback.get("email", ""),
                warehouse_name=fallback.get("warehouse_name", ""),
                password_hash=fallback["password_hash"],
                status="inactive",
            )
        )
    db.commit()
    return {"success": True}


@app.get("/api/records")
def list_records(
    request: Request,
    page: int = 1,
    page_size: int = 100,
    search: str = "",
    area: str = "",
    city: str = "",
    status: str = "",
    item: str = "",
    team_leader: str = "",
    date_from: str = "",
    date_to: str = "",
    db: Session = Depends(db_session),
):
    page = max(int(page or 1), 1)
    page_size = min(max(int(page_size or 100), 1), 500)
    query = rollout_record_query(
        request,
        db,
        search=search,
        area=area,
        city=city,
        status=status,
        item=item,
        team_leader=team_leader,
        date_from=date_from,
        date_to=date_to,
    )
    total = query.order_by(None).count()
    rows = (
        query.order_by(RolloutRecord.id.desc())
        .offset((page - 1) * page_size)
        .limit(page_size)
        .all()
    )
    return {
        "success": True,
        "records": [row_to_record(row) for row in rows],
        **rollout_page_metadata(total, page, page_size),
    }


@app.post("/api/records")
def save_record(data: dict, request: Request, db: Session = Depends(db_session)):
    require_roles(request, "Admin", "Management", "Requester")
    data["program"] = request.state.program
    row, _ = upsert_rollout_record(data, db)
    db.commit()
    clear_warehouse_cache()
    clear_rollout_db_cache()
    db.refresh(row)

    return {
        "success": True,
        "message": "Progress saved",
        "record": row_to_record(row),
    }


@app.get("/api/warehouse/rollout-daily-progress")
def list_rollout_daily_progress(
    request: Request,
    limit: int = 500,
    offset: int = 0,
    search: str = "",
    area: str = "",
    city: str = "",
    status: str = "",
    item: str = "",
    team_leader: str = "",
    date_from: str = "",
    date_to: str = "",
    xbox: str = "",
    map_only: bool = False,
    refresh: str = "",
    program: str = DEFAULT_PROGRAM,
    db: Session = Depends(db_session),
):
    require_roles(request, "Admin", "Management", "Requester", "Approval", "Warehouse Manager")
    limit = min(max(int(limit or 500), 1), 500)
    offset = max(int(offset or 0), 0)
    page = offset // limit + 1
    if is_single_ran(program):
        return {"success": True, "source": "disabled", "count": 0, "records": [], **rollout_page_metadata(0, page, limit)}
    query = rollout_record_query(
        request,
        db,
        search=search,
        area=area,
        city=city,
        status=status,
        item=item,
        team_leader=team_leader,
        date_from=date_from,
        date_to=date_to,
        xbox=xbox,
    )
    total = query.order_by(None).count()
    if map_only:
        projected_rows = (
            query.with_entities(
                RolloutRecord.record_id,
                RolloutRecord.city,
                RolloutRecord.area,
                RolloutRecord.related_to_xbox,
                RolloutRecord.item,
                RolloutRecord.material_type,
                RolloutRecord.cable_code,
                RolloutRecord.box_code,
                RolloutRecord.cable_route,
            )
            .order_by(RolloutRecord.id.desc())
            .offset(offset)
            .limit(limit)
            .all()
        )
        records = [
            {
                "ID": row.record_id or "",
                "city": row.city or "",
                "Area": row.area or "",
                "Related to XBOX": row.related_to_xbox or "",
                "item": row.item or "",
                "material type": row.material_type or "",
                "cable code": row.cable_code or "",
                "box code": row.box_code or "",
                "Cable route": row.cable_route or "",
            }
            for row in projected_rows
        ]
    else:
        rows = query.order_by(RolloutRecord.id.desc()).offset(offset).limit(limit).all()
        records = [row_to_record(row) for row in rows]
    return {
        "success": True,
        "name": "Rollout Daily Progress",
        "source": "database",
        "read_only": False,
        "count": total,
        **rollout_page_metadata(total, page, limit),
        "fetched_at": datetime.now(TRIPOLI_TZ).isoformat(),
        "records": records,
    }


@app.get("/api/warehouse/rollout-report-summary")
def rollout_report_summary(request: Request, program: str = DEFAULT_PROGRAM, db: Session = Depends(db_session)):
    require_roles(request, "Admin", "Management", "Requester", "Approval", "Warehouse Manager")
    if is_single_ran(program):
        return {"success": True, "count": 0, "records": [], "source": "disabled"}

    query = rollout_record_query(request, db)
    rows = (
        query.with_entities(
            RolloutRecord.date.label("date"),
            RolloutRecord.city.label("city"),
            RolloutRecord.area.label("area"),
            RolloutRecord.item.label("item"),
            RolloutRecord.material_type.label("material_type"),
            RolloutRecord.status.label("status"),
            RolloutRecord.related_to_xbox.label("related_to_xbox"),
            func.sum(RolloutRecord.actual).label("actual"),
            func.count(RolloutRecord.id).label("record_count"),
        )
        .group_by(
            RolloutRecord.date,
            RolloutRecord.city,
            RolloutRecord.area,
            RolloutRecord.item,
            RolloutRecord.material_type,
            RolloutRecord.status,
            RolloutRecord.related_to_xbox,
        )
        .order_by(RolloutRecord.area.asc(), RolloutRecord.date.asc())
        .all()
    )
    total = int(query.order_by(None).count())
    records = [
        {
            "Date": str(row.date) if row.date else "",
            "city": row.city or "",
            "Area": row.area or "",
            "item": row.item or "",
            "material type": row.material_type or "",
            "staus": row.status or "",
            "Related to XBOX": row.related_to_xbox or "",
            "actual": float(row.actual or 0),
            "__rollout_record_count": int(row.record_count or 0),
        }
        for row in rows
    ]
    return {
        "success": True,
        "source": "database",
        "count": total,
        "summary_rows": len(records),
        "records": records,
    }


@app.get("/api/warehouse/rollout-operations-summary")
def rollout_operations_summary(request: Request, program: str = DEFAULT_PROGRAM, db: Session = Depends(db_session)):
    require_roles(request, "Admin", "Management", "Requester", "Approval", "Warehouse Manager")
    if is_single_ran(program):
        return {"success": True, "count": 0, "records": [], "source": "disabled"}

    query = rollout_record_query(request, db)
    rows = (
        query.with_entities(
            RolloutRecord.date.label("date"),
            RolloutRecord.supervisor_name.label("supervisor_name"),
            RolloutRecord.team_leader.label("team_leader"),
            RolloutRecord.area.label("area"),
            RolloutRecord.item.label("item"),
            RolloutRecord.material_type.label("material_type"),
            func.sum(RolloutRecord.actual).label("actual"),
            func.count(RolloutRecord.id).label("record_count"),
        )
        .group_by(
            RolloutRecord.date,
            RolloutRecord.supervisor_name,
            RolloutRecord.team_leader,
            RolloutRecord.area,
            RolloutRecord.item,
            RolloutRecord.material_type,
        )
        .order_by(RolloutRecord.date.desc(), RolloutRecord.area.asc())
        .all()
    )
    total = int(query.order_by(None).count())
    records = [
        {
            "Date": str(row.date) if row.date else "",
            "Supervisor Name": row.supervisor_name or "",
            "team leader": row.team_leader or "",
            "Area": row.area or "",
            "item": row.item or "",
            "material type": row.material_type or "",
            "actual": float(row.actual or 0),
            "__rollout_record_count": int(row.record_count or 0),
        }
        for row in rows
    ]
    return {
        "success": True,
        "source": "database",
        "count": total,
        "summary_rows": len(records),
        "records": records,
    }


@app.get("/api/integrations/odn-rollout")
def odn_rollout_readonly(
    request: Request,
    scope: str = "areas",
    city: str = "",
    district: str = "",
    offset: int = 0,
    limit: int = 1000,
):
    """Minimal read-only Rollout feed for ODN Scan Tracker, protected by a service token."""
    expected_token = os.getenv("ODN_ROLLOUT_READONLY_API_TOKEN", "").strip()
    if len(expected_token) < 32 or not expected_token.isascii():
        raise HTTPException(status_code=503, detail="ODN Rollout integration is not configured")
    supplied_token = request.headers.get("x-odn-read-token", "")
    if not supplied_token or not supplied_token.isascii() or not secrets.compare_digest(supplied_token, expected_token):
        raise HTTPException(status_code=401, detail="Invalid integration credentials")

    if scope not in {"areas", "region"}:
        raise HTTPException(status_code=400, detail="scope must be areas or region")
    if scope == "region" and (not city.strip() or not district.strip()):
        raise HTTPException(status_code=400, detail="city and district are required for region scope")
    if offset < 0 or limit < 1 or limit > 1000:
        raise HTTPException(status_code=400, detail="offset must be non-negative and limit must be between 1 and 1000")

    readonly_sessionmaker = get_odn_rollout_readonly_sessionmaker()
    if readonly_sessionmaker is None:
        raise HTTPException(status_code=503, detail="ODN Rollout read-only database access is not configured")
    db = readonly_sessionmaker()
    try:
        item_key = func.lower(func.trim(func.coalesce(RolloutRecord.item, "")))
        box_item = item_key.in_(("hub", "hubbox", "hub box", "subbox", "sub box", "endbox", "end box"))
        cable_item = item_key == "cable"

        if scope == "areas":
            rows = (
                db.query(
                    RolloutRecord.city.label("city"),
                    RolloutRecord.area.label("district"),
                    func.sum(case((box_item, 1), else_=0)).label("box_count"),
                    func.sum(case((cable_item, 1), else_=0)).label("cable_count"),
                )
                .filter(
                    func.trim(func.coalesce(RolloutRecord.city, "")) != "",
                    func.trim(func.coalesce(RolloutRecord.area, "")) != "",
                )
                .group_by(RolloutRecord.city, RolloutRecord.area)
                .order_by(RolloutRecord.city.asc(), RolloutRecord.area.asc())
                .all()
            )
            areas = [
                {
                    "city": row.city,
                    "district": row.district,
                    "boxCount": int(row.box_count or 0),
                    "cableCount": int(row.cable_count or 0),
                }
                for row in rows
            ]
            return JSONResponse(
                {"success": True, "areas": areas, "updatedAt": datetime.now(timezone.utc).isoformat()},
                headers={"Cache-Control": "no-store"},
            )

        city_value = city.strip()
        district_value = district.strip()
        region_filter = (
            func.lower(func.trim(func.coalesce(RolloutRecord.city, ""))) == city_value.lower(),
            func.lower(func.trim(func.coalesce(RolloutRecord.area, ""))) == district_value.lower(),
        )
        query = db.query(RolloutRecord).filter(*region_filter)
        count = query.count()
        rows = (
            query.order_by(RolloutRecord.id.asc())
            .offset(offset)
            .limit(limit)
            .with_entities(
                RolloutRecord.id,
                RolloutRecord.record_id,
                RolloutRecord.city,
                RolloutRecord.area,
                RolloutRecord.item,
                RolloutRecord.material_type,
                RolloutRecord.related_to_xbox,
                RolloutRecord.box_code,
                RolloutRecord.cable_code,
                RolloutRecord.cable_route,
                RolloutRecord.scan,
            )
            .all()
        )
        records = [
            {
                "ID": row.record_id or str(row.id),
                "city": row.city or "",
                "Area": row.area or "",
                "item": row.item or "",
                "material type": normalize_rollout_cable_material_type(row.material_type),
                "Related to XBOX": row.related_to_xbox or "",
                "box code": row.box_code or "",
                "cable code": row.cable_code or "",
                "Cable route": row.cable_route or "",
                "scan": row.scan or "",
            }
            for row in rows
        ]
        return JSONResponse(
            {
                "success": True,
                "records": records,
                "count": count,
                "offset": offset,
                "limit": limit,
                "hasMore": offset + len(records) < count,
                "updatedAt": datetime.now(timezone.utc).isoformat(),
            },
            headers={"Cache-Control": "no-store"},
        )
    finally:
        db.close()


@app.get("/api/warehouse/rollout-dashboard-summary")
def rollout_dashboard_summary(request: Request, program: str = DEFAULT_PROGRAM, db: Session = Depends(db_session)):
    """Return only the grouped values used by the Rollout KPI dashboard."""
    require_roles(request, "Admin", "Management", "Requester", "Approval", "Warehouse Manager")
    if is_single_ran(program):
        return {"success": True, "source": "disabled", "count": 0, "records": [], "summary_only": True}

    dashboard_city = case(
        (RolloutRecord.record_id == "RDP-12977", "Tripoli"),
        else_=RolloutRecord.city,
    ).label("city")
    grouped_rows = (
        db.query(
            RolloutRecord.date.label("date"),
            dashboard_city,
            RolloutRecord.area.label("area"),
            RolloutRecord.item.label("item"),
            RolloutRecord.material_type.label("material_type"),
            RolloutRecord.team_leader.label("team_leader"),
            RolloutRecord.status.label("status"),
            RolloutRecord.related_to_xbox.label("related_to_xbox"),
            RolloutRecord.cable_code.label("cable_code"),
            RolloutRecord.box_code.label("box_code"),
            func.sum(RolloutRecord.actual).label("actual"),
            func.count(RolloutRecord.id).label("record_count"),
        )
        .group_by(
            RolloutRecord.date,
            dashboard_city,
            RolloutRecord.area,
            RolloutRecord.item,
            RolloutRecord.material_type,
            RolloutRecord.team_leader,
            RolloutRecord.status,
            RolloutRecord.related_to_xbox,
            RolloutRecord.cable_code,
            RolloutRecord.box_code,
        )
        .order_by(RolloutRecord.date.asc(), dashboard_city.asc(), RolloutRecord.area.asc())
        .all()
    )
    records = [
        {
            "Date": str(row.date) if row.date else "",
            "city": row.city or "",
            "Area": row.area or "",
            "item": row.item or "",
            "material type": row.material_type or "",
            "team leader": row.team_leader or "",
            "staus": row.status or "Done",
            "Related to XBOX": row.related_to_xbox or "",
            "cable code": row.cable_code or "",
            "box code": row.box_code or "",
            "actual": float(row.actual or 0),
            "__rollout_record_count": int(row.record_count or 0),
        }
        for row in grouped_rows
    ]
    records = rollout_records_for_session(request, records)
    records = rollout_dashboard_summary_metric_rows(records, db, program)
    response = {
        "success": True,
        "name": "Rollout Dashboard Summary",
        "source": "database",
        "summary_only": True,
        "count": sum(int(row.get("__rollout_record_count") or 0) for row in records),
        "fetched_at": datetime.now(TRIPOLI_TZ).isoformat(),
        "records": records,
        "metrics": {
            "database_rows_loaded": len(grouped_rows),
            "rows_returned": len(records),
            "full_record_rows_avoided": sum(int(row.get("__rollout_record_count") or 0) for row in records),
        },
    }
    response["metrics"]["estimated_payload_bytes"] = len(json.dumps(response, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
    return response


def rollout_city_ranking_area_identity(value: str) -> tuple[str, str]:
    raw = str(value or "").strip()
    key = rollout_area_key(raw)
    if rollout_norm(raw) in {"albera", "berawtaleem"}:
        return "albera", "Bera W Taleem"
    if key in {"awladabushala", "awladbaeoo", "almansoura"}:
        labels = {"awladabushala": "Awlad Abushala", "awladbaeoo": "Awlad Baeoo", "almansoura": "Al-Mansoura"}
        return key, labels[key]
    return key, rollout_area_label(raw)


def rollout_city_ranking_city_identity(value: str) -> tuple[str, str]:
    raw = str(value or "").strip()
    normalized = rollout_norm(raw)
    if normalized == "tripoli":
        return "tripoli", "Tripoli"
    if normalized in {"misurata", "misrata"}:
        return "misurata", "Misurata"
    return normalized, raw


def rollout_city_ranking_code_key(value: str) -> str:
    text_value = re.sub(r"^X-?\d+[-_]", "", str(value or "").strip(), flags=re.IGNORECASE)
    return rollout_code_key(text_value)


def rollout_city_ranking_reference_index(reference_rows: list[dict]) -> dict:
    index: dict[tuple[str, str], dict] = {}
    for row in reference_rows:
        city_key, _ = rollout_city_ranking_city_identity(row.get("city") or "")
        area_key, _ = rollout_city_ranking_area_identity(row.get("area") or "")
        xbox = rollout_xbox_key(row.get("xbox") or "")
        code = rollout_city_ranking_code_key(row.get("code") or "")
        code_type = rollout_norm(row.get("type") or "")
        source = rollout_norm(row.get("source") or "")
        if not area_key or not xbox or not code:
            continue
        item = index.setdefault((city_key, area_key), {
            "xboxes": set(),
            "box_codes": set(),
            "hub_codes": set(),
            "route_codes": set(),
            "has_parts": False,
            "has_map_parts": False,
            "design_boxes": set(),
            "design_hubs": set(),
            "design_xboxes": set(),
            "design_cable_meters": 0.0,
            "map_cables": {},
        })
        if code_type == "box":
            item["xboxes"].add(xbox)
            if source == "xbox":
                item["design_xboxes"].add(xbox)
            elif source == "hub":
                item["hub_codes"].add((xbox, code))
                item["design_hubs"].add((xbox, code))
            else:
                item["box_codes"].add((xbox, code))
                item["design_boxes"].add((xbox, code))
            if source in {"box", "map_override"}:
                item["has_parts"] = True
        if code_type == "cable":
            if source == "route":
                item["route_codes"].add((xbox, code))
            elif source in {"drop", "map_override"}:
                item["box_codes"].add((xbox, code))
            if source in {"drop", "route", "map_override"}:
                length = safe_float(row.get("cable_length_m")) or 0.0
                if length > 0:
                    kind = "fourcore" if source == "route" else "distribution"
                    target_key = (xbox, kind, code)
                    item["map_cables"][target_key] = length
                    item["design_cable_meters"] += length
        if code_type == "box" and source in {"box", "map_override"}:
            box_type = rollout_norm(row.get("box_type") or "")
            if "hub" not in box_type and "xbox" not in box_type:
                item.setdefault("design_box_count", set()).add((xbox, code))
    for (city_key, area_key), item in index.items():
        item["has_parts"] = bool(item["design_boxes"] and item["design_hubs"])
        item["has_map_parts"] = bool((item["design_boxes"] or item["design_hubs"]) and item["xboxes"])
        item["design_target"] = {
            "cableMeters": item["design_cable_meters"],
            "subEndBox": len(item.get("design_box_count", set())),
            "hubBox": len(item["design_hubs"]),
            "xbox": len(item["design_xboxes"]),
            "totalBoxes": len(item.get("design_box_count", set())) + len(item["design_hubs"]) + len(item["design_xboxes"]),
        }
    return index


def rollout_city_ranking_keep_row(row, area_info: dict | None, city_key: str, area_key: str) -> bool:
    # Mirror rolloutDashboardMetricRows: areas with an active map filter coded
    # records, while Maqawba requires exact codes for all metric rows.
    if not area_info or not area_info.get("has_map_parts"):
        return True

    exact_codes = area_key == "maqawba"
    material = rollout_norm(f"{row.item or ''} {row.material_type or ''}")
    xbox = rollout_xbox_key(row.related_to_xbox or "")
    box_code = rollout_city_ranking_code_key(row.box_code or "")
    cable_code = rollout_city_ranking_code_key(row.cable_code or "")
    box_codes = area_info["box_codes"] if area_info else set()
    hub_codes = area_info["hub_codes"] if area_info else set()
    route_codes = area_info["route_codes"] if area_info else set()
    xbox_codes = area_info["xboxes"] if area_info else set()

    if "hubbox" in material:
        return (xbox, box_code) in hub_codes if exact_codes else not box_code or (xbox, box_code) in hub_codes
    if "xbox" in material:
        matched = xbox in xbox_codes and box_code == rollout_city_ranking_code_key(xbox)
        return matched if exact_codes else not box_code or matched
    if "subbox" in material or "endbox" in material:
        return (xbox, box_code) in box_codes if exact_codes else not box_code or (xbox, box_code) in box_codes
    if "singlecoredistributioncable" in material or "distributioncable" in material:
        return (xbox, cable_code) in box_codes if exact_codes else not cable_code or (xbox, cable_code) in box_codes
    if "4corecable" in material:
        return (xbox, cable_code) in route_codes if exact_codes else not cable_code or (xbox, cable_code) in route_codes
    return True


def rollout_city_ranking_map_cable_match(row, kind: str) -> bool:
    material = " ".join(str(value or "") for value in (row.item, row.material_type)).strip()
    if kind == "distribution":
        return bool(re.search(r"single[\s-]*core\s+distribution\s+cable", material, re.IGNORECASE)) and rollout_cable_length_from_text(material) > 0
    return bool(re.search(r"4[\s-]*core\s*cable", material, re.IGNORECASE)) and rollout_cable_length_from_text(material) > 0


def rollout_cable_length_from_text(value: str) -> int:
    text_value = str(value or "")
    match = re.search(r"(\d+)\s*m\b", text_value, re.IGNORECASE) or re.search(r"_(\d+)\s*m?\b", text_value, re.IGNORECASE)
    return int(match.group(1)) if match else 0


@app.get("/api/warehouse/rollout-city-ranking-summary")
def rollout_city_ranking_summary(request: Request, program: str = DEFAULT_PROGRAM, db: Session = Depends(db_session)):
    require_roles(request, "Admin", "Management", "Requester", "Approval", "Warehouse Manager")
    if is_single_ran(program):
        return {"success": True, "source": "disabled", "count": 0, "records": [], "summary_only": True}

    reference = rollout_city_ranking_reference_index(rollout_code_reference_rows(db, program))
    scoped_user = current_user(request)
    is_warehouse_manager = scoped_user.role.strip().lower() == "warehouse manager"
    warehouse_scope = scoped_user.warehouse_name or scoped_user.name or scoped_user.username
    query = db.query(
        RolloutRecord.record_id,
        RolloutRecord.city,
        RolloutRecord.area,
        RolloutRecord.item,
        RolloutRecord.material_type,
        RolloutRecord.actual,
        RolloutRecord.related_to_xbox,
        RolloutRecord.cable_code,
        RolloutRecord.box_code,
    ).order_by(RolloutRecord.id.asc())

    accumulators: dict[tuple[str, str], dict] = {}
    installed_map_cables: dict[tuple[str, str], set[tuple[str, str, str]]] = {}
    scanned = 0
    included = 0
    for row in query.yield_per(500):
        scanned += 1
        if is_warehouse_manager and not (
            warehouse_scope_matches(warehouse_scope, row.city or "")
            or warehouse_scope_matches(warehouse_scope, row.area or "")
        ):
            continue
        if rollout_norm(row.area or "") == "albera":
            continue
        city_key, city_label = rollout_city_ranking_city_identity(row.city or "")
        area_key, area_label = rollout_city_ranking_area_identity(row.area or "")
        if not area_key:
            continue
        ref_key = (city_key, area_key)
        area_info = reference.get(ref_key)
        if not rollout_city_ranking_keep_row(row, area_info, city_key, area_key):
            continue
        included += 1
        metric = accumulators.setdefault(ref_key, {
            "city": city_label,
            "area": area_label,
            "cable_meters": 0.0,
            "distribution_qty": 0.0,
            "four_core_qty": 0.0,
            "sub_end_box": 0.0,
            "hub_box": 0.0,
            "xbox_refs": set(),
            "unlinked_xbox_qty": 0.0,
            "record_count": 0,
        })
        qty = safe_float(row.actual) or 0.0
        material = str(row.material_type or row.item or "").strip()
        material_key = rollout_norm(material)
        cable_length = rollout_cable_length_from_text(material)
        is_fourcore = "corecable" in material_key or "4corecable" in material_key
        is_distribution = "singlecoredistributioncable" in material_key or "distributioncable" in material_key
        is_core_cable = is_fourcore or is_distribution
        is_sub_end = any(token in material_key for token in ("subbox", "subboxavec8userscapacit", "endbox", "endboxavec8userscapacit"))
        is_hub = "hubbox" in material_key
        is_xbox = "xbox" in material_key
        metric["record_count"] += 1
        if is_core_cable and cable_length > 0:
            metric["cable_meters"] += qty * cable_length
        if is_distribution:
            metric["distribution_qty"] += qty
        if is_fourcore:
            metric["four_core_qty"] += qty
        if is_sub_end:
            metric["sub_end_box"] += qty
        if is_hub:
            metric["hub_box"] += qty
        if qty > 0 and is_xbox:
            related = str(row.related_to_xbox or "").strip().upper()
            if related:
                metric["xbox_refs"].add(related)
            else:
                metric["unlinked_xbox_qty"] += qty

        if area_key in {"maqawba", "awladbaeoo"} and area_info and rollout_city_ranking_map_cable_match(row, "distribution"):
            xbox = rollout_xbox_key(row.related_to_xbox or "")
            candidates = (row.cable_code or "", row.box_code or "")
            targets = area_info["map_cables"]
            for candidate in candidates:
                code_key = rollout_city_ranking_code_key(candidate)
                if code_key and (xbox, "distribution", code_key) in targets:
                    installed_map_cables.setdefault(ref_key, set()).add((xbox, "distribution", code_key))
        if area_key in {"maqawba", "awladbaeoo"} and area_info and rollout_city_ranking_map_cable_match(row, "fourcore"):
            xbox = rollout_xbox_key(row.related_to_xbox or "")
            candidates = (row.cable_code or "", row.box_code or "")
            targets = area_info["map_cables"]
            for candidate in candidates:
                code_key = rollout_city_ranking_code_key(candidate)
                if code_key and (xbox, "fourcore", code_key) in targets:
                    installed_map_cables.setdefault(ref_key, set()).add((xbox, "fourcore", code_key))

    records = []
    for key, metric in accumulators.items():
        city_key, area_key = key
        area_info = reference.get(key)
        uses_map_cable = area_key in {"maqawba", "awladbaeoo"}
        metric["map_cable_meters"] = sum(area_info["map_cables"].get(item, 0.0) for item in installed_map_cables.get(key, set())) if uses_map_cable and area_info else 0.0
        metric["map_cable_target_meters"] = sum(area_info["map_cables"].values()) if uses_map_cable and area_info else 0.0
        metric["map_cable_progress_available"] = bool(area_info and area_info.get("has_map_parts")) if uses_map_cable else False
        metric["xbox"] = len(metric.pop("xbox_refs")) + metric.pop("unlinked_xbox_qty")
        metric["design_target"] = area_info.get("design_target") if area_info and area_info.get("has_parts") else None
        metric.pop("record_count", None)
        records.append(metric)
    records.sort(key=lambda row: (str(row["city"]).casefold(), str(row["area"]).casefold()))
    response = {
        "success": True,
        "source": "database",
        "summary_only": True,
        "count": included,
        "records": records,
        "metrics": {"source_rows_scanned": scanned, "rows_returned": len(records)},
    }
    response["metrics"]["estimated_payload_bytes"] = len(json.dumps(response, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
    return response


@app.get("/api/warehouse/rollout-pole-summary")
def rollout_pole_summary(request: Request, force: bool = False, db: Session = Depends(db_session)):
    """Read pole receipt totals and installed pole counts for the rollout dashboard."""
    global ROLLOUT_POLE_SUMMARY_CACHE
    require_roles(request, "Admin", "Management", "Requester", "Approval", "Warehouse Manager")
    now = time.monotonic()
    if not force and ROLLOUT_POLE_SUMMARY_CACHE and now - ROLLOUT_POLE_SUMMARY_CACHE[0] < ROLLOUT_POLE_SUMMARY_CACHE_TTL:
        return ROLLOUT_POLE_SUMMARY_CACHE[1]

    totals = {"Misurata": 0, "Tripoli": 0}
    receipt_rows = (
        db.query(Warehouse.name, func.sum(ReceiveOrderItem.quantity).label("quantity"))
        .select_from(Product)
        .join(ReceiveOrderItem, ReceiveOrderItem.product_id == Product.id)
        .join(ReceiveOrder, ReceiveOrder.id == ReceiveOrderItem.receive_order_id)
        .join(Warehouse, Warehouse.id == ReceiveOrder.warehouse_id)
        .filter(
            Product.program == "FTTH",
            ReceiveOrder.program == "FTTH",
            func.lower(func.trim(Product.sku)).in_({"gmb8m-wf", "gmb8m"}),
            func.lower(func.trim(ReceiveOrder.supplier)) == "local",
            func.lower(func.trim(ReceiveOrder.status)) == "confirmed",
        )
        .group_by(Warehouse.name)
        .all()
    )
    for warehouse, quantity in receipt_rows:
        warehouse_key = normalize_usage_key(warehouse or "")
        city = "Misurata" if warehouse_key == "misuratalnet" else "Tripoli" if warehouse_key == "tripoli" else ""
        if city:
            totals[city] += float(quantity or 0)

    pole_skus = {"gmb8m-wf", "gmb8m"}
    for row in initial_stock_reference_rows():
        sku_key = normalize_usage_key(row.get("sku") or "")
        if sku_key not in pole_skus or normalize_usage_key(row.get("vendor") or "") != "local":
            continue
        warehouse_key = normalize_usage_key(row.get("warehouse") or "")
        if warehouse_key == "misuratafreezone" and sku_key == "gmb8m":
            warehouse_key = "misuratalnet"
        city = "Misurata" if warehouse_key == "misuratalnet" else "Tripoli" if warehouse_key == "tripoli" else ""
        if city:
            totals[city] += float(row.get("quantity") or 0)

    survey = installed_pole_counts()
    user_program = normalize_program(current_user(request).program)
    manual = (
        db.query(InstalledPoleOverride)
        .filter(
            InstalledPoleOverride.program == user_program,
            InstalledPoleOverride.city == "Tripoli",
        )
        .first()
    )
    manual_count = manual.count if manual else DEFAULT_TRIPOLI_INSTALLED_POLES
    manual_enabled = manual.enabled if manual else True
    survey = apply_tripoli_installed_override(survey, manual_count, manual_enabled)
    result = {
        "success": True,
        "inventory": {"total": sum(totals.values()), "by_city": totals},
        "site_survey": survey,
        "fetched_at": datetime.now(TRIPOLI_TZ).isoformat(),
    }
    ROLLOUT_POLE_SUMMARY_CACHE = (now, result)
    return result


@app.post("/api/warehouse/rollout-pole-summary/tripoli-override")
def save_tripoli_installed_pole_override(
    request: Request,
    payload: TripoliInstalledPoleOverrideIn,
    db: Session = Depends(db_session),
):
    """Save or disable the temporary Tripoli installed-pole count."""
    global ROLLOUT_POLE_SUMMARY_CACHE
    actor = require_roles(request, "Admin")
    program = normalize_program(actor.program)
    row = (
        db.query(InstalledPoleOverride)
        .filter(InstalledPoleOverride.program == program, InstalledPoleOverride.city == "Tripoli")
        .first()
    )
    if row is None:
        row = InstalledPoleOverride(program=program, city="Tripoli", count=payload.count)
        db.add(row)
    row.count = payload.count
    row.enabled = payload.enabled
    row.updated_by = request_actor(request)
    db.commit()
    ROLLOUT_POLE_SUMMARY_CACHE = None
    return {"success": True, "count": row.count, "enabled": row.enabled}


@app.get("/api/warehouse/rollout-daily-progress/export")
def export_rollout_daily_progress(request: Request, program: str = DEFAULT_PROGRAM, db: Session = Depends(db_session)):
    require_roles(request, "Admin", "Management", "Requester", "Approval", "Warehouse Manager")
    query = None if is_single_ran(program) else rollout_record_query(request, db)
    total = int(query.order_by(None).count()) if query is not None else 0

    headers = [
        "ID", "Date", "entry time", "Supervisor Name", "team leader", "city", "Area", "Activity",
        "Related to XBOX", "item", "material type", "mount type", "Cable route", "cable code", "box code",
        "item serial", "planed quantity", "actual", "stock remaining", "staus", "laser", "acceptance", "scan", "labeling", "Notes",
    ]
    workbook = Workbook(write_only=True)
    sheet = workbook.create_sheet("Rollout Progress")
    sample_records = [row_to_record(row) for row in query.order_by(RolloutRecord.id.asc()).limit(250).all()] if query is not None else []
    for index, header in enumerate(headers, start=1):
        values = [header] + [str(record.get(header, "") or "") for record in sample_records]
        sheet.column_dimensions[get_column_letter(index)].width = min(42, max(12, max(map(len, values)) + 2))
    sheet.append(headers)
    sheet.freeze_panes = "A2"
    last_column = get_column_letter(len(headers))
    sheet.auto_filter.ref = f"A1:{last_column}{total + 1}"
    accessories_sheet = None
    accessory_count = 0
    if query is not None:
        for row in query.order_by(RolloutRecord.id.asc()).yield_per(500):
            record = row_to_record(row)
            values = [record.get(header, "") for header in headers]
            sheet.append(values)
            if rollout_norm(record.get("item")) in {"hubaccessory", "hubaccessories"}:
                if accessories_sheet is None:
                    accessories_sheet = workbook.create_sheet("Hub Accessories")
                    accessories_sheet.append(headers)
                    accessories_sheet.freeze_panes = "A2"
                accessories_sheet.append(values)
                accessory_count += 1
    if accessories_sheet is not None:
        accessories_sheet.auto_filter.ref = f"A1:{last_column}{accessory_count + 1}"

    stream = tempfile.SpooledTemporaryFile(max_size=2 * 1024 * 1024, mode="w+b")
    workbook.save(stream)
    stream.seek(0)
    filename = f"rollout-progress-{datetime.now(TRIPOLI_TZ).strftime('%Y%m%d-%H%M%S')}.xlsx"

    def file_chunks():
        try:
            while chunk := stream.read(64 * 1024):
                yield chunk
        finally:
            stream.close()

    return StreamingResponse(
        file_chunks(),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@app.get("/api/warehouse/rollout-entry-reference")
def rollout_entry_reference(
    request: Request,
    area: str = "",
    xbox: str = "",
    query: str = "",
    limit: int = 50,
    offset: int = 0,
    records_only: bool = False,
    reference_only: bool = False,
    include_entry_meta: bool = False,
    db: Session = Depends(db_session),
):
    record_limit = min(max(int(limit or 50), 1), 200)
    record_offset = max(int(offset or 0), 0)
    page = record_offset // record_limit + 1
    if records_only or not reference_only:
        search_query = rollout_record_query(request, db, search=query)
        total = search_query.order_by(None).count()
        latest_rows = (
            search_query.order_by(RolloutRecord.id.desc())
            .offset(record_offset)
            .limit(record_limit)
            .all()
        )
        latest = [row_to_record(row) for row in latest_rows]
    if records_only:
        response = {"success": True, "records_only": True, "latest": latest, "count": total, **rollout_page_metadata(total, page, record_limit)}
        if include_entry_meta:
            response["next_id"] = next_rollout_entry_id(db)
            response["summary"] = rollout_entry_summary_from_db(request, db)
        return response

    refs = rollout_code_reference_rows(db, getattr(request.state, "program", DEFAULT_PROGRAM))
    areas_map: dict[str, dict] = {}
    xboxes_map: dict[str, set[str]] = {}
    for row in refs:
        area_name = row.get("area") or ""
        if not area_name:
            continue
        area_key = rollout_area_key(area_name)
        areas_map.setdefault(area_key, {"area": area_name, "city": row.get("city") or ""})
        xboxes_map.setdefault(area_key, set()).add(row.get("xbox") or "")
    code_states = (
        rollout_entry_code_states_from_db(request, db, area=area, xbox=xbox)
        if area or not reference_only
        else {}
    )

    scoped_refs = refs
    if area:
        scoped_refs = [r for r in scoped_refs if rollout_area_key(r.get("area")) == rollout_area_key(area)]
    if xbox:
        scoped_refs = [r for r in scoped_refs if rollout_xbox_key(r.get("xbox")) == rollout_xbox_key(xbox)]
    scoped_refs = [
        {
            **row,
            "entry_status": code_states.get(
                (rollout_area_key(row.get("area")), rollout_xbox_key(row.get("xbox")), row.get("type") or "", rollout_code_key(row.get("code"))),
                "available",
            ),
        }
        for row in scoped_refs
    ]

    if reference_only:
        return {
            "success": True,
            "source": "database",
            "reference_only": True,
            "areas": sorted(areas_map.values(), key=lambda r: (r.get("city") or "", r.get("area") or "")),
            "xboxes_by_area": {areas_map[k]["area"]: sorted(v) for k, v in xboxes_map.items()},
            "codes": scoped_refs,
        }

    return {
        "success": True,
        "source": "database",
        "next_id": next_rollout_entry_id(db),
        # The entry form is scoped to an Area/XBOX, but its headline cards are
        # a project-wide installation total and must not change with that scope.
        "summary": rollout_entry_summary_from_db(request, db),
        "areas": sorted(areas_map.values(), key=lambda r: (r.get("city") or "", r.get("area") or "")),
        "xboxes_by_area": {areas_map[k]["area"]: sorted(v) for k, v in xboxes_map.items()},
        "codes": scoped_refs,
        "latest": latest,
        "count": total,
        **rollout_page_metadata(total, page, record_limit),
    }


@app.post("/api/warehouse/rollout-field-entry")
def save_rollout_field_entry(data: dict, request: Request, db: Session = Depends(db_session)):
    require_roles(request, "Requester", "Admin")

    submission_key = str(first_value(data, "submission_key", default="") or "").strip()
    if not re.fullmatch(r"[A-Za-z0-9-]{16,128}", submission_key):
        raise HTTPException(status_code=400, detail="Invalid field entry submission key")
    existing_submission = db.query(RolloutRecord).filter(RolloutRecord.submission_key == submission_key).first()
    if existing_submission is not None:
        return {
            "success": True,
            "message": "Field entry already saved",
            "record": row_to_record(existing_submission),
            "warnings": [],
            "replayed": True,
        }

    area = str(first_value(data, "Area", "area", default="") or "").strip()
    xbox = str(first_value(data, "Related to XBOX", "related_to_xbox", default="") or "").strip()
    code_type = rollout_entry_mode(data)
    raw_code = str(first_value(data, "code", "Cable Code", "cable code", "cable_code", "Box Code", "box code", "box_code", default="") or "").strip()
    if not area or not xbox:
        raise HTTPException(status_code=400, detail="Select Area and Related to XBOX")
    if code_type not in {"cable", "box", "accessory"}:
        raise HTTPException(status_code=400, detail="Select a material type")
    if safe_float(first_value(data, "actual", "Actual", default=0)) <= 0:
        raise HTTPException(status_code=400, detail="Actual quantity must be greater than zero")

    matches: list[dict] = []
    duplicates: list[RolloutRecord] = []
    if code_type in {"cable", "box"}:
        if not raw_code:
            raise HTTPException(status_code=400, detail="Select a code from the list")
        matches = rollout_reference_matches(area, xbox, raw_code, code_type, db, getattr(request.state, "program", DEFAULT_PROGRAM))
        if not matches:
            raise HTTPException(status_code=400, detail="Code is not listed for this Area / XBOX / Type")

        code_attr = RolloutRecord.cable_code if code_type == "cable" else RolloutRecord.box_code
        existing_candidates = rollout_duplicate_code_candidates(db, code_attr, area, xbox)
        for row in existing_candidates:
            if rollout_record_code_type(row) != code_type:
                continue
            if rollout_area_key(row.area) != rollout_area_key(area):
                continue
            if rollout_xbox_key(row.related_to_xbox) != rollout_xbox_key(xbox):
                continue
            saved_code = row.cable_code if code_type == "cable" else row.box_code
            if rollout_code_key(saved_code) == rollout_code_key(raw_code):
                duplicates.append(row)

        done_duplicate = next((row for row in duplicates if rollout_norm(row.status) == "done"), None)
        if done_duplicate:
            raise HTTPException(
                status_code=400,
                detail=f"Code already saved as Done in {done_duplicate.record_id}",
            )

    warnings: list[dict] = []
    in_progress = next((row for row in duplicates if rollout_norm(row.status) in {"inprogress", "planned", "blocked"}), None)
    if in_progress:
        warnings.append({"type": "duplicate_in_progress", "message": "Code exists in another non-Done record", "record": rollout_duplicate_details(in_progress)})

    material_type = str(first_value(data, "material type", "Material Type", "material_type", default="") or "").strip()
    ref = matches[0] if matches else {}
    expected_len = int(ref.get("cable_length_m") or 0)
    if code_type == "cable" and expected_len:
        length_match = re.search(r"(\d+)\s*m", material_type, flags=re.I)
        entered_len = int(length_match.group(1)) if length_match else 0
        if entered_len and entered_len != expected_len:
            warnings.append({"type": "cable_length_mismatch", "message": f"Planned length is {expected_len}m, selected material looks {entered_len}m"})
    if code_type == "box":
        mismatch = rollout_box_type_mismatch_message(ref.get("box_type") or "", material_type)
        if mismatch:
            warnings.append({"type": "box_type_mismatch", "message": mismatch})

    if warnings and not first_value(data, "confirm_warnings", "confirmed", default=False):
        return {"success": False, "needs_confirmation": True, "warnings": warnings, "message": "Confirm warnings before saving"}

    with ROLLOUT_SYNC_LOCK:
        counter = rollout_entry_counter(db)
        # A retry can arrive while the first request is committing. Check again
        # after the database lock so the same submission is never saved twice.
        existing_submission = db.query(RolloutRecord).filter(RolloutRecord.submission_key == submission_key).first()
        if existing_submission is not None:
            db.rollback()
            return {
                "success": True,
                "message": "Field entry already saved",
                "record": row_to_record(existing_submission),
                "warnings": [],
                "replayed": True,
            }
        record_id = allocate_rollout_entry_id(db, counter)
        payload = normalize_rollout_row(data)
        payload["ID"] = record_id
        payload["submission_key"] = submission_key
        payload["Related to XBOX"] = rollout_xbox_key(xbox)
        payload["entry time"] = datetime.now(TRIPOLI_TZ).strftime("%Y-%m-%d %H:%M:%S")
        payload["cable code"] = raw_code if code_type == "cable" else ""
        payload["box code"] = raw_code if code_type == "box" else ""
        payload["staus"] = payload["staus"] or "Done"
        row, _ = upsert_rollout_record(payload, db)
        db.commit()
        clear_warehouse_cache()
        clear_rollout_db_cache()
        db.refresh(row)
    return {
        "success": True,
        "message": "Field entry saved",
        "record": row_to_record(row),
        "warnings": warnings,
    }


@app.post("/api/warehouse/rollout-field-entry/{record_id}/confirm-consumption")
def confirm_rollout_field_entry_consumption(
    record_id: str,
    data: RolloutConsumptionConfirmationIn,
    request: Request,
    db: Session = Depends(db_session),
):
    require_roles(request, "Admin")
    program_key = normalize_program(getattr(request.state, "program", DEFAULT_PROGRAM))
    if not site_inventory_integration_enabled(
        "SITE_INVENTORY_ROLLOUT_ENABLED", program_key, normalize_program
    ):
        raise HTTPException(
            status_code=503,
            detail="Rollout consumption posting is disabled until Site Inventory cutover is enabled for this program",
        )
    try:
        cutover_at = parse_cutover_timestamp()
    except ValueError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    if cutover_at is None:
        raise HTTPException(status_code=503, detail="SITE_INVENTORY_CUTOVER_AT must be configured before rollout consumption is enabled")

    with db.begin():
        row = (
            db.query(RolloutRecord)
            .filter(RolloutRecord.record_id == str(record_id).strip())
            .with_for_update()
            .first()
        )
        if row is None:
            raise HTTPException(status_code=404, detail="Field Entry record was not found")
        if rollout_norm(row.status) != "done":
            raise HTTPException(status_code=409, detail="Only a Done Field Entry can be explicitly confirmed as consumed")
        try:
            validate_rollout_cutover_eligibility(row, cutover_at)
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

        site, _product, quantity, unit = prepare_rollout_consumption(
            db,
            program_key,
            row.area,
            data.product_id,
            data.confirmed_consumed_quantity,
            data.uom,
        )
        prior = db.query(SiteMaterialMovement).filter_by(
            program=program_key,
            document_type="rollout_record",
            document_id=str(row.id),
            document_line_id="consumption",
            event_type="rollout_consumption_confirmed",
        ).first()
        if prior is not None and db.query(SiteMaterialMovement.id).filter_by(
            reverses_movement_id=prior.id,
        ).first() is not None:
            raise HTTPException(
                status_code=409,
                detail="This consumption was reversed; use the controlled correction workflow for any further posting",
            )
        movement = post_rollout_consumption_site_movement(
            db,
            program=program_key,
            site_id=site.id,
            rollout_record_pk=row.id,
            rollout_record_id=row.record_id,
            product_id=data.product_id,
            quantity=quantity,
            uom=unit,
            actor=request_actor(request),
            effective_date=data.effective_date,
        )

    return {
        "success": True,
        "consumption_confirmed": True,
        "replayed": prior is not None,
        "movement_id": movement.id,
        "site_id": site.id,
        "product_id": data.product_id,
        "confirmed_consumed_quantity": str(quantity),
        "uom": unit,
    }


@app.post("/api/warehouse/rollout-field-entry/hub-accessories")
def save_rollout_hub_accessories(data: dict, request: Request, db: Session = Depends(db_session)):
    require_roles(request, "Requester", "Admin")

    submission_key = str(first_value(data, "submission_key", default="") or "").strip()
    if not re.fullmatch(r"[A-Za-z0-9-]{16,128}", submission_key):
        raise HTTPException(status_code=400, detail="Invalid accessory submission key")

    area = str(first_value(data, "Area", "area", default="") or "").strip()
    xbox = str(first_value(data, "Related to XBOX", "related_to_xbox", default="") or "").strip()
    hub_code = str(first_value(data, "hub_code", "hub", default="") or "").strip()
    if not area or not xbox or not hub_code:
        raise HTTPException(status_code=400, detail="Select Area, Related to XBOX, and Hub")

    hub_matches = [
        row
        for row in rollout_reference_matches(area, xbox, hub_code, "box", db, getattr(request.state, "program", DEFAULT_PROGRAM))
        if "hub" in rollout_norm(row.get("box_type") or "")
    ]
    if not hub_matches and not rollout_manual_hub_allowed(area, xbox, hub_code):
        raise HTTPException(status_code=400, detail="Selected Hub is not listed for this Area / XBOX")

    allowed_materials = {
        rollout_norm("S' type clamp"): "S' type clamp",
        rollout_norm("Metal wedge clamping"): "Metal wedge clamping",
        rollout_norm("Plastic Cable Storing Assembly"): "Plastic Cable Storing Assembly",
        rollout_norm("Plum ring hook"): "Plum ring hook",
        rollout_norm("Pole mounting assembly"): "Pole mounting assembly",
    }
    requested = first_value(data, "accessories", default=[])
    if not isinstance(requested, list):
        raise HTTPException(status_code=400, detail="Accessories must be a list")
    accessories: list[tuple[str, float]] = []
    seen_materials: set[str] = set()
    for entry in requested:
        if not isinstance(entry, dict):
            continue
        material = allowed_materials.get(rollout_norm(first_value(entry, "material", default="")))
        quantity = safe_float(first_value(entry, "quantity", "actual", default=0))
        if not material or quantity <= 0 or material in seen_materials:
            continue
        seen_materials.add(material)
        accessories.append((material, quantity))
    if not accessories:
        raise HTTPException(status_code=400, detail="Enter at least one accessory quantity")

    saved_rows: list[RolloutRecord] = []
    entry_time = datetime.now(TRIPOLI_TZ).strftime("%Y-%m-%d %H:%M:%S")
    user_notes = str(first_value(data, "Notes", "notes", default="") or "").strip()
    hub_note = f"Hub: {hub_code}"
    notes = f"{hub_note} | {user_notes}" if user_notes else hub_note
    with ROLLOUT_SYNC_LOCK:
        counter = rollout_entry_counter(db)
        for index, (material, quantity) in enumerate(accessories, start=1):
            item_submission_key = f"{submission_key}-ha-{index}"
            existing = db.query(RolloutRecord).filter(RolloutRecord.submission_key == item_submission_key).first()
            if existing is not None:
                saved_rows.append(existing)
                continue
            payload = normalize_rollout_row(data)
            payload.update(
                {
                    "ID": allocate_rollout_entry_id(db, counter),
                    "submission_key": item_submission_key,
                    "Related to XBOX": rollout_xbox_key(xbox),
                    "item": "Hub Accessories",
                    "material type": material,
                    "actual": quantity,
                    "stock remaining": 0,
                    "entry time": entry_time,
                    "cable code": "",
                    "box code": "",
                    "staus": str(first_value(data, "staus", "status", default="Done") or "Done"),
                    "Notes": notes,
                }
            )
            row, _ = upsert_rollout_record(payload, db)
            saved_rows.append(row)
        db.commit()
        clear_warehouse_cache()
        clear_rollout_db_cache()
        for row in saved_rows:
            db.refresh(row)

    return {
        "success": True,
        "message": "Hub accessories saved",
        "records": [row_to_record(row) for row in saved_rows],
    }


@app.patch("/api/warehouse/rollout-field-entry/{record_id}")
def edit_rollout_field_entry(record_id: str, data: dict, request: Request, db: Session = Depends(db_session)):
    require_roles(request, "Requester", "Admin")

    row = (
        db.query(RolloutRecord)
        .filter(RolloutRecord.record_id == str(record_id).strip())
        .with_for_update()
        .first()
    )
    if row is None:
        raise HTTPException(status_code=404, detail="Field Entry record was not found")
    reject_confirmed_rollout_edit(db, row)

    date = str(first_value(data, "Date", "date", default=row.date) or "").strip()
    supervisor_name = str(first_value(data, "Supervisor Name", "supervisor_name", default=row.supervisor_name) or "").strip()
    team_leader = str(first_value(data, "team leader", "team_leader", default=row.team_leader) or "").strip()
    city = str(first_value(data, "city", "City", default=row.city) or "").strip()
    area = str(first_value(data, "Area", "area", default=row.area) or "").strip()
    activity = str(first_value(data, "Activity", "activity", default=row.activity) or "").strip()
    xbox = str(first_value(data, "Related to XBOX", "related_to_xbox", default=row.related_to_xbox) or "").strip()
    item = str(first_value(data, "item", "Item", default=row.item) or "").strip()
    material_type = normalize_rollout_cable_material_type(
        first_value(data, "material type", "Material Type", "material_type", default=row.material_type)
    )
    mount_type = str(first_value(data, "mount type", "Mount Type", "mount_type", default=row.mount_type) or "").strip()
    item_serial = str(first_value(data, "item serial", "Item Serial", "item_serial", default=row.item_serial) or "").strip()
    planned_quantity = safe_float(first_value(data, "planed quantity", "planned quantity", "planned_quantity", default=row.planned_quantity))
    actual = safe_float(first_value(data, "actual", "Actual", default=row.actual))
    stock_remaining = safe_float(first_value(data, "stock remaining", "stock_remaining", default=row.stock_remaining))
    status = str(first_value(data, "staus", "status", "Status", default=row.status) or "").strip()
    laser = str(first_value(data, "laser", "Laser", default=row.laser) or "").strip()
    acceptance = str(first_value(data, "acceptance", "Acceptance", default=row.acceptance) or "").strip()
    scan = str(first_value(data, "scan", "Scan", default=row.scan) or "").strip()
    labeling = str(first_value(data, "labeling", "Labeling", default=row.labeling) or "").strip()
    olt = str(first_value(data, "OLT", "olt", default=row.olt) or "").strip()
    cable_route = str(first_value(data, "Cable route", "cable route", "cable_route", default=row.cable_route) or "").strip()
    notes = str(first_value(data, "Notes", "notes", default=row.notes) or "").strip()
    code_type = rollout_entry_mode({"code_type": first_value(data, "code_type", "type", default=""), "item": item, "material_type": material_type})
    raw_code = str(first_value(data, "code", "Cable Code", "cable code", "cable_code", "Box Code", "box code", "box_code", default="") or "").strip()

    if not area or not xbox:
        raise HTTPException(status_code=400, detail="This record has no Area or Related to XBOX")
    if code_type not in {"cable", "box", "accessory"}:
        raise HTTPException(status_code=400, detail="Select a material type")
    if actual <= 0:
        raise HTTPException(status_code=400, detail="Actual quantity must be greater than zero")

    matches: list[dict] = []
    duplicates: list[RolloutRecord] = []
    if code_type in {"cable", "box"}:
        if not raw_code:
            raise HTTPException(status_code=400, detail="Select a code from the list")
        matches = rollout_reference_matches(area, xbox, raw_code, code_type, db, getattr(request.state, "program", DEFAULT_PROGRAM))
        if not matches:
            raise HTTPException(status_code=400, detail="Code is not listed for this Area / XBOX / Type")

        code_attr = RolloutRecord.cable_code if code_type == "cable" else RolloutRecord.box_code
        for candidate in db.query(RolloutRecord).filter(code_attr != "").all():
            if candidate.record_id == row.record_id or rollout_record_code_type(candidate) != code_type:
                continue
            if rollout_area_key(candidate.area) != rollout_area_key(area):
                continue
            if rollout_xbox_key(candidate.related_to_xbox) != rollout_xbox_key(xbox):
                continue
            saved_code = candidate.cable_code if code_type == "cable" else candidate.box_code
            if rollout_code_key(saved_code) == rollout_code_key(raw_code):
                duplicates.append(candidate)

        done_duplicate = next((candidate for candidate in duplicates if rollout_norm(candidate.status) == "done"), None)
        if done_duplicate:
            raise HTTPException(status_code=400, detail=f"Code already saved as Done in {done_duplicate.record_id}")

    warnings: list[dict] = []
    in_progress = next((candidate for candidate in duplicates if rollout_norm(candidate.status) in {"inprogress", "planned", "blocked"}), None)
    if in_progress:
        warnings.append({"type": "duplicate_in_progress", "message": "Code exists in another non-Done record", "record": rollout_duplicate_details(in_progress)})

    ref = matches[0] if matches else {}
    expected_len = int(ref.get("cable_length_m") or 0)
    if code_type == "cable" and expected_len:
        length_match = re.search(r"(\d+)\s*m", material_type, flags=re.I)
        entered_len = int(length_match.group(1)) if length_match else 0
        if entered_len and entered_len != expected_len:
            warnings.append({"type": "cable_length_mismatch", "message": f"Planned length is {expected_len}m, selected material looks {entered_len}m"})
    if code_type == "box":
        mismatch = rollout_box_type_mismatch_message(ref.get("box_type") or "", material_type)
        if mismatch:
            warnings.append({"type": "box_type_mismatch", "message": mismatch})

    if warnings and not first_value(data, "confirm_warnings", "confirmed", default=False):
        return {"success": False, "needs_confirmation": True, "warnings": warnings, "message": "Confirm warnings before saving"}

    before = row_to_record(row)
    row.date = date
    row.supervisor_name = supervisor_name
    row.team_leader = team_leader
    row.city = city
    row.area = area
    row.activity = activity
    row.related_to_xbox = xbox
    row.item = item
    row.material_type = material_type
    row.mount_type = mount_type
    row.item_serial = item_serial
    row.planned_quantity = planned_quantity
    row.actual = actual
    row.stock_remaining = stock_remaining
    row.status = status
    row.laser = laser
    row.acceptance = acceptance
    row.scan = scan
    row.labeling = labeling
    row.olt = olt
    row.cable_route = cable_route
    row.notes = notes
    row.cable_code = raw_code if code_type == "cable" else ""
    row.box_code = raw_code if code_type == "box" else ""
    after = row_to_record(row)
    log_audit(
        db,
        "edit_rollout_field_entry",
        "rollout_record",
        row.record_id,
        request_actor(request),
        {"program": request.state.program, "before": before, "after": after},
    )
    db.commit()
    clear_warehouse_cache()
    clear_rollout_db_cache()
    db.refresh(row)
    return {"success": True, "message": "Field Entry updated", "record": row_to_record(row), "summary": rollout_entry_summary_from_db(request, db), "warnings": warnings}


@app.delete("/api/warehouse/rollout-field-entry/{record_id}")
def delete_rollout_field_entry(record_id: str, data: dict, request: Request, db: Session = Depends(db_session)):
    require_roles(request, "Requester", "Admin")

    row = (
        db.query(RolloutRecord)
        .filter(RolloutRecord.record_id == str(record_id).strip())
        .with_for_update()
        .first()
    )
    if row is None:
        raise HTTPException(status_code=404, detail="Field Entry record was not found")
    reject_confirmed_rollout_edit(db, row)

    deleted = row_to_record(row)
    log_audit(
        db,
        "delete_rollout_field_entry",
        "rollout_record",
        row.record_id,
        request_actor(request),
        {"program": request.state.program, "deleted": deleted},
    )
    db.delete(row)
    db.commit()
    clear_warehouse_cache()
    clear_rollout_db_cache()
    return {"success": True, "message": "Field Entry deleted", "record_id": str(record_id).strip(), "summary": rollout_entry_summary_from_db(request, db)}


@app.get("/api/warehouse/rollout-source-check")
def rollout_source_check(request: Request, program: str = DEFAULT_PROGRAM, db: Session = Depends(db_session)):
    require_roles(request, "Admin", "Management")
    if is_single_ran(program):
        return {
            "success": True,
            "checked_at": datetime.now(TRIPOLI_TZ).isoformat(),
            "sources": [],
            "source": "disabled",
        }
    query = rollout_record_query(request, db)
    count = int(query.order_by(None).count())
    latest = (
        query.with_entities(RolloutRecord.record_id, RolloutRecord.date, RolloutRecord.entry_time)
        .order_by(func.coalesce(func.nullif(func.trim(RolloutRecord.entry_time), ""), RolloutRecord.date).desc())
        .first()
    )
    return {
        "success": True,
        "checked_at": datetime.now(TRIPOLI_TZ).isoformat(),
        "source": "database",
        "sources": [
            {
                "source": "supabase",
                "ok": True,
                "count": count,
                "latest_id": latest.record_id if latest else "",
                "latest_date": str((latest.entry_time or latest.date) if latest else "")[:10],
            }
        ],
    }


@app.get("/api/warehouse/summary")
def warehouse_summary(program: str = DEFAULT_PROGRAM, db: Session = Depends(db_session)):
    program_key = normalize_program(program)
    warehouse_count = db.query(func.count(Warehouse.id)).filter(
        Warehouse.program == program_key,
        or_(Warehouse.status.is_(None), Warehouse.status != VIRTUAL_DAMAGE_WAREHOUSE_STATUS),
    ).scalar_subquery()
    technician_count = db.query(func.count(Technician.id)).filter(
        Technician.program == program_key,
    ).scalar_subquery()
    product_count = db.query(func.count(Product.id)).filter(
        Product.program == program_key,
    ).scalar_subquery()
    movement_count = db.query(func.count(StockMovement.id)).filter(
        StockMovement.program == program_key,
        or_(StockMovement.warehouse_id.is_(None), StockMovement.warehouse_id.in_(regular_warehouse_ids_query(db, program_key))),
    ).scalar_subquery()
    open_serial_count = db.query(func.count(ProductSerial.id)).filter(
        ProductSerial.program == program_key,
        ProductSerial.status.in_(["in_warehouse", "with_technician"]),
    ).scalar_subquery()
    inventory_receive_total = db.query(func.coalesce(func.sum(StockMovement.quantity), 0)).filter(
        StockMovement.program == program_key,
        StockMovement.movement_type == "receive",
        StockMovement.note.like("Inventory receive:%"),
    ).scalar_subquery()
    counts = db.query(
        warehouse_count.label("warehouses"),
        technician_count.label("technicians"),
        product_count.label("products"),
        movement_count.label("stock_movements"),
        open_serial_count.label("open_serials"),
        inventory_receive_total.label("inventory_receive_total"),
    ).one()
    return {
        "success": True,
        "program": program_key,
        "warehouses": counts.warehouses or 0,
        "technicians": counts.technicians or 0,
        "products": counts.products or 0,
        "stock_movements": counts.stock_movements or 0,
        "open_serials": counts.open_serials or 0,
        "inventory_receive_total": float(counts.inventory_receive_total or 0),
    }


@app.get("/api/warehouse/bootstrap")
def warehouse_bootstrap(request: Request, light: bool = False, viewer: str = "", role: str = "", program: str = DEFAULT_PROGRAM, db: Session = Depends(db_session)):
    program_key = normalize_program(program)
    viewer, role, requester_identity, manager_can_request = requisition_view_context(request, program_key)
    cache_user = normalize_usage_key(requester_identity) if manager_can_request else ""
    cache_key = f"{program_key}:{'light' if light else 'full'}:{normalize_usage_key(role)}:{normalize_usage_key(viewer)}:{cache_user}"
    cached = _warehouse_cache_get(cache_key)
    if cached is not None:
        return {**cached, "cached": True}

    started_at = time.perf_counter()
    section_times = {}
    section_details = {}

    def measured(name, callback):
        section_started_at = time.perf_counter()
        try:
            return callback()
        finally:
            section_times[name] = round((time.perf_counter() - section_started_at) * 1000, 1)

    balance_rows, reserved_quantities = measured(
        "stock_balances",
        lambda: _stock_balance_snapshot(request, program_key, db, diagnostics=section_details),
    )
    serialization_started_at = time.perf_counter()
    stock = {"balances": _stock_balances_payload(balance_rows, reserved_quantities)}
    section_details["stock_balance_serialization_ms"] = round((time.perf_counter() - serialization_started_at) * 1000, 1)
    usage = measured(
        "stock_usage",
        lambda: _stock_usage_payload(
            request,
            program_key,
            db,
            balance_rows=balance_rows,
            reserved_quantities=reserved_quantities,
        ),
    )
    movements = measured("movements", lambda: list_stock_movements(request, 12 if light else 40, program_key, db))
    mrs = measured(
        "material_requisitions",
        lambda: (
            list_material_requisition_headers(80, db=db, viewer=viewer, role=role, requester_identity=requester_identity, manager_can_request=manager_can_request, program=program_key, diagnostics=section_details)
            if light
            else list_material_requisitions(request, 200, viewer=viewer, role=role, program=program_key, db=db)
        ),
    )
    receipts = measured(
        "receive_orders",
        lambda: list_receive_order_headers(12, program_key, db) if light else list_receive_orders(request, limit=60, program=program_key, db=db),
    )
    transfers = measured(
        "transfers",
        lambda: (
            list_material_transfer_headers(120, db=db, viewer=viewer, role=role, program=program_key)
            if light
            else list_material_transfers(request, 200, viewer=viewer, role=role, program=program_key, db=db)
        ),
    )
    returns = measured(
        "returns",
        lambda: list_material_return_headers(120, program_key, db) if light else list_material_returns(request, 200, program_key, db),
    )
    scans = measured("scans", lambda: list_material_scans(request, 80 if light else 300, program_key, db))
    payload = {
        "success": True,
        "program": program_key,
        "programLabel": PROGRAM_LABELS[program_key],
        "partial": light,
        "summary": measured("summary", lambda: warehouse_summary(program_key, db)),
        "warehouses": measured("warehouses", lambda: list_warehouses(program_key, db))["warehouses"],
        "sites": measured("sites", lambda: list_sites(program_key, db))["sites"],
        "technicians": measured("technicians", lambda: list_technicians(program_key, db))["technicians"],
        "products": measured("products", lambda: list_products(program_key, db))["products"],
        "stockBalances": stock["balances"],
        "stockUsage": usage["usage"],
        "movements": movements["movements"],
        "mrs": mrs["requisitions"],
        "receipts": receipts["receipts"],
        "transfers": transfers["transfers"],
        "returns": returns["returns"],
        "scanLogs": scans["scans"],
        "damagedStock": measured("damaged_stock", lambda: virtual_damage_report(request, db, program_key)),
    }
    if not light:
        tech = measured("technician_balances", lambda: list_technician_balances(request, program_key, db))
        audit = measured(
            "audit_logs",
            lambda: list_audit_logs(request, 40, program_key, db)
            if current_user(request).role.strip().lower() == "admin"
            else {"logs": []},
        )
        payload.update(
            {
                "technicianBalances": tech["balances"],
                "audit": audit["logs"],
            }
        )
    total_ms = round((time.perf_counter() - started_at) * 1000, 1)
    if total_ms >= 2500:
        logger.warning(
            "warehouse_bootstrap_slow program=%s light=%s total_ms=%s sections_ms=%s details_ms=%s",
            program_key,
            light,
            total_ms,
            json.dumps(section_times, sort_keys=True),
            json.dumps(section_details, sort_keys=True),
        )
    _warehouse_cache_set(cache_key, payload)
    return payload


@app.get("/api/warehouse/warehouses")
def list_warehouses(program: str = DEFAULT_PROGRAM, db: Session = Depends(db_session)):
    program_key = normalize_program(program)
    rows = db.query(Warehouse).filter(
        Warehouse.program == program_key,
        or_(Warehouse.status.is_(None), Warehouse.status != VIRTUAL_DAMAGE_WAREHOUSE_STATUS),
    ).order_by(Warehouse.name).all()
    return {"success": True, "warehouses": [{"id": r.id, "program": program_key, "name": r.name, "location": r.location, "status": r.status} for r in rows]}


@app.get("/api/warehouse/sites")
def list_sites(program: str = DEFAULT_PROGRAM, db: Session = Depends(db_session)):
    program_key = normalize_program(program)
    rows = db.query(Site).filter(Site.program == program_key).order_by(Site.name).all()
    sites_by_name = {}
    for row in rows:
        name = canonical_site_area_name(row.name)
        key = "awladabushala" if name == "Awlad Abushala" else f"site:{row.id}"
        sites_by_name.setdefault(key, {
            "id": row.id, "program": program_key, "name": name,
            "site_inventory_enabled": bool(row.site_inventory_enabled),
        })
    sites = sorted(sites_by_name.values(), key=lambda site: site["name"].casefold())
    return {"success": True, "sites": sites}


@app.post("/api/warehouse/sites")
def create_site(data: SiteIn, request: Request, db: Session = Depends(db_session)):
    require_roles(request, "Admin")
    program_key = normalize_program(data.program)
    name = canonical_site_area_name(data.name)
    if not name:
        raise HTTPException(status_code=400, detail="Site ID is required")
    if name == "Awlad Abushala":
        existing = next(
            (
                row
                for row in db.query(Site).filter(Site.program == program_key).all()
                if canonical_site_area_name(row.name).casefold() == name.casefold()
            ),
            None,
        )
        if existing:
            return {"success": True, "site": {
                "id": existing.id, "program": program_key, "name": name,
                "site_inventory_enabled": bool(existing.site_inventory_enabled),
            }}
    elif name == "Al-Mansoura":
        existing = [
            row for row in db.query(Site).filter(Site.program == program_key).all()
            if canonical_site_area_name(row.name).casefold() == name.casefold()
        ]
        if len(existing) > 1:
            raise HTTPException(status_code=409, detail="Al-Mansoura has multiple Site records; resolve the duplicate IDs first")
        if existing:
            row = existing[0]
            return {"success": True, "site": {
                "id": row.id, "program": program_key, "name": name,
                "site_inventory_enabled": bool(row.site_inventory_enabled),
            }}
    row = Site(
        program=program_key,
        name=name,
        site_inventory_enabled=(program_key == DEFAULT_PROGRAM),
    )
    db.add(row)
    try:
        db.commit()
    except Exception as exc:
        db.rollback()
        raise HTTPException(status_code=400, detail="Site ID already exists") from exc
    db.refresh(row)
    clear_warehouse_cache()
    return {"success": True, "site": {
        "id": row.id, "program": program_key, "name": row.name,
        "site_inventory_enabled": bool(row.site_inventory_enabled),
    }}


def resolved_site_name(db: Session, program: str, site_value: str) -> str:
    value = str(site_value or "").strip()
    if not value.isdigit():
        return canonical_mr_history_area(value)
    site = db.query(Site).filter(Site.id == int(value), Site.program == normalize_program(program)).first()
    return canonical_mr_history_area(site.name if site else value)


@app.post("/api/warehouse/warehouses")
def create_warehouse(data: WarehouseIn, request: Request, db: Session = Depends(db_session)):
    require_roles(request, "Admin")
    program_key = normalize_program(data.program)
    row = Warehouse(program=program_key, name=data.name.strip(), location=data.location.strip())
    db.add(row)
    try:
        db.commit()
    except Exception as exc:
        db.rollback()
        raise HTTPException(status_code=400, detail="Warehouse name already exists") from exc
    db.refresh(row)
    clear_warehouse_cache()
    return {"success": True, "warehouse": {"id": row.id, "program": program_key, "name": row.name, "location": row.location, "status": row.status}}


@app.get("/api/warehouse/technicians")
def list_technicians(program: str = DEFAULT_PROGRAM, db: Session = Depends(db_session)):
    program_key = normalize_program(program)
    rows = db.query(Technician).filter(Technician.program == program_key).order_by(Technician.name).all()
    return {"success": True, "technicians": [{"id": r.id, "program": program_key, "name": r.name, "phone": r.phone, "status": r.status} for r in rows]}


@app.post("/api/warehouse/technicians")
def create_technician(data: TechnicianIn, request: Request, db: Session = Depends(db_session)):
    require_roles(request, "Admin")
    program_key = normalize_program(data.program)
    row = Technician(program=program_key, name=data.name.strip(), phone=data.phone.strip())
    db.add(row)
    db.commit()
    db.refresh(row)
    clear_warehouse_cache()
    return {"success": True, "technician": {"id": row.id, "program": program_key, "name": row.name, "phone": row.phone, "status": row.status}}


@app.get("/api/warehouse/products")
def list_products(program: str = DEFAULT_PROGRAM, db: Session = Depends(db_session)):
    program_key = normalize_program(program)
    rows = db.query(Product).filter(Product.program == program_key).order_by(Product.sku).all()
    return {"success": True, "products": [product_to_dict(r) for r in rows]}


@app.patch("/api/warehouse/products/{product_id}/vendor")
def update_product_vendor(product_id: int, data: ProductVendorIn, request: Request, db: Session = Depends(db_session)):
    require_roles(request, "Admin", "Management", "Warehouse Manager")
    program_key = normalize_program(data.program)
    product = db.query(Product).filter(Product.id == product_id, Product.program == program_key).first()
    if product is None:
        raise HTTPException(status_code=404, detail="Product not found")
    allowed = allowed_warehouse_ids(request, db, program_key)
    if allowed is not None:
        has_scoped_balance = db.query(StockBalance.id).filter(
            StockBalance.program == program_key,
            StockBalance.product_id == product.id,
            StockBalance.warehouse_id.in_(allowed),
        ).first()
        if has_scoped_balance is None:
            raise HTTPException(status_code=403, detail="You do not have access to this material")
    product.vendor = data.vendor.strip()
    log_audit(db, "update_product_vendor", "product", str(product.id), request_actor(request), {"vendor": product.vendor})
    db.commit()
    db.refresh(product)
    clear_warehouse_cache()
    return {"success": True, "product": product_to_dict(product)}


def scan_code_candidates(scanned: str) -> list[str]:
    candidates = [scanned]
    if re.fullmatch(r"\d+\.0+", scanned):
        candidates.append(scanned.split(".", 1)[0])
    elif re.fullmatch(r"\d+", scanned):
        candidates.append(f"{scanned}.00")
    return list(dict.fromkeys(candidates))


@app.get("/api/warehouse/scan-material")
def scan_material(code: str, warehouse_id: int | None = None, program: str = DEFAULT_PROGRAM, db: Session = Depends(db_session)):
    program_key = normalize_program(program)
    scanned = code.strip()
    if not scanned:
        raise HTTPException(status_code=400, detail="Scan code is required")
    candidates = scan_code_candidates(scanned)

    serial_row = (
        db.query(ProductSerial)
        .options(joinedload(ProductSerial.product))
        .filter(ProductSerial.program == program_key, ProductSerial.serial_number.in_(candidates))
        .first()
    )
    product = serial_row.product if serial_row else None
    match_type = "serial_number" if serial_row else ""

    if product is None:
        product = (
            db.query(Product)
            .filter(
                Product.program == program_key,
                or_(
                    Product.qr_code.in_(candidates),
                    Product.sku.in_(candidates),
                    Product.name.in_(candidates),
                    Product.item_detail.in_(candidates),
                )
            )
            .first()
        )
        if product:
            if product.qr_code in candidates:
                match_type = "qr_code"
            elif product.sku in candidates:
                match_type = "sku"
            elif product.name in candidates:
                match_type = "name"
            else:
                match_type = "item_detail"

    if product is None:
        raise HTTPException(status_code=404, detail=f"Material not found for scan: {scanned}")

    balance = None
    balances = []
    if warehouse_id:
        require_warehouse(db, warehouse_id, program_key)
        balance = (
            db.query(StockBalance)
            .filter(StockBalance.warehouse_id == warehouse_id, StockBalance.product_id == product.id, StockBalance.program == program_key)
            .first()
        )
    elif serial_row and serial_row.warehouse_id:
        warehouse_id = serial_row.warehouse_id
        require_warehouse(db, warehouse_id, program_key)
        balance = (
            db.query(StockBalance)
            .filter(StockBalance.warehouse_id == warehouse_id, StockBalance.product_id == product.id, StockBalance.program == program_key)
            .first()
        )
    else:
        balances = (
            db.query(StockBalance)
            .options(joinedload(StockBalance.warehouse))
            .filter(StockBalance.product_id == product.id, StockBalance.program == program_key, StockBalance.quantity > 0)
            .filter(StockBalance.warehouse_id.in_(regular_warehouse_ids_query(db, program_key)))
            .order_by(StockBalance.quantity.desc())
            .all()
        )
        if balances:
            balance = balances[0]
            warehouse_id = balance.warehouse_id

    return {
        "success": True,
        "scan": scanned,
        "match_type": match_type,
        "product": product_to_dict(product),
        "serial": {
            "serial_number": serial_row.serial_number,
            "status": serial_row.status,
            "warehouse_id": serial_row.warehouse_id,
            "technician_id": serial_row.technician_id,
        }
        if serial_row
        else None,
        "balance": balance.quantity if balance else 0,
        "warehouse_id": warehouse_id,
        "warehouse": balance.warehouse.name if balance and balance.warehouse else "",
        "balances": [
            {
                "warehouse_id": b.warehouse_id,
                "warehouse": b.warehouse.name if b.warehouse else "",
                "quantity": b.quantity,
            }
            for b in balances
        ],
    }


@app.get("/api/warehouse/material-scans")
def list_material_scans(request: Request, limit: int = 300, program: str = DEFAULT_PROGRAM, db: Session = Depends(db_session)):
    program_key = normalize_program(program)
    query = (
        db.query(MaterialScanLog)
        .options(
            joinedload(MaterialScanLog.requisition),
            joinedload(MaterialScanLog.product),
            joinedload(MaterialScanLog.warehouse),
        )
        .filter(MaterialScanLog.program == program_key)
        .order_by(MaterialScanLog.id.desc())
    )
    allowed = allowed_warehouse_ids(request, db, program_key)
    if allowed is not None:
        query = query.filter(MaterialScanLog.warehouse_id.in_(allowed))
    rows = query.limit(min(limit, 500)).all()
    return {"success": True, "scans": [scan_log_to_dict(r) for r in rows]}


@app.post("/api/warehouse/material-scans/scan-record")
def record_general_material_scan(data: MaterialScanIn, request: Request, db: Session = Depends(db_session)):
    require_roles(request, "Admin", "Management", "Warehouse Manager")
    data.actor = request_actor(request)
    program_key = normalize_program(data.program)
    scanned = data.code.strip()
    found = scan_material(scanned, None, program_key, db)
    product = require_product(db, found["product"]["id"], program_key)

    warehouse_id = found.get("warehouse_id")
    balance = float(found.get("balance") or 0)
    if not warehouse_id or balance <= 0:
        raise HTTPException(status_code=404, detail=f"Material found but not available in warehouse stock: {product.sku}")
    require_warehouse_access(request, db, warehouse_id, program_key)

    serial_number = found["serial"]["serial_number"] if found.get("serial") else ""
    if serial_number:
        duplicate = (
            db.query(MaterialScanLog)
            .filter(
                MaterialScanLog.program == program_key,
                MaterialScanLog.material_requisition_id.is_(None),
                MaterialScanLog.serial_number == serial_number,
            )
            .first()
        )
        if duplicate:
            raise HTTPException(status_code=400, detail=f"Serial already scanned in Scan History: {serial_number}")

    log = MaterialScanLog(
        material_requisition_id=None,
        program=program_key,
        product_id=product.id,
        warehouse_id=warehouse_id,
        scan_code=scanned,
        serial_number=serial_number,
        match_type=found["match_type"],
        status="in_stock",
        scanned_by=data.actor.strip() or "system",
        note="Warehouse stock scan",
    )
    db.add(log)
    log_audit(db, "scan_stock_lookup", "product", product.sku, data.actor, {"scan": scanned, "warehouse_id": warehouse_id})
    db.commit()
    db.refresh(log)
    clear_warehouse_cache()
    return {
        "success": True,
        "scan": scan_log_to_dict(log),
        "product": product_to_dict(product),
        "serial": found.get("serial"),
        "match_type": found["match_type"],
        "balance": balance,
        "warehouse": found.get("warehouse", ""),
    }


@app.post("/api/warehouse/material-requisitions/{requisition_id}/scan-record")
def record_material_scan(requisition_id: int, data: MaterialScanIn, request: Request, db: Session = Depends(db_session)):
    require_roles(request, "Admin", "Management", "Warehouse Manager")
    data.actor = request_actor(request)
    program_key = normalize_program(data.program)
    row = (
        db.query(MaterialRequisition)
        .options(selectinload(MaterialRequisition.items).joinedload(MaterialRequisitionItem.product), joinedload(MaterialRequisition.warehouse))
        .filter(MaterialRequisition.id == requisition_id, MaterialRequisition.program == program_key)
        .first()
    )
    if row is None:
        raise HTTPException(status_code=404, detail="MR not found")
    require_warehouse_access(request, db, row.warehouse_id, program_key)

    scanned = data.code.strip()
    found = scan_material(scanned, row.warehouse_id, program_key, db)
    product = require_product(db, found["product"]["id"], program_key)

    requested_qty = sum((item.quantity or 0) for item in row.items if item.product_id == product.id)
    if requested_qty <= 0:
        raise HTTPException(status_code=400, detail=f"Scanned material is not part of MR {row.order_number}")

    serial_number = found["serial"]["serial_number"] if found.get("serial") else ""
    if serial_number:
        duplicate = (
            db.query(MaterialScanLog)
            .filter(
                MaterialScanLog.program == program_key,
                MaterialScanLog.material_requisition_id == row.id,
                MaterialScanLog.serial_number == serial_number,
            )
            .first()
        )
        if duplicate:
            raise HTTPException(status_code=400, detail=f"Serial already scanned for MR {row.order_number}: {serial_number}")

    scanned_qty = (
        db.query(func.count(MaterialScanLog.id))
        .filter(
            MaterialScanLog.program == program_key,
            MaterialScanLog.material_requisition_id == row.id,
            MaterialScanLog.product_id == product.id,
            MaterialScanLog.status == "matched",
        )
        .scalar()
        or 0
    )
    if scanned_qty >= requested_qty:
        raise HTTPException(status_code=400, detail=f"Requested quantity already scanned for {product.sku}")

    log = MaterialScanLog(
        material_requisition_id=row.id,
        program=program_key,
        product_id=product.id,
        warehouse_id=row.warehouse_id,
        scan_code=scanned,
        serial_number=serial_number,
        match_type=found["match_type"],
        status="matched",
        scanned_by=data.actor.strip() or "system",
        note=f"MR {row.order_number}",
    )
    db.add(log)
    log_audit(db, "scan_material", "material_requisition", row.order_number, data.actor, {"scan": scanned, "sku": product.sku})
    db.commit()
    db.refresh(log)
    clear_warehouse_cache()
    return {
        "success": True,
        "scan": scan_log_to_dict(log),
        "product": product_to_dict(product),
        "serial": found.get("serial"),
        "match_type": found["match_type"],
        "balance": found["balance"],
        "scan_count": scanned_qty + 1,
        "requested_qty": requested_qty,
    }


@app.post("/api/warehouse/products")
def create_product(data: ProductIn, request: Request, db: Session = Depends(db_session)):
    require_roles(request, "Admin", "Management", "Warehouse Manager")
    program_key = normalize_program(data.program)
    sku = data.sku.strip()
    name = material_display_name(data.name.strip(), sku)
    row = Product(
        program=program_key,
        sku=sku,
        part_number=product_part_number(sku, data.part_number),
        category=data.category.strip(),
        name=name,
        item_detail=data.item_detail.strip(),
        vendor=data.vendor.strip(),
        qr_code=data.qr_code.strip(),
        unit=data.unit.strip() or "PCS",
        tracking_type=data.tracking_type,
        min_stock=data.min_stock,
    )
    db.add(row)
    try:
        db.commit()
    except Exception as exc:
        db.rollback()
        raise HTTPException(status_code=400, detail="Product SKU already exists") from exc
    db.refresh(row)
    clear_warehouse_cache()
    return {"success": True, "product": product_to_dict(row)}


@app.post("/api/warehouse/products/{product_id}/purge")
def purge_product(product_id: int, data: ProductPurgeIn, request: Request, db: Session = Depends(db_session)):
    require_roles(request, "Admin")
    actor = request_actor(request)
    product = db.get(Product, product_id)
    program_key = normalize_program(data.program)
    if product is None or normalize_program(getattr(product, "program", DEFAULT_PROGRAM)) != program_key:
        raise HTTPException(status_code=404, detail="Product not found")

    related_mrs = db.query(
        MaterialRequisition.id,
        MaterialRequisition.order_number,
        MaterialRequisition.status,
    ).filter(
        MaterialRequisition.program == program_key,
        MaterialRequisition.id.in_(
            db.query(MaterialRequisitionItem.requisition_id).filter(
                MaterialRequisitionItem.product_id == product.id
            )
        ),
    ).with_for_update().all()
    requisition_order_numbers = [row.order_number for row in related_mrs]
    has_issued_mr_line = any(str(row.status or "").strip().lower() == "issued" for row in related_mrs)
    has_site_issue = db.query(SiteMaterialMovement.id).filter(
        SiteMaterialMovement.program == program_key,
        SiteMaterialMovement.product_id == product.id,
        SiteMaterialMovement.document_type == "material_requisition",
        SiteMaterialMovement.event_type == "mr_issue",
    ).first() is not None
    has_warehouse_issue = db.query(StockMovement.id).filter(
        StockMovement.program == program_key,
        StockMovement.product_id == product.id,
        StockMovement.movement_type == "issue_to_technician",
        StockMovement.reference.in_(
            db.query(MaterialRequisition.order_number).filter(MaterialRequisition.program == program_key)
        ),
    ).first() is not None
    has_issue_audit = db.query(AuditLog.id).filter(
        AuditLog.action == "issue_material_requisition",
        AuditLog.entity_type == "material_requisition",
        AuditLog.entity_id.in_(requisition_order_numbers),
    ).first() is not None
    if has_issued_mr_line or has_site_issue or has_warehouse_issue or has_issue_audit:
        raise HTTPException(
            status_code=409,
            detail=(
                "This product is referenced by an issued material requisition. "
                "Its requisition and inventory history cannot be purged; use a controlled reversal/void workflow."
            ),
        )

    receive_order_ids = [row[0] for row in db.query(ReceiveOrderItem.receive_order_id).filter(ReceiveOrderItem.product_id == product.id).distinct().all()]
    issue_order_ids = [row[0] for row in db.query(IssueOrderItem.issue_order_id).filter(IssueOrderItem.product_id == product.id).distinct().all()]
    return_order_ids = [row[0] for row in db.query(MaterialReturnItem.return_id).filter(MaterialReturnItem.product_id == product.id).distinct().all()]
    transfer_order_ids = [row[0] for row in db.query(MaterialTransferItem.transfer_id).filter(MaterialTransferItem.product_id == product.id).distinct().all()]
    snapshot = product_to_dict(product)

    db.query(ProductSerial).filter(ProductSerial.product_id == product.id, ProductSerial.program == program_key).delete(synchronize_session=False)
    db.query(StockBalance).filter(StockBalance.product_id == product.id, StockBalance.program == program_key).delete(synchronize_session=False)
    db.query(TechnicianBalance).filter(TechnicianBalance.product_id == product.id, TechnicianBalance.program == program_key).delete(synchronize_session=False)
    db.query(StockMovement).filter(StockMovement.product_id == product.id, StockMovement.program == program_key).delete(synchronize_session=False)
    db.query(MaterialScanLog).filter(MaterialScanLog.product_id == product.id, MaterialScanLog.program == program_key).delete(synchronize_session=False)
    db.query(ReceiveOrderItem).filter(ReceiveOrderItem.product_id == product.id).delete(synchronize_session=False)
    db.query(IssueOrderItem).filter(IssueOrderItem.product_id == product.id).delete(synchronize_session=False)
    db.query(MaterialRequisitionItem).filter(MaterialRequisitionItem.product_id == product.id).delete(synchronize_session=False)
    db.query(MaterialReturnItem).filter(MaterialReturnItem.product_id == product.id).delete(synchronize_session=False)
    db.query(MaterialTransferItem).filter(MaterialTransferItem.product_id == product.id).delete(synchronize_session=False)

    for order_id in receive_order_ids:
        has_items = db.query(ReceiveOrderItem).filter(ReceiveOrderItem.receive_order_id == order_id).first()
        if has_items is None:
            db.query(ReceiveOrder).filter(ReceiveOrder.id == order_id).delete(synchronize_session=False)
    for order_id in issue_order_ids:
        has_items = db.query(IssueOrderItem).filter(IssueOrderItem.issue_order_id == order_id).first()
        if has_items is None:
            db.query(IssueOrder).filter(IssueOrder.id == order_id).delete(synchronize_session=False)
    for order_id in return_order_ids:
        has_items = db.query(MaterialReturnItem).filter(MaterialReturnItem.return_id == order_id).first()
        if has_items is None:
            db.query(MaterialReturn).filter(MaterialReturn.id == order_id).delete(synchronize_session=False)
    for order_id in transfer_order_ids:
        has_items = db.query(MaterialTransferItem).filter(MaterialTransferItem.transfer_id == order_id).first()
        if has_items is None:
            db.query(MaterialTransfer).filter(MaterialTransfer.id == order_id).delete(synchronize_session=False)

    db.delete(product)
    log_audit(db, "purge_product", "product", snapshot["sku"], actor, snapshot)
    db.commit()
    return {"success": True, "deleted": snapshot}


@app.get("/api/warehouse/stock-balances")
def list_stock_balances(request: Request, program: str = DEFAULT_PROGRAM, db: Session = Depends(db_session)):
    program_key = normalize_program(program)
    rows, reserved = _stock_balance_snapshot(request, program_key, db)
    return {"success": True, "balances": _stock_balances_payload(rows, reserved)}


def _stock_balance_rows(request: Request, program: str, db: Session) -> list[StockBalance]:
    program_key = normalize_program(program)
    query = (
        db.query(StockBalance)
        .options(joinedload(StockBalance.warehouse), joinedload(StockBalance.product))
        .filter(StockBalance.program == program_key)
        .filter(StockBalance.warehouse_id.in_(regular_warehouse_ids_query(db, program_key)))
        .order_by(StockBalance.warehouse_id, StockBalance.product_id)
    )
    allowed = allowed_warehouse_ids(request, db, program_key)
    if allowed is not None:
        query = query.filter(StockBalance.warehouse_id.in_(allowed))
    return query.all()


def _stock_balance_snapshot(request: Request, program: str, db: Session, diagnostics: dict | None = None):
    started_at = time.perf_counter()
    rows = _stock_balance_rows(request, program, db)
    if diagnostics is not None:
        diagnostics["stock_balance_read_ms"] = round((time.perf_counter() - started_at) * 1000, 1)
        diagnostics["stock_balance_rows"] = len(rows)
    started_at = time.perf_counter()
    reserved = reserved_stock_quantities(db, program)
    if diagnostics is not None:
        diagnostics["stock_reservations_ms"] = round((time.perf_counter() - started_at) * 1000, 1)
        diagnostics["stock_reservation_keys"] = len(reserved)
    return rows, reserved


def _stock_balances_payload(rows: list[StockBalance], reserved: dict[tuple[int, int], float]) -> list[dict]:
    return [balance_to_dict(row, reserved.get((row.warehouse_id, row.product_id), 0)) for row in rows]


def rollout_stock_usage_aggregate_rows(db: Session) -> list[dict]:
    rows = (
        db.query(
            RolloutRecord.city.label("city"),
            RolloutRecord.area.label("area"),
            RolloutRecord.material_type.label("material_type"),
            RolloutRecord.item.label("item"),
            func.sum(RolloutRecord.actual).label("actual"),
        )
        .group_by(RolloutRecord.city, RolloutRecord.area, RolloutRecord.material_type, RolloutRecord.item)
        .all()
    )
    return [
        {"city": row.city or "", "Area": row.area or "", "material type": row.material_type or "", "item": row.item or "", "actual": float(row.actual or 0)}
        for row in rows
    ]


def rollout_stock_coverage_aggregate_rows(db: Session) -> list[dict]:
    date_token = case(
        (func.length(func.trim(func.coalesce(RolloutRecord.date, ""))) > 0,
         func.substr(func.trim(func.coalesce(RolloutRecord.date, "")), 1, 10)),
        else_=func.substr(func.trim(func.coalesce(RolloutRecord.entry_time, "")), 1, 10),
    )
    positive_actual = func.sum(case((RolloutRecord.actual > 0, RolloutRecord.actual), else_=0.0))
    rows = (
        db.query(
            RolloutRecord.city.label("city"),
            RolloutRecord.area.label("area"),
            RolloutRecord.material_type.label("material_type"),
            RolloutRecord.item.label("item"),
            RolloutRecord.status.label("status"),
            date_token.label("date_token"),
            positive_actual.label("actual"),
        )
        .group_by(
            RolloutRecord.city,
            RolloutRecord.area,
            RolloutRecord.material_type,
            RolloutRecord.item,
            RolloutRecord.status,
            date_token,
        )
        .all()
    )
    return [
        {
            "city": row.city or "",
            "Area": row.area or "",
            "material type": row.material_type or "",
            "item": row.item or "",
            "staus": row.status or "",
            "Date": row.date_token or "",
            "actual": float(row.actual or 0),
        }
        for row in rows
    ]


def rollout_material_usage_aggregate_rows(db: Session) -> tuple[list[dict], int]:
    positive_actual = func.sum(case((RolloutRecord.actual > 0, RolloutRecord.actual), else_=0.0))
    rows = (
        db.query(
            RolloutRecord.area.label("area"),
            RolloutRecord.material_type.label("material_type"),
            RolloutRecord.item.label("item"),
            RolloutRecord.status.label("status"),
            positive_actual.label("actual"),
        )
        .group_by(RolloutRecord.area, RolloutRecord.material_type, RolloutRecord.item, RolloutRecord.status)
        .all()
    )
    count = int(db.query(func.count(RolloutRecord.id)).scalar() or 0)
    return ([
        {
            "Area": row.area or "",
            "material type": row.material_type or "",
            "item": row.item or "",
            "status": row.status or "",
            "actual": float(row.actual or 0),
        }
        for row in rows
    ], count)


SITE_TRANSFER_USAGE_EVENTS = (
    "site_transfer_dispatched",
    "site_transfer_dispatch_reversed",
    "site_transfer_received",
    "site_transfer_receipt_reversed",
)
SITE_TRANSFER_OUT_EVENTS = frozenset({
    "site_transfer_dispatched",
    "site_transfer_dispatch_reversed",
})


def site_transfer_usage_aggregate_rows(db: Session, program: str, site_ids=None) -> list[dict]:
    """Return net approved transfer movements grouped by numeric site/product and event."""
    program_key = normalize_program(program)
    query = (
        db.query(
            SiteMaterialMovement.site_id,
            SiteMaterialMovement.product_id,
            Site.name.label("site_name"),
            Product.name.label("product_name"),
            Product.sku.label("sku"),
            Product.unit.label("uom"),
            SiteMaterialMovement.event_type,
            func.sum(SiteMaterialMovement.quantity_delta).label("quantity_delta"),
        )
        .join(Site, Site.id == SiteMaterialMovement.site_id)
        .join(Product, Product.id == SiteMaterialMovement.product_id)
        .filter(
            SiteMaterialMovement.program == program_key,
            Site.program == program_key,
            Product.program == program_key,
            SiteMaterialMovement.status == "approved",
            SiteMaterialMovement.event_type.in_(SITE_TRANSFER_USAGE_EVENTS),
        )
    )
    if site_ids is not None:
        query = query.filter(SiteMaterialMovement.site_id.in_(site_ids or {-1}))
    rows = query.group_by(
        SiteMaterialMovement.site_id,
        SiteMaterialMovement.product_id,
        Site.name,
        Product.name,
        Product.sku,
        Product.unit,
        SiteMaterialMovement.event_type,
    ).all()
    return [{
        "site_id": row.site_id,
        "product_id": row.product_id,
        "site": row.site_name or "",
        "material": material_display_name(row.product_name, row.sku),
        "sku": row.sku or "",
        "uom": row.uom or "PCS",
        "event_type": row.event_type,
        "quantity_delta": row.quantity_delta or 0,
    } for row in rows]


def _stock_usage_payload(
    request: Request,
    program: str,
    db: Session,
    balance_rows: list[StockBalance] | None = None,
    reserved_quantities: dict[tuple[int, int], float] | None = None,
):
    program_key = normalize_program(program)
    balances = balance_rows if balance_rows is not None else _stock_balance_rows(request, program_key, db)
    reserved = reserved_quantities if reserved_quantities is not None else reserved_stock_quantities(db, program_key)
    movement_types = ("receive", "return_in", "transfer_in", "issue_to_technician", "adjustment")
    movement_totals = {
        (warehouse_id, product_id): (received or 0, consumed or 0, adjustment or 0)
        for warehouse_id, product_id, received, consumed, adjustment in (
            db.query(
                StockMovement.warehouse_id,
                StockMovement.product_id,
                func.sum(case((StockMovement.movement_type.in_(("receive", "return_in", "transfer_in")), StockMovement.quantity), else_=0)),
                func.sum(case((StockMovement.movement_type == "issue_to_technician", -StockMovement.quantity), else_=0)),
                func.sum(case((StockMovement.movement_type == "adjustment", StockMovement.quantity), else_=0)),
            )
            .filter(
                StockMovement.program == program_key,
                StockMovement.warehouse_id.isnot(None),
                StockMovement.movement_type.in_(movement_types),
            )
            .group_by(StockMovement.warehouse_id, StockMovement.product_id)
            .all()
        )
    }
    rollout_consumed_by_warehouse_material: dict[tuple[str, str], float] = {}
    rollout_rows = rollout_stock_usage_aggregate_rows(db) if not is_single_ran(program_key) else []
    for record in rollout_rows:
        material = str(record.get("material type") or record.get("item") or "").strip()
        if not material:
            continue
        material_key = canonical_material_key(material)
        if not material_key:
            continue
        actual = safe_float(record.get("actual"))
        warehouse_key = rollout_warehouse_key(record)
        if warehouse_key:
            key = (warehouse_key, material_key)
            rollout_consumed_by_warehouse_material[key] = rollout_consumed_by_warehouse_material.get(key, 0) + actual

    usage_rows = []
    for balance in balances:
        key = (balance.warehouse_id, balance.product_id)
        total_received, total_consumed, total_adjustment = movement_totals.get(key, (0, 0, 0))
        remaining = balance.quantity or 0
        reserved_pending = float(reserved.get(key, 0) or 0)
        available_stock = max(float(remaining or 0) - reserved_pending, 0)
        display_total = remaining + total_consumed
        denominator = display_total if display_total > 0 else total_received
        usage_percent = round((total_consumed / denominator) * 100, 2) if denominator else 0
        product_name = product_display_name(balance.product)
        material_key = canonical_material_key(product_name or (balance.product.sku if balance.product else ""))
        warehouse_key = normalize_usage_key(balance.warehouse.name if balance.warehouse else "")
        rollout_consumed = rollout_consumed_by_warehouse_material.get((warehouse_key, material_key), 0)
        remaining_after_rollout = display_total - rollout_consumed
        rollout_usage_percent = round((rollout_consumed / display_total) * 100, 2) if display_total else 0
        usage_rows.append(
            {
                "warehouse_id": balance.warehouse_id,
                "warehouse": balance.warehouse.name if balance.warehouse else "",
                "product_id": balance.product_id,
                "sku": balance.product.sku if balance.product else "",
                "part_number": product_part_number(balance.product.sku if balance.product else "", balance.product.part_number if balance.product else ""),
                "product": product_name,
                "vendor": str(balance.product.vendor or "") if balance.product else "",
                "unit": balance.product.unit if balance.product else "",
                "total_received": display_total,
                "received_movements": total_received,
                "total_consumed": total_consumed,
                "total_adjustment": total_adjustment,
                "remaining": remaining,
                "wh_remaining": remaining,
                "reserved_pending": reserved_pending,
                "available_stock": available_stock,
                "usage_percent": usage_percent,
                "rollout_consumed_qty": rollout_consumed,
                "remaining_after_rollout": remaining_after_rollout,
                "rollout_usage_percent": rollout_usage_percent,
            }
        )
    return {"success": True, "usage": usage_rows}


@app.get("/api/warehouse/stock-usage")
def list_stock_usage(request: Request, program: str = DEFAULT_PROGRAM, db: Session = Depends(db_session)):
    return _stock_usage_payload(request, program, db)


MONTHLY_NEED_REFERENCE = [
    {"warehouse": "Tripoli", "part_number": "14130BQC-010", "material": "4-coreCable_100m", "quantity": 100},
    {"warehouse": "Tripoli", "part_number": "14130BQC-011", "material": "4-coreCable_150m", "quantity": 100},
    {"warehouse": "Tripoli", "part_number": "14130BQC-012", "material": "4-coreCable_200m", "quantity": 100},
    {"warehouse": "Tripoli", "part_number": "14130BQC", "material": "4-coreCable_300m", "quantity": 100},
    {"warehouse": "Tripoli", "part_number": "14130BQC-001", "material": "4-coreCable_500m", "quantity": 100},
    {"warehouse": "Tripoli", "part_number": "52590160", "material": "Plum ring hook", "quantity": 1000},
    {"warehouse": "Tripoli", "part_number": "14137938-006", "material": "Single-Core Distribution Cable_200m", "quantity": 300},
    {"warehouse": "Tripoli", "part_number": "14137938-007", "material": "Single-Core Distribution Cable_250m", "quantity": 300},
    {"warehouse": "Tripoli", "part_number": "14137938-011", "material": "Single-Core Distribution Cable_5m", "quantity": 500},
    {"warehouse": "Misurata Lnet", "part_number": "14261299", "material": "END BOX avec 8 users capacity", "quantity": 1000},
    {"warehouse": "Misurata Lnet", "part_number": "14261785", "material": "HubBox", "quantity": 100},
    {"warehouse": "Misurata Lnet", "part_number": "52590919", "material": "Metal wedge clamping", "quantity": 3000},
    {"warehouse": "Misurata Lnet", "part_number": "14261388", "material": "Plastic Cable Storing Assembly", "quantity": 1100},
    {"warehouse": "Misurata Lnet", "part_number": "52590160", "material": "Plum ring hook", "quantity": 500},
    {"warehouse": "Misurata Lnet", "part_number": "21150804", "material": "Pole mounting assembly", "quantity": 3000},
    {"warehouse": "Misurata Lnet", "part_number": "14137938-004", "material": "Single-Core Distribution Cable_150m", "quantity": 200},
    {"warehouse": "Misurata Lnet", "part_number": "14137938-006", "material": "Single-Core Distribution Cable_200m", "quantity": 200},
    {"warehouse": "Misurata Lnet", "part_number": "14137938-007", "material": "Single-Core Distribution Cable_250m", "quantity": 200},
    {"warehouse": "Misurata Lnet", "part_number": "14137938", "material": "Single-Core Distribution Cable_50m", "quantity": 300},
    {"warehouse": "Misurata Lnet", "part_number": "14137938-001", "material": "Single-Core Distribution Cable_80m", "quantity": 100},
    {"warehouse": "Misurata Lnet", "part_number": "14261298", "material": "SUB BOX avec 8 users capacity", "quantity": 200},
    {"warehouse": "Misurata Lnet", "part_number": "14261816", "material": "XBOX", "quantity": 20},
]


@app.get("/api/warehouse/stock-coverage")
def list_stock_coverage(request: Request, program: str = DEFAULT_PROGRAM, db: Session = Depends(db_session)):
    program_key = normalize_program(program)
    window_days = 30
    cutoff = datetime.now(timezone.utc) - timedelta(days=window_days)
    cutoff_date = (datetime.now(TRIPOLI_TZ).date() - timedelta(days=window_days - 1))
    balances_query = (
        db.query(StockBalance)
        .options(joinedload(StockBalance.warehouse), joinedload(StockBalance.product))
        .filter(StockBalance.program == program_key)
        .order_by(StockBalance.warehouse_id, StockBalance.product_id)
    )
    allowed = allowed_warehouse_ids(request, db, program_key)
    if allowed is not None:
        if not allowed:
            return {"success": True, "window_days": window_days, "critical_days": 7, "warning_days": 14, "items": [], "monthly_replenishment": [], "manual_review": {"tripoli": [], "misurata": []}, "no_recent_consumption": {"tripoli": 0, "misurata": 0}}
        balances_query = balances_query.filter(StockBalance.warehouse_id.in_(allowed))
    balances = balances_query.all()
    movement_query = db.query(
        StockMovement.warehouse_id,
        StockMovement.product_id,
        StockMovement.movement_type,
        func.sum(StockMovement.quantity),
    ).filter(
        StockMovement.program == program_key,
        StockMovement.warehouse_id.isnot(None),
        StockMovement.warehouse_id.in_(regular_warehouse_ids_query(db, program_key)),
        StockMovement.movement_type.in_(["issue_to_technician", "return_in"]),
        StockMovement.created_at >= cutoff,
    )
    if allowed is not None:
        movement_query = movement_query.filter(StockMovement.warehouse_id.in_(allowed))
    movement_totals: dict[tuple[int, int], dict[str, float]] = {}
    for warehouse_id, product_id, movement_type, total in movement_query.group_by(
        StockMovement.warehouse_id, StockMovement.product_id, StockMovement.movement_type
    ).all():
        key = (warehouse_id, product_id)
        totals = movement_totals.setdefault(key, {"issued": 0.0, "returned": 0.0})
        quantity = float(total or 0)
        if movement_type == "issue_to_technician" and quantity < 0:
            totals["issued"] += -quantity
        elif movement_type == "return_in" and quantity > 0:
            totals["returned"] += quantity
    reserved = reserved_stock_quantities(db, program_key)
    needs_by_part = {
        (normalize_usage_key(row["warehouse"]), normalize_usage_key(row["part_number"])): row
        for row in MONTHLY_NEED_REFERENCE
    }
    needs_by_material = {
        (normalize_usage_key(row["warehouse"]), canonical_material_key(row["material"])): row
        for row in MONTHLY_NEED_REFERENCE
    }
    matched_needs: set[tuple[str, str]] = set()
    rollout_rows = rollout_stock_coverage_aggregate_rows(db) if not is_single_ran(program_key) else []
    rollout_rows = rollout_records_for_session(request, rollout_rows)
    rollout_material_keys: set[str] = set()
    rollout_material_cities: set[tuple[str, str]] = set()
    rollout_usage: dict[tuple[str, str], float] = {}
    rollout_city_usage: dict[tuple[str, str], float] = {}
    rollout_date_unknown: set[tuple[str, str]] = set()
    rollout_city_date_unknown: set[tuple[str, str]] = set()
    for record in rollout_rows:
        material = str(record.get("material type") or record.get("item") or "").strip()
        material_key = canonical_material_key(material)
        if not material_key:
            continue
        rollout_material_keys.add(material_key)
        status = normalize_usage_key(str(record.get("staus") or record.get("status") or ""))
        if status and status not in {"done", "completed", "installed"}:
            continue
        actual = safe_float(record.get("actual"))
        if actual <= 0:
            continue
        warehouse_key = rollout_warehouse_key(record)
        city = "tripoli" if "tripoli" in warehouse_key else "misurata" if "misurata" in warehouse_key else ""
        if city:
            rollout_material_cities.add((city, material_key))
        date_value = str(record.get("Date") or record.get("date") or "").strip()
        if not date_value:
            date_value = str(record.get("entry time") or "").strip()
        try:
            record_date = date.fromisoformat(date_value[:10])
        except (TypeError, ValueError):
            if warehouse_key:
                rollout_date_unknown.add((warehouse_key, material_key))
            if city:
                rollout_city_date_unknown.add((city, material_key))
            continue
        if not city:
            continue
        if record_date >= cutoff_date:
            key = (warehouse_key, material_key)
            rollout_usage[key] = rollout_usage.get(key, 0) + actual
            city_key = (city, material_key)
            rollout_city_usage[city_key] = rollout_city_usage.get(city_key, 0) + actual
    no_recent_consumption = {"tripoli": 0, "misurata": 0}
    manual_review = {"tripoli": [], "misurata": []}
    items = []
    coverage_groups: dict[tuple[str, int], dict] = {}
    monthly_replenishment = []
    for balance in balances:
        warehouse = balance.warehouse
        product = balance.product
        if warehouse is None or product is None:
            continue
        warehouse_key = normalize_usage_key(f"{warehouse.name} {warehouse.location or ''}")
        city = "tripoli" if "tripoli" in warehouse_key else "misurata" if "misurata" in warehouse_key else ""
        if not city:
            continue
        key = (balance.warehouse_id, balance.product_id)
        quantity = float(balance.quantity or 0)
        reserved_quantity = float(reserved.get(key, 0) or 0)
        available = max(quantity - reserved_quantity, 0)
        movement = movement_totals.get(key, {})
        issued = float(movement.get("issued", 0) or 0)
        returned = float(movement.get("returned", 0) or 0)
        material_key = canonical_material_key(product_display_name(product) or product.sku or "")
        rollout_balance_key = rollout_warehouse_key({"city": warehouse.name, "Area": warehouse.location or ""})
        city_material_key = (rollout_balance_key, material_key)
        product_part = product_part_number(product.sku or "", product.part_number or "")
        warehouse_material_key = normalize_usage_key(warehouse.name)
        need = needs_by_part.get((warehouse_material_key, normalize_usage_key(product_part))) or needs_by_material.get((warehouse_material_key, material_key))
        if need:
            matched_needs.add((warehouse_material_key, canonical_material_key(need["material"])))
        if material_key in rollout_material_keys:
            if city_material_key in rollout_date_unknown or city_material_key not in rollout_usage:
                if not need:
                    manual_review[city].append({
                        "warehouse": warehouse.name,
                        "product": product_display_name(product),
                        "sku": product.sku or "",
                        "part_number": product_part,
                        "unit": product.unit or "",
                        "reason": "missing_rollout_data",
                    })
                consumed = 0.0
                source = "manual_review"
            else:
                consumed = rollout_usage[city_material_key]
                source = "rollout"
        else:
            consumed = max(issued - returned, 0)
            source = "warehouse_net"
        coverage_key = (city, balance.product_id)
        coverage_group = coverage_groups.setdefault(coverage_key, {
            "city": city,
            "product_id": balance.product_id,
            "product": product_display_name(product),
            "sku": product.sku or "",
            "unit": product.unit or "",
            "available": 0.0,
            "issued": 0.0,
            "returned": 0.0,
            "consumed": 0.0,
            "consumption_source": "warehouse_net",
            "warehouse_ids": set(),
        })
        coverage_group["available"] += available
        coverage_group["issued"] += issued
        coverage_group["returned"] += returned
        coverage_group["warehouse_ids"].add(balance.warehouse_id)
        city_rollout_key = (city, material_key)
        if city_rollout_key in rollout_material_cities:
            if city_rollout_key in rollout_city_date_unknown or city_rollout_key not in rollout_city_usage:
                coverage_group["consumption_source"] = "manual_review"
                coverage_group["consumed"] = 0.0
            else:
                coverage_group["consumption_source"] = "rollout"
                coverage_group["consumed"] = rollout_city_usage[city_rollout_key]
        elif coverage_group["consumption_source"] != "manual_review":
            coverage_group["consumption_source"] = "warehouse_net"
        suggested = float(need["quantity"]) if need else max(consumed - available, 0)
        if not need and normalize_usage_key(product.unit or "") in {"pcs", "pc", "piece", "pieces", "unit", "units", "box", "boxes"}:
            suggested = float(math.ceil(suggested - 1e-9))
        if suggested > 0:
            monthly_replenishment.append({
                "warehouse_id": balance.warehouse_id,
                "warehouse": warehouse.name,
                "city": city,
                "product_id": balance.product_id,
                "product": product_display_name(product),
                "sku": product.sku or "",
                "part_number": product_part,
                "unit": product.unit or "",
                "issued_30d": issued,
                "returned_30d": returned,
                "net_consumed_30d": consumed,
                "consumption_source": source,
                "order_quantity_source": "provided_need" if need else "usage_calculation",
                "reference_needed_quantity": float(need["quantity"]) if need else None,
                "available": available,
                "suggested_quantity": suggested,
            })
    city_names = {"tripoli": "طرابلس · إجمالي المستودعات", "misurata": "مصراتة · Lnet + Free Zone"}
    for group in coverage_groups.values():
        city = group["city"]
        if group["consumption_source"] == "warehouse_net":
            consumed = max(group["issued"] - group["returned"], 0)
        else:
            consumed = float(group["consumed"] or 0)
        available = float(group["available"] or 0)
        if consumed <= 0:
            no_recent_consumption[city] += 1
            if available <= 0:
                status = "out_of_stock"
                coverage_days = 0
            else:
                continue
        else:
            daily_average = consumed / window_days
            coverage_days = available / daily_average
            status = "critical" if coverage_days < 7 else "warning" if coverage_days <= 14 else "normal"
            if status == "normal":
                continue
        warehouse_ids = sorted(group["warehouse_ids"])
        items.append({
            "warehouse_id": warehouse_ids[0] if len(warehouse_ids) == 1 else None,
            "warehouse_ids": warehouse_ids,
            "warehouse": city_names[city],
            "city": city,
            "product_id": group["product_id"],
            "product": group["product"],
            "sku": group["sku"],
            "unit": group["unit"],
            "available": available,
            "consumed_30d": consumed,
            "consumption_source": group["consumption_source"],
            "daily_average": consumed / window_days,
            "coverage_days": coverage_days,
            "status": status,
        })
    for need in MONTHLY_NEED_REFERENCE:
        warehouse_key = normalize_usage_key(need["warehouse"])
        material_key = canonical_material_key(need["material"])
        if (warehouse_key, material_key) in matched_needs:
            continue
        city = "tripoli" if "tripoli" in warehouse_key else "misurata"
        manual_review[city].append({
            "warehouse": need["warehouse"],
            "product": need["material"],
            "sku": "",
            "part_number": need["part_number"],
            "unit": "PCS",
            "reason": "need_item_not_found",
            "needed_quantity": need["quantity"],
        })
    items.sort(key=lambda item: (item["city"], item["coverage_days"], item["product"].casefold()))
    monthly_replenishment.sort(key=lambda item: (item["city"], -item["suggested_quantity"], item["product"].casefold()))
    for city in manual_review:
        manual_review[city].sort(key=lambda item: (item["product"].casefold(), item["warehouse"].casefold()))
    return {
        "success": True,
        "window_days": window_days,
        "critical_days": 7,
        "warning_days": 14,
        "items": items,
        "no_recent_consumption": no_recent_consumption,
        "manual_review": manual_review,
        "monthly_replenishment": monthly_replenishment,
    }


@app.get("/api/warehouse/operations-by-city")
def warehouse_operations_by_city(request: Request, program: str = DEFAULT_PROGRAM, db: Session = Depends(db_session)):
    program_key = normalize_program(program)
    allowed = allowed_warehouse_ids(request, db, program_key)
    warehouses = db.query(Warehouse).filter(
        Warehouse.program == program_key,
        or_(Warehouse.status.is_(None), Warehouse.status != VIRTUAL_DAMAGE_WAREHOUSE_STATUS),
    ).all()
    city_by_warehouse = {}
    visible_warehouse_ids = set()
    result = {
        "tripoli": {"label": "طرابلس", "accessible": allowed is None, "MR": {"total": 0, "pending": 0}, "TR": {"total": 0, "pending": 0}, "RT": {"total": 0, "pending": 0}},
        "misurata": {"label": "مصراتة", "accessible": allowed is None, "MR": {"total": 0, "pending": 0}, "TR": {"total": 0, "pending": 0}, "RT": {"total": 0, "pending": 0}},
    }

    for warehouse in warehouses:
        city_text = normalize_usage_key(f"{warehouse.name or ''} {warehouse.location or ''}")
        city = "tripoli" if "tripoli" in city_text or "طرابلس" in city_text else "misurata" if any(token in city_text for token in ("misurata", "misrata", "misrat", "مصرات")) else ""
        if not city:
            continue
        city_by_warehouse[warehouse.id] = city
        if allowed is None or warehouse.id in allowed:
            visible_warehouse_ids.add(warehouse.id)
            result[city]["accessible"] = True

    mr_rows = db.query(
        MaterialRequisition.warehouse_id,
        MaterialRequisition.status,
        func.count(MaterialRequisition.id),
    ).filter(MaterialRequisition.program == program_key)
    if allowed is not None:
        mr_rows = mr_rows.filter(MaterialRequisition.warehouse_id.in_(allowed))
    for warehouse_id, status, count in mr_rows.group_by(MaterialRequisition.warehouse_id, MaterialRequisition.status).all():
        city = city_by_warehouse.get(warehouse_id)
        if not city or warehouse_id not in visible_warehouse_ids:
            continue
        result[city]["MR"]["total"] += int(count or 0)
        if str(status or "").strip().lower() in {"draft", "pending_approval", "approved", "signed", "returned_for_edit"}:
            result[city]["MR"]["pending"] += int(count or 0)

    transfer_query = db.query(
        MaterialTransfer.from_warehouse_id,
        MaterialTransfer.to_warehouse_id,
        MaterialTransfer.status,
        func.count(MaterialTransfer.id),
    ).filter(MaterialTransfer.program == program_key)
    if allowed is not None:
        transfer_query = transfer_query.filter(or_(
            MaterialTransfer.from_warehouse_id.in_(allowed),
            MaterialTransfer.to_warehouse_id.in_(allowed),
        ))
    for from_id, to_id, status, count in transfer_query.group_by(
        MaterialTransfer.from_warehouse_id,
        MaterialTransfer.to_warehouse_id,
        MaterialTransfer.status,
    ).all():
        touched_cities = {
            city_by_warehouse[warehouse_id]
            for warehouse_id in (from_id, to_id)
            if warehouse_id in city_by_warehouse and warehouse_id in visible_warehouse_ids
        }
        for city in touched_cities:
            result[city]["TR"]["total"] += int(count or 0)
            if str(status or "").strip().lower() in {"pending_approval", "approved", "returned_for_edit"}:
                result[city]["TR"]["pending"] += int(count or 0)

    return_query = db.query(
        MaterialReturn.warehouse_id,
        MaterialReturn.status,
        func.count(MaterialReturn.id),
    ).filter(MaterialReturn.program == program_key)
    if allowed is not None:
        return_query = return_query.filter(MaterialReturn.warehouse_id.in_(allowed))
    for warehouse_id, status, count in return_query.group_by(MaterialReturn.warehouse_id, MaterialReturn.status).all():
        city = city_by_warehouse.get(warehouse_id)
        if not city or warehouse_id not in visible_warehouse_ids:
            continue
        result[city]["RT"]["total"] += int(count or 0)
        if str(status or "").strip().lower() == "pending_warehouse":
            result[city]["RT"]["pending"] += int(count or 0)

    return {"success": True, "program": program_key, "cities": result}


def user_can_view_material_return(row: MaterialReturn, viewer: str = "", role: str = "") -> bool:
    role_key = normalize_usage_key(role)
    viewer_key = normalize_usage_key(viewer)
    if role_key in {"admin", "management"}:
        return True
    if role_key == "warehousemanager":
        return warehouse_scope_matches(viewer, row.warehouse.name if row.warehouse else "")
    if role_key == "requester":
        return normalize_usage_key(row.returned_by) == viewer_key or normalize_usage_key(row.created_by) == viewer_key
    return False


@app.get("/api/warehouse/inventory-export.xlsx")
def export_inventory_excel(request: Request, warehouse: str = "", program: str = DEFAULT_PROGRAM, db: Session = Depends(db_session)):
    require_roles(request, "Admin", "Management", "Warehouse Manager")
    program_key = normalize_program(program)
    selected_warehouse = warehouse.strip()
    rows = list_stock_usage(request, program_key, db)["usage"]
    if normalize_usage_key(selected_warehouse) == "local":
        local_rows: dict[int, dict] = {}
        for row in rows:
            if normalize_usage_key(row.get("vendor") or "") != "local":
                continue
            product_id = int(row.get("product_id") or 0)
            item = local_rows.get(product_id)
            if item is None:
                item = {**row, "warehouse": "Local", "total_received": 0, "total_consumed": 0, "rollout_consumed_qty": 0, "wh_remaining": 0, "reserved_pending": 0, "available_stock": 0}
                local_rows[product_id] = item
            for field in ("total_received", "total_consumed", "rollout_consumed_qty", "wh_remaining", "reserved_pending", "available_stock"):
                item[field] += float(row.get(field) or 0)
        rows = list(local_rows.values())
        for row in rows:
            row["usage_percent"] = round((row["total_consumed"] / row["total_received"]) * 100, 2) if row["total_received"] else 0
    elif selected_warehouse:
        rows = [row for row in rows if row["warehouse"] == selected_warehouse]

    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "Inventory"
    sheet.append(["Warehouse", "Part #", "SKU", "Item", "Vendor", "Unit", "Total Stock", "Issued WH", "Rollout Used", "WH Remaining", "Reserved Pending", "Available", "Usage %"])
    for row in rows:
        sheet.append(
            [
                row["warehouse"],
                row["part_number"],
                row["sku"],
                row["product"],
                row["vendor"],
                row["unit"],
                row["total_received"],
                row["total_consumed"],
                row["rollout_consumed_qty"],
                row["wh_remaining"],
                row["reserved_pending"],
                row["available_stock"],
                row["usage_percent"] / 100,
            ]
        )
    for cell in sheet[1]:
        cell.font = cell.font.copy(bold=True)
    sheet.freeze_panes = "A2"
    sheet.auto_filter.ref = sheet.dimensions
    sheet.column_dimensions["A"].width = 22
    sheet.column_dimensions["B"].width = 20
    sheet.column_dimensions["C"].width = 18
    sheet.column_dimensions["D"].width = 46
    sheet.column_dimensions["E"].width = 24
    for column in ("F", "G", "H", "I", "J", "K", "L", "M"):
        sheet.column_dimensions[column].width = 16
    for cell in sheet["M"][1:]:
        cell.number_format = "0.0%"

    output = io.BytesIO()
    workbook.save(output)
    output.seek(0)
    suffix = re.sub(r"[^A-Za-z0-9_-]+", "-", selected_warehouse).strip("-") or "all-warehouses"
    return StreamingResponse(
        output,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="inventory-{suffix}.xlsx"'},
    )


@app.get("/api/warehouse/stock-matrix-export.xlsx")
def export_stock_matrix_excel(
    request: Request,
    warehouse_id: str = "",
    search: str = "",
    program: str = DEFAULT_PROGRAM,
    db: Session = Depends(db_session),
):
    user = current_user(request)
    program_key = normalize_program(program)
    role = user.role.strip().lower()
    can_see_damage = role in {"admin", "management", "warehouse manager"}
    allowed = allowed_warehouse_ids(request, db, program_key)
    warehouses_query = db.query(Warehouse).filter(
        Warehouse.program == program_key,
        or_(Warehouse.status.is_(None), Warehouse.status != VIRTUAL_DAMAGE_WAREHOUSE_STATUS),
    ).order_by(Warehouse.name)
    if allowed is not None:
        warehouses_query = warehouses_query.filter(Warehouse.id.in_(allowed))
    warehouses = warehouses_query.all()

    selected_warehouse = warehouse_id.strip()
    damage_only = selected_warehouse == "damage"
    if damage_only and not can_see_damage:
        raise HTTPException(status_code=403, detail="You do not have permission to export Damage stock")
    if selected_warehouse and not damage_only:
        try:
            selected_id = int(selected_warehouse)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail="Invalid warehouse") from exc
        if allowed is not None and selected_id not in allowed:
            raise HTTPException(status_code=403, detail="You do not have access to this warehouse")
        warehouses = [row for row in warehouses if row.id == selected_id]
        if not warehouses:
            raise HTTPException(status_code=404, detail="Warehouse not found")

    products = db.query(Product).filter(Product.program == program_key).order_by(Product.name, Product.sku).all()
    search_key = normalize_usage_key(search.strip())
    if search_key:
        products = [
            product for product in products
            if any(search_key in normalize_usage_key(value or "") for value in (
                product.name, product.item_detail, product.sku, product.part_number, product.qr_code
            ))
        ]

    balances = list_stock_balances(request, program_key, db)["balances"]
    warehouse_ids = {row.id for row in warehouses}
    quantities = {
        (row["warehouse_id"], row["product_id"]): row["quantity"]
        for row in balances
        if row["warehouse_id"] in warehouse_ids
    }
    damage_by_sku: dict[str, float] = {}
    if can_see_damage and (damage_only or not selected_warehouse):
        damage = virtual_damage_report(request, db, program_key)
        damage_by_sku = {
            normalize_usage_key(row.get("sku", "")): float(row.get("quantity", 0) or 0)
            for row in damage.get("items", [])
        }

    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "Warehouse Balance"
    columns = [] if damage_only else warehouses
    include_damage = can_see_damage and (damage_only or not selected_warehouse)
    sheet.append(["Material", "SKU", "Part #", *[row.name for row in columns], *( ["Damage"] if include_damage else [] )])
    for product in products:
        row = [
            material_display_name(product.name, product.sku) or product.item_detail or "-",
            product.sku or "",
            product_part_number(product.sku or "", product.part_number or ""),
        ]
        row.extend(float(quantities.get((warehouse.id, product.id), 0) or 0) for warehouse in columns)
        if include_damage:
            row.append(damage_by_sku.get(normalize_usage_key(product.sku or ""), 0))
        sheet.append(row)

    for cell in sheet[1]:
        cell.font = cell.font.copy(bold=True)
    sheet.freeze_panes = "D2"
    sheet.auto_filter.ref = sheet.dimensions
    sheet.column_dimensions["A"].width = 46
    sheet.column_dimensions["B"].width = 22
    sheet.column_dimensions["C"].width = 22
    for index in range(4, sheet.max_column + 1):
        sheet.column_dimensions[sheet.cell(row=1, column=index).column_letter].width = 20

    output = io.BytesIO()
    workbook.save(output)
    output.seek(0)
    suffix = "damage" if damage_only else re.sub(r"[^A-Za-z0-9_-]+", "-", warehouses[0].name).strip("-") if selected_warehouse and warehouses else "all-warehouses"
    return StreamingResponse(
        output,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="warehouse-balance-{suffix}.xlsx"'},
    )


@app.get("/api/warehouse/technician-balances")
def list_technician_balances(request: Request, program: str = DEFAULT_PROGRAM, db: Session = Depends(db_session)):
    require_roles(request, "Admin", "Management", "Warehouse Manager")
    program_key = normalize_program(program)
    query = (
        db.query(TechnicianBalance)
        .options(joinedload(TechnicianBalance.technician), joinedload(TechnicianBalance.product))
        .filter(TechnicianBalance.program == program_key)
        .order_by(TechnicianBalance.technician_id, TechnicianBalance.product_id)
    )
    allowed = allowed_warehouse_ids(request, db, program_key)
    if allowed is not None:
        technician_ids = [row[0] for row in db.query(IssueOrder.technician_id).filter(IssueOrder.program == program_key, IssueOrder.warehouse_id.in_(allowed)).distinct().all()]
        query = query.filter(TechnicianBalance.technician_id.in_(technician_ids))
    rows = query.all()
    return {"success": True, "balances": [technician_balance_to_dict(r) for r in rows]}


@app.get("/api/warehouse/technician-material-usage")
def list_technician_material_usage(request: Request, program: str = DEFAULT_PROGRAM, db: Session = Depends(db_session)):
    require_roles(request, "Admin", "Management", "Warehouse Manager")
    program_key = normalize_program(program)
    rows: dict[tuple[str, int], dict] = {}
    requisitions_query = (
        db.query(MaterialRequisition)
        .options(selectinload(MaterialRequisition.items).joinedload(MaterialRequisitionItem.product))
        .filter(MaterialRequisition.program == program_key)
        .order_by(MaterialRequisition.id.asc())
    )
    allowed = allowed_warehouse_ids(request, db, program_key)
    if allowed is not None:
        requisitions_query = requisitions_query.filter(MaterialRequisition.warehouse_id.in_(allowed))
    requisitions = requisitions_query.all()
    for requisition in requisitions:
        if requisition.status not in {"issued", "signed"}:
            continue
        technician_name = (requisition.receiver_name or "").strip()
        if not technician_name:
            continue
        area = (requisition.site_id or requisition.site_address or "").strip()
        for item in requisition.items:
            if not item.product_id:
                continue
            product = item.product
            key = (area or technician_name, item.product_id)
            current = rows.setdefault(
                key,
                {
                    "technician": technician_name,
                    "area": area,
                    "site_id": requisition.site_id,
                    "site_address": requisition.site_address,
                    "material": material_display_name(item.description or product_display_name(product), product.sku if product else ""),
                    "sku": item.model or (product.sku if product else ""),
                    "mr_issued_qty": 0,
                    "current_app_balance": 0,
                    "last_mr": "",
                    "last_sync": "",
                },
            )
            current["mr_issued_qty"] += item.quantity or 0
            current["last_mr"] = requisition.order_number

    balances = db.query(TechnicianBalance).filter(TechnicianBalance.program == program_key).all()
    for balance in balances:
        technician_name = balance.technician.name if balance.technician else ""
        if not technician_name:
            continue
        product = balance.product
        key = (technician_name, balance.product_id)
        current = rows.setdefault(
            key,
            {
                "technician": technician_name,
                "area": "",
                "site_id": "",
                "site_address": "",
                "material": product_display_name(product),
                "sku": product.sku if product else "",
                "mr_issued_qty": 0,
                "current_app_balance": 0,
                "last_mr": "",
                "last_sync": "",
            },
        )
        current["current_app_balance"] = balance.quantity or 0
        if not current["material"]:
            current["material"] = product_display_name(product)
        if not current["sku"]:
            current["sku"] = product.sku if product else ""

    today = local_today()
    usage = sorted(rows.values(), key=lambda row: (row["technician"], row["material"]))
    for row in usage:
        row["last_sync"] = today
    return {"success": True, "usage": usage}


def normalize_usage_key(value: str) -> str:
    return "".join(ch.lower() for ch in (value or "") if ch.isalnum())


def rollout_warehouse_key(record: dict) -> str:
    text = normalize_usage_key(f"{record.get('city') or ''} {record.get('Area') or ''}")
    if "freezone" in text:
        return normalize_usage_key("Misurata Free Zone")
    if any(token in text for token in ("misurata", "misrata", "misrat")):
        return normalize_usage_key("Misurata Lnet")
    if "tripoli" in text:
        return normalize_usage_key("Tripoli")
    return ""


def canonical_material_key(value: str) -> str:
    normalized_value = re.sub(
        r"(\d+)\.0+m(?=[^A-Za-z0-9]|$)",
        r"\1m",
        str(value or ""),
        flags=re.IGNORECASE,
    )
    key = normalize_usage_key(normalized_value)
    if not key:
        return ""

    length_match = re.search(r"(\d+)m", key) or re.search(r"(\d+)$", key)
    length = length_match.group(1) if length_match else ""
    if "dropcable" in key and length:
        return f"dropcable{length}m"
    if "distributioncable" in key and length:
        return f"distributioncable{length}m"
    if "corecable" in key and length and ("4core" in key or key.endswith("4")):
        return f"4corecable{length}m"

    aliases = {
        "subbox": ["subbox", "fat2810ss8a"],
        "endbox": ["endbox", "fat2810se8a"],
        "xbox": ["xbox", "ssc2802tx8b"],
        "hubbox": ["hubbox", "fat2811sh4b"],
        "atb": ["atb", "e00atb101"],
        "bigtail": ["bigtail", "pigtail", "l0524vdd"],
        # Check the longer P1_03 SKU first; it starts with the legacy P1 SKU.
        "metalwedgeclamping": ["metalwedgeclamping", "itc3301p103"],
        "plumringhook": ["plumringhook", "itc3301p1"],
        "stypeclamp": ["stypeclamp", "itc3103a1"],
        "polemountingassembly": ["polemountingassembly", "e00dkba04"],
        "plasticcablestoringassembly": ["plasticcablestoringassembly", "itc2102p2"],
    }
    for canonical, values in aliases.items():
        if any(alias in key for alias in values):
            return canonical
    return key


def is_workflow_role(value: str) -> bool:
    return normalize_usage_key(value) in {"approver", "approval", "admin"}


TECHNICIAN_USAGE_ALIASES = {
    "ali": ["علي قراب", "علي"],
    "hamza": ["حمزه بشايره", "حمزة بشايره", "حمزه", "حمزة"],
    "fathoi": ["فتحي", "fathi", "fathoi"],
}


def technician_usage_keys(name: str) -> set[str]:
    base = normalize_usage_key(name)
    keys = {base} if base else set()
    aliases = TECHNICIAN_USAGE_ALIASES.get(base, [])
    for alias in aliases:
        alias_key = normalize_usage_key(alias)
        if alias_key:
            keys.add(alias_key)
    return keys


def area_usage_keys(site_id: str, site_address: str) -> set[str]:
    source = site_id or site_address
    key = normalize_usage_key(source)
    return {key} if key else set()


def material_ledger_product_options(db: Session, program: str, query: str = "", product_id: int = 0) -> list[Product]:
    if product_id:
        product = db.query(Product).filter(Product.id == product_id, Product.program == normalize_program(program)).first()
        return [product] if product else []
    term = str(query or "").strip()
    if not term:
        return []
    needle = f"%{term.lower()}%"
    rows = (
        db.query(Product)
        .filter(
            Product.program == normalize_program(program),
            or_(
                func.lower(Product.sku).like(needle),
                func.lower(Product.name).like(needle),
                func.lower(Product.part_number).like(needle),
                func.lower(Product.qr_code).like(needle),
            )
        )
        .order_by(Product.name.asc(), Product.sku.asc())
        .limit(20)
        .all()
    )
    normalized = normalize_usage_key(term)
    return sorted(
        rows,
        key=lambda row: (
            normalize_usage_key(row.sku) != normalized,
            normalize_usage_key(row.name) != normalized,
            row.name,
            row.sku,
        ),
    )


def material_ledger_event(
    *,
    date: str,
    event_type: str,
    reference: str,
    warehouse: str = "",
    from_wh: str = "",
    to_wh: str = "",
    area: str = "",
    qty: float = 0,
    status: str = "",
    actor: str = "",
    note: str = "",
) -> dict:
    return {
        "date": str(date or ""),
        "type": event_type,
        "reference": reference,
        "warehouse": warehouse,
        "from": from_wh,
        "to": to_wh,
        "area": area,
        "quantity": qty or 0,
        "status": status,
        "actor": actor,
        "note": note,
    }


def initial_stock_reference_rows() -> list[dict]:
    """Return the FTTH opening stock imported from final_WH_tmp.xlsx."""
    global INITIAL_STOCK_REFERENCE_CACHE
    if INITIAL_STOCK_REFERENCE_CACHE is not None:
        return INITIAL_STOCK_REFERENCE_CACHE
    try:
        with open(INITIAL_STOCK_REFERENCE_PATH, "r", encoding="utf-8") as source:
            data = json.load(source)
        INITIAL_STOCK_REFERENCE_CACHE = list(data.get("rows") or [])
    except (OSError, ValueError, TypeError):
        logger.exception("Unable to load initial warehouse stock reference")
        INITIAL_STOCK_REFERENCE_CACHE = []
    return INITIAL_STOCK_REFERENCE_CACHE


@app.get("/api/warehouse/material-ledger")
def material_ledger(request: Request, query: str = "", product_id: int = 0, force: bool = False, program: str = DEFAULT_PROGRAM, db: Session = Depends(db_session)):
    program_key = normalize_program(program)
    products = material_ledger_product_options(db, program_key, query=query, product_id=product_id)
    selected = products[0] if products else None
    matches = [product_to_dict(row) for row in products]
    if selected is None:
        return {
            "success": True,
            "query": query,
            "matches": matches,
            "material": None,
            "summary": {},
            "stock_by_warehouse": [],
            "events": [],
        }

    events: list[dict] = []
    summary = {
        "total_received": 0,
        "mr_issued": 0,
        "tr_out": 0,
        "tr_in": 0,
        "returned": 0,
        "returned_good": 0,
        "returned_damaged": 0,
        "current_stock": 0,
    }

    balances = (
        db.query(StockBalance)
        .options(joinedload(StockBalance.warehouse))
        .filter(StockBalance.product_id == selected.id, StockBalance.program == program_key)
        .filter(StockBalance.warehouse_id.in_(regular_warehouse_ids_query(db, program_key)))
        .order_by(StockBalance.warehouse_id.asc())
        .all()
    )
    allowed = allowed_warehouse_ids(request, db, program_key)
    regular_ids = {row[0] for row in regular_warehouse_ids_query(db, program_key).all()}
    if allowed is not None:
        balances = [row for row in balances if row.warehouse_id in allowed]
    stock_by_warehouse = [
        {
            "warehouse_id": row.warehouse_id,
            "warehouse": row.warehouse.name if row.warehouse else "",
            "unit": selected.unit or "PCS",
            "current_stock": float(row.quantity or 0),
            "total_received": 0,
            "mr_issued": 0,
            "tr_out": 0,
            "tr_in": 0,
            "returned": 0,
            "returned_good": 0,
            "returned_damaged": 0,
        }
        for row in balances
    ]
    warehouse_rows = {row["warehouse_id"]: row for row in stock_by_warehouse}

    def warehouse_totals(warehouse_id: int | None, warehouse_name: str = "") -> dict | None:
        if warehouse_id is None or warehouse_id not in regular_ids or (allowed is not None and warehouse_id not in allowed):
            return None
        if warehouse_id not in warehouse_rows:
            warehouse_rows[warehouse_id] = {
                "warehouse_id": warehouse_id,
                "warehouse": warehouse_name,
                "unit": selected.unit or "PCS",
                "current_stock": 0,
                "total_received": 0,
                "mr_issued": 0,
                "tr_out": 0,
                "tr_in": 0,
                "returned": 0,
                "returned_good": 0,
                "returned_damaged": 0,
            }
            stock_by_warehouse.append(warehouse_rows[warehouse_id])
        return warehouse_rows[warehouse_id]

    summary["current_stock"] = sum(float(row.quantity or 0) for row in balances)

    # The legacy system_import orders are retained in the database temporarily,
    # but the dashboard must use final_WH_tmp.xlsx as its opening-stock source.
    if not is_single_ran(program_key):
        warehouses_by_key = {
            normalize_usage_key(row.name): row
            for row in db.query(Warehouse).filter(
                Warehouse.program == program_key,
                or_(Warehouse.status.is_(None), Warehouse.status != VIRTUAL_DAMAGE_WAREHOUSE_STATUS),
            ).all()
        }
        selected_sku = normalize_usage_key(selected.sku)
        for reference in initial_stock_reference_rows():
            if normalize_usage_key(reference.get("sku")) != selected_sku:
                continue
            warehouse = warehouses_by_key.get(normalize_usage_key(reference.get("warehouse")))
            if warehouse is None or (allowed is not None and warehouse.id not in allowed):
                continue
            qty = safe_float(reference.get("quantity"))
            summary["total_received"] += qty
            totals = warehouse_totals(warehouse.id, warehouse.name)
            if totals is not None:
                totals["total_received"] += qty
            events.append(
                material_ledger_event(
                    date="Reference",
                    event_type="Initial Stock",
                    reference="final_WH_tmp.xlsx",
                    warehouse=warehouse.name,
                    qty=qty,
                    status="confirmed",
                    actor="Reference",
                    note=reference.get("vendor") or "",
                )
            )

    receipts_query = (
        db.query(ReceiveOrder)
        .options(joinedload(ReceiveOrder.warehouse), selectinload(ReceiveOrder.items))
        .join(ReceiveOrderItem, ReceiveOrderItem.receive_order_id == ReceiveOrder.id)
        .filter(
            ReceiveOrderItem.product_id == selected.id,
            ReceiveOrder.program == program_key,
            ReceiveOrder.created_by != "system_import",
        )
        .order_by(ReceiveOrder.id.asc())
    )
    if allowed is not None:
        receipts_query = receipts_query.filter(ReceiveOrder.warehouse_id.in_(allowed))
    receipts = receipts_query.all()
    for receipt in receipts:
        qty = sum(float(item.quantity or 0) for item in receipt.items if item.product_id == selected.id)
        if receipt.status == "confirmed":
            summary["total_received"] += qty
            totals = warehouse_totals(receipt.warehouse_id, receipt.warehouse.name if receipt.warehouse else "")
            if totals is not None:
                totals["total_received"] += qty
        events.append(
            material_ledger_event(
                date=receipt.receipt_date or (receipt.created_at.date().isoformat() if receipt.created_at else ""),
                event_type="GRN",
                reference=receipt.order_number,
                warehouse=receipt.warehouse.name if receipt.warehouse else "",
                qty=qty,
                status=receipt.status,
                actor=receipt.created_by,
                note=receipt.supplier,
            )
        )

    requisitions_query = (
        db.query(MaterialRequisition)
        .options(joinedload(MaterialRequisition.warehouse), selectinload(MaterialRequisition.items))
        .join(MaterialRequisitionItem, MaterialRequisitionItem.requisition_id == MaterialRequisition.id)
        .filter(MaterialRequisitionItem.product_id == selected.id, MaterialRequisition.program == program_key)
        .order_by(MaterialRequisition.id.asc())
    )
    if allowed is not None:
        requisitions_query = requisitions_query.filter(MaterialRequisition.warehouse_id.in_(allowed))
    requisitions = requisitions_query.all()
    for requisition in requisitions:
        qty = sum(float(item.quantity or 0) for item in requisition.items if item.product_id == selected.id)
        if requisition.status in {"issued", "signed"}:
            summary["mr_issued"] += qty
            totals = warehouse_totals(requisition.warehouse_id, requisition.warehouse.name if requisition.warehouse else "")
            if totals is not None:
                totals["mr_issued"] += qty
            events.append(
                material_ledger_event(
                    date=requisition.creation_date or (requisition.created_at.date().isoformat() if requisition.created_at else ""),
                    event_type="MR",
                    reference=requisition.order_number,
                    warehouse=requisition.warehouse.name if requisition.warehouse else "",
                    area=requisition.site_id or requisition.site_address,
                    qty=qty,
                    status=requisition.status,
                    actor=requisition.requester_name or requisition.created_by,
                    note=requisition.team_leader or requisition.receiver_name,
                )
            )

    transfers_query = (
        db.query(MaterialTransfer)
        .options(
            joinedload(MaterialTransfer.from_warehouse),
            joinedload(MaterialTransfer.to_warehouse),
            selectinload(MaterialTransfer.items),
        )
        .join(MaterialTransferItem, MaterialTransferItem.transfer_id == MaterialTransfer.id)
        .filter(MaterialTransferItem.product_id == selected.id, MaterialTransfer.program == program_key)
        .order_by(MaterialTransfer.id.asc())
    )
    if allowed is not None:
        transfers_query = transfers_query.filter(or_(MaterialTransfer.from_warehouse_id.in_(allowed), MaterialTransfer.to_warehouse_id.in_(allowed)))
    transfers = transfers_query.all()
    for transfer in transfers:
        qty = sum(float(item.quantity or 0) for item in transfer.items if item.product_id == selected.id)
        if transfer.status == "transferred":
            summary["tr_out"] += qty
            summary["tr_in"] += qty
            from_name = transfer.from_warehouse.name if transfer.from_warehouse else ""
            to_name = transfer.to_warehouse.name if transfer.to_warehouse else ""
            from_totals = warehouse_totals(transfer.from_warehouse_id, from_name)
            to_totals = warehouse_totals(transfer.to_warehouse_id, to_name)
            if from_totals is not None:
                from_totals["tr_out"] += qty
            if to_totals is not None:
                to_totals["tr_in"] += qty
            common = {
                "date": transfer.transfer_date or (transfer.created_at.date().isoformat() if transfer.created_at else ""),
                "reference": transfer.transfer_number,
                "from_wh": from_name,
                "to_wh": to_name,
                "qty": qty,
                "status": transfer.status,
                "actor": transfer.requester_name or transfer.created_by,
                "note": transfer.reason or transfer.reference_no,
            }
            events.append(material_ledger_event(event_type="TR Out", warehouse=common["from_wh"], **common))
            events.append(material_ledger_event(event_type="TR In", warehouse=common["to_wh"], **common))

    returns_query = (
        db.query(MaterialReturn)
        .options(joinedload(MaterialReturn.warehouse), selectinload(MaterialReturn.items))
        .join(MaterialReturnItem, MaterialReturnItem.return_id == MaterialReturn.id)
        .filter(MaterialReturnItem.product_id == selected.id, MaterialReturn.program == program_key)
        .order_by(MaterialReturn.id.asc())
    )
    if allowed is not None:
        returns_query = returns_query.filter(MaterialReturn.warehouse_id.in_(allowed))
    returns = returns_query.all()
    for returned in returns:
        selected_items = [item for item in returned.items if item.product_id == selected.id]
        damaged_qty = sum(float(item.quantity or 0) for item in selected_items if return_condition_is_damaged(item.condition))
        good_qty = sum(float(item.quantity or 0) for item in selected_items if not return_condition_is_damaged(item.condition))
        qty = good_qty + damaged_qty
        if returned.status == "confirmed":
            summary["returned"] += qty
            summary["returned_good"] += good_qty
            summary["returned_damaged"] += damaged_qty
            totals = warehouse_totals(returned.warehouse_id, returned.warehouse.name if returned.warehouse else "")
            if totals is not None:
                totals["returned"] += qty
                totals["returned_good"] += good_qty
                totals["returned_damaged"] += damaged_qty
            events.append(
                material_ledger_event(
                    date=returned.return_date or (returned.created_at.date().isoformat() if returned.created_at else ""),
                    event_type="RN",
                    reference=returned.return_number,
                    warehouse=returned.warehouse.name if returned.warehouse else "",
                    area=returned.site_id or returned.site_address,
                    qty=qty,
                    status=returned.status,
                    actor=returned.returned_by or returned.created_by,
                    note=returned.reason,
                )
            )

    events.sort(key=lambda row: (row.get("date") or "", row.get("reference") or "", row.get("type") or ""), reverse=True)
    stock_by_warehouse.sort(key=lambda row: row["warehouse"])
    return {
        "success": True,
        "query": query,
        "matches": matches,
        "material": product_to_dict(selected),
        "summary": summary,
        "stock_by_warehouse": stock_by_warehouse,
        "events": events[:1000],
    }


class SiteInventoryOpenFieldReconciliationRequest(BaseModel):
    program: str = "FTTH"
    apply: bool = False
    expected_digest: str = ""


def _open_field_decimal(value) -> Decimal:
    try:
        amount = Decimal(str(value or 0))
        if not amount.is_finite():
            raise ValueError("non-finite")
        normalized = amount.quantize(Decimal("0.000001"))
        if normalized != amount:
            raise ValueError("precision")
        return normalized
    except Exception as exc:
        raise HTTPException(status_code=409, detail="Open in Field contains a non-numeric quantity") from exc


def _open_field_site_id(raw_area: str, site_keys: dict[str, set[int]], active_ids: set[int], blockers: list[dict]):
    key = normalize_usage_key(canonical_rollout_usage_area(raw_area))
    candidates = site_keys.get(key, set())
    if not candidates or not (candidates & active_ids):
        return None
    if len(candidates) != 1 or len(candidates & active_ids) != 1:
        blockers.append({
            "type": "ambiguous_site",
            "area": raw_area,
            "candidate_site_ids": sorted(candidates),
        })
        return None
    return next(iter(candidates))


def build_open_field_site_inventory_snapshot(db: Session, request: Request, program: str) -> dict:
    """Calculate the existing Warehouse vs Field formula, resolved to active numeric inventory keys."""
    program_key = normalize_program(program)
    active_sites = db.query(Site).filter_by(
        program=program_key, site_inventory_enabled=True,
    ).order_by(Site.id).all()
    active_ids = {site.id for site in active_sites}
    if not active_sites:
        raise HTTPException(status_code=409, detail="No active Sites are configured for Site Inventory")
    all_sites = db.query(Site).filter_by(program=program_key).all()
    site_keys: dict[str, set[int]] = {}
    for site in all_sites:
        key = normalize_usage_key(canonical_rollout_usage_area(site.name))
        if key:
            site_keys.setdefault(key, set()).add(site.id)
    for alias in db.query(SiteAlias).filter_by(program=program_key).all():
        key = normalize_usage_key(canonical_rollout_usage_area(alias.display_alias))
        if key:
            site_keys.setdefault(key, set()).add(alias.site_id)

    products = db.query(Product).filter_by(program=program_key).all()
    products_by_id = {product.id: product for product in products}
    product_keys: dict[int, set[str]] = {}
    products_by_material_key: dict[str, set[int]] = {}
    for product in products:
        keys = {
            canonical_material_key(product_display_name(product)),
            canonical_material_key(product.sku or ""),
        }
        keys.discard("")
        product_keys[product.id] = keys
        for key in keys:
            products_by_material_key.setdefault(key, set()).add(product.id)

    groups: dict[tuple[int, str], dict] = {}
    blockers: list[dict] = []
    out_of_scope_areas: set[str] = set()

    def add_source(raw_area: str, material: str, qty, kind: str, product_id=None, uom="") -> None:
        site_id = _open_field_site_id(raw_area, site_keys, active_ids, blockers)
        if site_id is None:
            if raw_area and not any(blocker.get("area") == raw_area for blocker in blockers):
                out_of_scope_areas.add(str(raw_area).strip())
            return
        material_key = canonical_material_key(material)
        if not material_key:
            blockers.append({"type": "unmapped_material", "site_id": site_id, "material": material})
            return
        key = (site_id, material_key)
        group = groups.setdefault(key, {
            "site_id": site_id,
            "material_key": material_key,
            "issued": Decimal("0"),
            "rollout": Decimal("0"),
            "returned": Decimal("0"),
            "transferred_in": Decimal("0"),
            "transferred_out": Decimal("0"),
            "source_product_ids": set(),
            "source_uoms": set(),
            "rollout_present": False,
        })
        group[kind] += _open_field_decimal(qty)
        if product_id is not None:
            group["source_product_ids"].add(int(product_id))
        if kind == "rollout":
            group["rollout_present"] = True
        elif uom:
            group["source_uoms"].add(str(uom).strip().upper())
        else:
            blockers.append({
                "type": "missing_uom", "site_id": site_id,
                "material": material, "source": kind,
            })

    allowed = allowed_warehouse_ids(request, db, program_key)
    requisitions_query = (
        db.query(MaterialRequisition)
        .options(selectinload(MaterialRequisition.items).joinedload(MaterialRequisitionItem.product))
        .filter(
            MaterialRequisition.program == program_key,
            MaterialRequisition.status.in_(["issued", "signed"]),
        )
        .order_by(MaterialRequisition.id.asc())
    )
    if allowed is not None:
        requisitions_query = requisitions_query.filter(MaterialRequisition.warehouse_id.in_(allowed))
    for requisition in requisitions_query.all():
        raw_area = requisition.site_id or requisition.site_address or ""
        for item in requisition.items:
            quantity = _open_field_decimal(item.quantity)
            if quantity <= 0:
                continue
            product = item.product
            material = product_display_name(product) if product else str(item.description or "")
            material = material or (product.sku if product else "")
            material_key = canonical_material_key(material)
            if not material_key:
                continue
            add_source(
                raw_area, material, quantity, "issued",
                product_id=item.product_id, uom=item.uom,
            )

    returns_query = (
        db.query(MaterialReturn)
        .options(selectinload(MaterialReturn.items).joinedload(MaterialReturnItem.product))
        .filter(MaterialReturn.program == program_key, MaterialReturn.status == "confirmed")
        .order_by(MaterialReturn.id.asc())
    )
    if allowed is not None:
        returns_query = returns_query.filter(MaterialReturn.warehouse_id.in_(allowed))
    for returned in returns_query.all():
        raw_area = returned.site_id or returned.site_address or ""
        for item in returned.items:
            quantity = _open_field_decimal(item.quantity)
            if quantity <= 0:
                continue
            product = item.product
            material = product_display_name(product) if product else str(item.description or "")
            material = material or (product.sku if product else "")
            material_key = canonical_material_key(material)
            if not material_key:
                continue
            add_source(
                raw_area, material, quantity, "returned",
                product_id=item.product_id, uom=item.uom,
            )

    rollout_rows, _ = rollout_material_usage_aggregate_rows(db)
    for record in rollout_rows:
        raw_area = str(record.get("Area") or record.get("area") or "").strip()
        material = str(record.get("material type") or record.get("item") or "").strip()
        status = normalize_usage_key(str(record.get("status") or record.get("staus") or ""))
        if status and status not in {"done", "completed", "installed"}:
            continue
        actual = _open_field_decimal(record.get("actual"))
        if actual <= 0 or not material:
            continue
        add_source(raw_area, material, actual, "rollout")

    for movement in site_transfer_usage_aggregate_rows(db, program_key, active_ids):
        product = products_by_id.get(movement["product_id"])
        material = movement["material"] or (product.sku if product else "")
        material_key = canonical_material_key(material)
        site_id = movement["site_id"]
        if product is None or product.program != program_key:
            blockers.append({
                "type": "invalid_transfer_product",
                "site_id": site_id,
                "product_id": movement["product_id"],
            })
            continue
        if not material_key:
            blockers.append({
                "type": "unmapped_transfer_material",
                "site_id": site_id,
                "product_id": product.id,
                "material": material,
            })
            continue
        key = (site_id, material_key)
        group = groups.setdefault(key, {
            "site_id": site_id,
            "material_key": material_key,
            "issued": Decimal("0"),
            "rollout": Decimal("0"),
            "returned": Decimal("0"),
            "transferred_in": Decimal("0"),
            "transferred_out": Decimal("0"),
            "source_product_ids": set(),
            "source_uoms": set(),
            "rollout_present": False,
        })
        group["source_product_ids"].add(product.id)
        group["source_uoms"].add(str(movement["uom"] or "").strip().upper())
        quantity_delta = _open_field_decimal(movement["quantity_delta"])
        if movement["event_type"] in SITE_TRANSFER_OUT_EVENTS:
            group["transferred_out"] += -quantity_delta
        else:
            group["transferred_in"] += quantity_delta

    targets: dict[tuple[int, int], dict] = {}
    for (site_id, material_key), group in groups.items():
        source_ids = set(group["source_product_ids"])
        catalog_candidates = products_by_material_key.get(material_key, set())
        resolved_ids = set(source_ids)
        if group["rollout_present"] or not resolved_ids:
            if len(catalog_candidates) != 1:
                blockers.append({
                    "type": "unmapped_or_ambiguous_product",
                    "site_id": site_id,
                    "material_key": material_key,
                    "candidate_product_ids": sorted(catalog_candidates),
                })
                continue
            resolved_ids.update(catalog_candidates)
        if len(resolved_ids) != 1:
            blockers.append({
                "type": "ambiguous_product_identity",
                "site_id": site_id,
                "material_key": material_key,
                "candidate_product_ids": sorted(resolved_ids),
            })
            continue
        product_id = next(iter(resolved_ids))
        product = products_by_id.get(product_id)
        if product is None or product.program != program_key:
            blockers.append({
                "type": "invalid_product_id", "site_id": site_id,
                "product_id": product_id, "material_key": material_key,
            })
            continue
        if material_key not in product_keys.get(product_id, set()):
            blockers.append({
                "type": "product_material_conflict", "site_id": site_id,
                "product_id": product_id, "material_key": material_key,
            })
            continue
        expected_uom = str(product.unit or "PCS").strip().upper()
        if not expected_uom or any(unit != expected_uom for unit in group["source_uoms"]):
            blockers.append({
                "type": "uom_conflict", "site_id": site_id,
                "product_id": product_id, "expected_uom": expected_uom,
                "source_uoms": sorted(group["source_uoms"]),
            })
            continue
        pair = (site_id, product_id)
        row = targets.setdefault(pair, {
            "site_id": site_id, "product_id": product_id, "uom": expected_uom,
            "issued": Decimal("0"), "rollout": Decimal("0"),
            "returned": Decimal("0"), "transferred_in": Decimal("0"),
            "transferred_out": Decimal("0"), "target": Decimal("0"),
        })
        row["issued"] += group["issued"]
        row["rollout"] += group["rollout"]
        row["returned"] += group["returned"]
        row["transferred_in"] += group["transferred_in"]
        row["transferred_out"] += group["transferred_out"]
        row["target"] += (
            group["issued"] - group["rollout"] - group["returned"]
            + group["transferred_in"] - group["transferred_out"]
        )

    site_by_id = {site.id: site for site in active_sites}
    ledger_rows = db.query(
        SiteMaterialMovement.site_id,
        SiteMaterialMovement.product_id,
        func.sum(SiteMaterialMovement.quantity_delta),
    ).filter(
        SiteMaterialMovement.program == program_key,
        SiteMaterialMovement.status == "approved",
        SiteMaterialMovement.site_id.in_(active_ids or {-1}),
    ).group_by(SiteMaterialMovement.site_id, SiteMaterialMovement.product_id).all()
    ledger = {(site_id, product_id): _open_field_decimal(qty) for site_id, product_id, qty in ledger_rows}
    balance_rows = db.query(SiteBalance).filter(
        SiteBalance.program == program_key,
        SiteBalance.site_id.in_(active_ids or {-1}),
    ).all()
    balances = {
        (row.site_id, row.product_id): _open_field_decimal(row.on_hand_qty)
        for row in balance_rows
    }
    all_pairs = set(targets) | set(ledger) | set(balances)
    rows = []
    for site_id, product_id in sorted(all_pairs):
        site = site_by_id.get(site_id)
        product = products_by_id.get(product_id)
        if site is None or product is None:
            blockers.append({
                "type": "invalid_existing_inventory_identity",
                "site_id": site_id, "product_id": product_id,
            })
            continue
        target = targets.get((site_id, product_id), {}).get("target", Decimal("0"))
        ledger_qty = ledger.get((site_id, product_id), Decimal("0"))
        balance_qty = balances.get((site_id, product_id), Decimal("0"))
        if (site_id, product_id) not in targets and (ledger_qty != 0 or balance_qty != 0):
            blockers.append({
                "type": "inventory_without_open_field_source",
                "site_id": site_id,
                "product_id": product_id,
                "ledger_qty": str(ledger_qty),
                "balance_qty": str(balance_qty),
            })
        if ledger_qty != balance_qty:
            blockers.append({
                "type": "ledger_projection_mismatch", "site_id": site_id,
                "product_id": product_id, "ledger_qty": str(ledger_qty),
                "balance_qty": str(balance_qty),
            })
        rows.append({
            "site_id": site_id,
            "site": site.name,
            "product_id": product_id,
            "sku": product.sku,
            "material": product_display_name(product),
            "uom": targets.get((site_id, product_id), {}).get("uom", str(product.unit or "PCS").strip().upper()),
            "mr_issued_qty": targets.get((site_id, product_id), {}).get("issued", Decimal("0")),
            "rollout_actual_qty": targets.get((site_id, product_id), {}).get("rollout", Decimal("0")),
            "confirmed_return_qty": targets.get((site_id, product_id), {}).get("returned", Decimal("0")),
            "transferred_in_qty": targets.get((site_id, product_id), {}).get("transferred_in", Decimal("0")),
            "transferred_out_qty": targets.get((site_id, product_id), {}).get("transferred_out", Decimal("0")),
            "open_in_field_qty": target,
            "ledger_qty": ledger_qty,
            "balance_qty": balance_qty,
            "delta": target - ledger_qty,
        })

    rows.sort(key=lambda row: (row["site_id"], row["product_id"]))
    blockers = sorted(blockers, key=lambda item: json.dumps(item, sort_keys=True, default=str))
    digest_payload = {
        "program": program_key,
        "rows": [{key: (str(value) if isinstance(value, Decimal) else value) for key, value in row.items()} for row in rows],
        "blockers": blockers,
    }
    digest = hashlib.sha256(json.dumps(digest_payload, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()
    return {
        "program": program_key,
        "digest": digest,
        "items": rows,
        "blockers": blockers,
        "out_of_scope_area_names": sorted(out_of_scope_areas),
        "counts": {
            "rows": len(rows),
            "changes": sum(1 for row in rows if row["delta"] != 0),
            "positive_targets": sum(1 for row in rows if row["open_in_field_qty"] > 0),
            "negative_targets": sum(1 for row in rows if row["open_in_field_qty"] < 0),
            "zero_targets": sum(1 for row in rows if row["open_in_field_qty"] == 0),
        },
        "generated_at": datetime.now(timezone.utc).isoformat(),
    }


@app.post("/api/warehouse/site-inventory/open-field-reconciliation")
def site_inventory_open_field_reconciliation(
    data: SiteInventoryOpenFieldReconciliationRequest,
    request: Request,
    db: Session = Depends(db_session),
):
    actor = request_actor(request) if current_user(request).role.strip().lower() == "admin" else ""
    if not actor:
        raise HTTPException(status_code=403, detail="Only Admin can reconcile Site Inventory to Open in Field")
    if data.apply and not site_inventory_admin_write_enabled():
        raise HTTPException(status_code=503, detail="Site Inventory administrative writes are disabled")
    if data.apply and len(data.expected_digest) != 64:
        raise HTTPException(status_code=400, detail="A fresh preview digest is required before applying reconciliation")

    try:
        with db.begin():
            if db.get_bind().dialect.name == "postgresql":
                isolation = "SERIALIZABLE" if data.apply else "REPEATABLE READ READ ONLY"
                db.execute(text(f"SET TRANSACTION ISOLATION LEVEL {isolation}"))
            snapshot = build_open_field_site_inventory_snapshot(db, request, data.program)
            if not data.apply:
                result = {**snapshot, "mode": "preview", "applied": False}
            else:
                if snapshot["blockers"]:
                    raise HTTPException(status_code=409, detail={
                        "message": "Open in Field reconciliation has unresolved mapping or ledger blockers",
                        "blockers": snapshot["blockers"],
                    })
                if snapshot["digest"] != data.expected_digest:
                    raise HTTPException(status_code=409, detail="Source or Site Inventory state changed; run a fresh preview")
                reference = f"OPEN-FIELD-{snapshot['digest'][:16].upper()}"
                effective_date = datetime.now(timezone.utc).date().isoformat()
                note = (
                    "Controlled reconciliation to existing Open in Field formula: "
                    "issued/signed MR - accepted Rollout actual - confirmed Returns. "
                    f"Snapshot SHA-256={snapshot['digest']}"
                )
                posted = []
                for row in snapshot["items"]:
                    if row["delta"] == 0:
                        continue
                    movement = post_site_movement(
                        db,
                        program=data.program,
                        site_id=row["site_id"],
                        product_id=row["product_id"],
                        movement_type="adjustment",
                        event_type="open_field_reconciliation",
                        quantity_delta=row["delta"],
                        uom=row["uom"],
                        document_type="open_field_snapshot",
                        document_id=snapshot["digest"],
                        document_line_id=f"{row['site_id']}:{row['product_id']}",
                        reference=reference,
                        note=note,
                        created_by=actor,
                        approved_by=actor,
                        effective_date=effective_date,
                        request_token=f"open-field-recon:{snapshot['digest']}:{row['site_id']}:{row['product_id']}",
                        reconciliation_target_qty=row["open_in_field_qty"],
                    )
                    posted.append({
                        "site_id": row["site_id"], "product_id": row["product_id"],
                        "movement_id": movement.id, "delta": str(row["delta"]),
                    })

                verification = build_open_field_site_inventory_snapshot(db, request, data.program)
                if verification["blockers"] or any(row["delta"] != 0 for row in verification["items"]):
                    raise HTTPException(status_code=409, detail="Post-reconciliation ledger verification failed; transaction rolled back")
                db.add(AuditLog(
                    action="site_inventory_open_field_reconciliation_applied",
                    entity_type="site_inventory",
                    entity_id=normalize_program(data.program),
                    actor=actor,
                    details=json.dumps({
                        "snapshot_digest": snapshot["digest"],
                        "movement_count": len(posted),
                        "site_product_rows": snapshot["counts"]["rows"],
                        "negative_target_rows": snapshot["counts"]["negative_targets"],
                    }, sort_keys=True),
                ))
                result = {
                    **snapshot,
                    "mode": "applied",
                    "applied": True,
                    "movement_count": len(posted),
                    "movements": posted,
                    "verified_digest": verification["digest"],
                }
    except DBAPIError as exc:
        sqlstate = getattr(getattr(exc, "orig", None), "sqlstate", None) or getattr(getattr(exc, "orig", None), "pgcode", None)
        if sqlstate == "40001":
            raise HTTPException(status_code=409, detail="Operational activity changed during reconciliation; run a fresh preview") from exc
        raise
    response = {**result}
    response["items"] = [{
        key: str(value) if isinstance(value, Decimal) else value
        for key, value in row.items()
    } for row in result["items"]]
    return {"success": True, **response}


@app.get("/api/warehouse/rollout-material-usage")
def list_rollout_material_usage(request: Request, db: Session = Depends(db_session), force: bool = False, program: str = DEFAULT_PROGRAM):
    if is_single_ran(program):
        return {"success": True, "usage": [], "rollout_records": 0, "rollout_source": "disabled"}
    program_key = normalize_program(program)
    rollout_rows, rollout_record_count = rollout_material_usage_aggregate_rows(db)
    rollout_source = "database"
    grouped: dict[tuple[str, str], dict] = {}

    def usage_row(area: str, material_key: str, material: str = "", sku: str = "") -> dict:
        key = (area, material_key)
        if key not in grouped:
            grouped[key] = {
                "area": area,
                "material": material or material_key,
                "sku": sku,
                "mr_issued_qty": 0.0,
                "rollout_used_qty": 0.0,
                "returned_qty": 0.0,
                "transferred_in_qty": 0.0,
                "transferred_out_qty": 0.0,
                "warehouses": set(),
            }
        row = grouped[key]
        if material and not row["material"]:
            row["material"] = material
        if sku and not row["sku"]:
            row["sku"] = sku
        return row

    allowed = allowed_warehouse_ids(request, db, program_key)
    requisitions_query = (
        db.query(MaterialRequisition)
        .options(joinedload(MaterialRequisition.warehouse), selectinload(MaterialRequisition.items).joinedload(MaterialRequisitionItem.product))
        .filter(MaterialRequisition.program == program_key, MaterialRequisition.status.in_(["issued", "signed"]))
        .order_by(MaterialRequisition.id.asc())
    )
    if allowed is not None:
        requisitions_query = requisitions_query.filter(MaterialRequisition.warehouse_id.in_(allowed))
    for requisition in requisitions_query.all():
        area = canonical_rollout_usage_area(requisition.site_id or requisition.site_address)
        if not area:
            continue
        for item in requisition.items:
            qty = float(item.quantity or 0)
            material = product_display_name(item.product) if item.product else str(item.description or "")
            material_key = canonical_material_key(material or (item.product.sku if item.product else ""))
            if qty <= 0 or not material_key:
                continue
            row = usage_row(area, material_key, material, item.product.sku if item.product else item.model)
            row["mr_issued_qty"] += qty
            if requisition.warehouse and requisition.warehouse.name:
                row["warehouses"].add(requisition.warehouse.name)

    returns_query = (
        db.query(MaterialReturn)
        .options(joinedload(MaterialReturn.warehouse), selectinload(MaterialReturn.items).joinedload(MaterialReturnItem.product))
        .filter(MaterialReturn.program == program_key, MaterialReturn.status == "confirmed")
        .order_by(MaterialReturn.id.asc())
    )
    if allowed is not None:
        returns_query = returns_query.filter(MaterialReturn.warehouse_id.in_(allowed))
    for returned in returns_query.all():
        area = canonical_rollout_usage_area(returned.site_id or returned.site_address)
        if not area:
            continue
        for item in returned.items:
            qty = float(item.quantity or 0)
            material = product_display_name(item.product) if item.product else str(item.description or "")
            material_key = canonical_material_key(material or (item.product.sku if item.product else ""))
            if qty <= 0 or not material_key:
                continue
            row = usage_row(area, material_key, material, item.product.sku if item.product else "")
            row["returned_qty"] += qty
            if returned.warehouse and returned.warehouse.name:
                row["warehouses"].add(returned.warehouse.name)

    for record in rollout_rows:
        area = canonical_rollout_usage_area(str(record.get("Area") or record.get("area") or "").strip())
        material = str(record.get("material type") or record.get("item") or "").strip()
        if not area or not material:
            continue
        status = normalize_usage_key(str(record.get("status") or record.get("staus") or ""))
        if status and status not in {"done", "completed", "installed"}:
            continue
        actual = safe_float(record.get("actual"))
        material_key = canonical_material_key(material)
        if actual <= 0 or not material_key:
            continue
        usage_row(area, material_key, material)["rollout_used_qty"] += actual

    for movement in site_transfer_usage_aggregate_rows(db, program_key):
        area = canonical_rollout_usage_area(movement["site"])
        material = movement["material"] or movement["sku"]
        material_key = canonical_material_key(material)
        if not area or not material_key:
            continue
        row = usage_row(area, material_key, material, movement["sku"])
        quantity_delta = safe_float(movement["quantity_delta"])
        if movement["event_type"] in SITE_TRANSFER_OUT_EVENTS:
            row["transferred_out_qty"] += -quantity_delta
        else:
            row["transferred_in_qty"] += quantity_delta

    rows = []
    for row in grouped.values():
        issued = float(row["mr_issued_qty"] or 0)
        installed = float(row["rollout_used_qty"] or 0)
        returned = float(row["returned_qty"] or 0)
        transferred_in = float(row["transferred_in_qty"] or 0)
        transferred_out = float(row["transferred_out_qty"] or 0)
        difference = issued + transferred_in - installed - returned - transferred_out
        net_available = issued + transferred_in - returned - transferred_out
        if difference < 0:
            usage_match = "over_mr"
        elif installed or returned or transferred_in or transferred_out:
            usage_match = "area"
        else:
            usage_match = "none"
        rows.append(
            {
                "area": row["area"],
                "material": row["material"],
                "sku": row["sku"],
                "warehouse": ", ".join(sorted(row["warehouses"])),
                "mr_issued_qty": issued,
                "rollout_used_qty": installed,
                "returned_qty": returned,
                "transferred_in_qty": transferred_in,
                "transferred_out_qty": transferred_out,
                "rollout_actual_qty": installed,
                "remaining_after_rollout": difference,
                "usage_percent": (installed / net_available * 100) if net_available > 0 else 0,
                "usage_match": usage_match,
            }
        )
    rows.sort(key=lambda row: (row["area"], row["material"], row["sku"]))
    return {"success": True, "usage": rows, "rollout_records": rollout_record_count, "rollout_source": rollout_source}


@app.get("/api/warehouse/rollout-material-usage/details")
def list_rollout_material_usage_details(
    request: Request,
    area: str = "",
    material: str = "",
    db: Session = Depends(db_session),
    program: str = DEFAULT_PROGRAM,
):
    require_roles(request, "Admin", "Management", "Requester", "Approval", "Warehouse Manager")
    if is_single_ran(program):
        return {"success": True, "records": [], "total": 0, "source": "disabled"}

    area_key = canonical_rollout_usage_area(area)
    material_key = canonical_material_key(material)
    if not area_key or not material_key:
        raise HTTPException(status_code=400, detail="Area and material are required")

    records = []
    area_aliases = rollout_usage_area_aliases(area_key)
    material_aliases = {
        "subbox": {"subbox", "fat2810ss8a"},
        "endbox": {"endbox", "fat2810se8a"},
        "xbox": {"xbox", "ssc2802tx8b"},
        "hubbox": {"hubbox", "fat2811sh4b"},
        "atb": {"atb", "e00atb101"},
        "bigtail": {"bigtail", "pigtail", "l0524vdd"},
        "metalwedgeclamping": {"metalwedgeclamping", "itc3301p103"},
        "plumringhook": {"plumringhook", "itc3301p1"},
        "stypeclamp": {"stypeclamp", "itc3103a1"},
        "polemountingassembly": {"polemountingassembly", "e00dkba04"},
        "plasticcablestoringassembly": {"plasticcablestoringassembly", "itc2102p2"},
    }
    material_tokens = material_aliases.get(material_key, {material_key})
    dialect_name = db.get_bind().dialect.name
    area_expression = rollout_sql_normalized(RolloutRecord.area, dialect_name)
    material_expressions = (rollout_sql_normalized(RolloutRecord.material_type, dialect_name), rollout_sql_normalized(RolloutRecord.item, dialect_name))
    material_clauses = [expression.contains(token) for token in material_tokens for expression in material_expressions]
    status_expression = rollout_sql_normalized(RolloutRecord.status, dialect_name)
    query_rows = db.query(
        RolloutRecord.record_id,
        RolloutRecord.date,
        RolloutRecord.area,
        RolloutRecord.related_to_xbox,
        RolloutRecord.material_type,
        RolloutRecord.item,
        RolloutRecord.actual,
        RolloutRecord.notes,
    ).filter(
        area_expression.in_(area_aliases),
        or_(*material_clauses),
        status_expression.in_({"", "done", "completed", "installed"}),
        RolloutRecord.actual > 0,
    )
    user = current_user(request)
    if user.role.strip().lower() == "warehouse manager":
        scope = user.warehouse_name or user.name or user.username
        query_rows = query_rows.filter(rollout_scope_sql_clause(scope, dialect_name))
    for record_id, record_date, record_area, xbox, material_type, item, actual_value, note_value in query_rows.all():
        record_material = str(material_type or item or "").strip()
        notes = str(note_value or "").strip()
        hub_match = re.search(r"\bhub\s*:\s*([^|,;]+)", notes, re.IGNORECASE)
        records.append(
            {
                "id": str(record_id or ""),
                "date": str(record_date or ""),
                "area": str(record_area or ""),
                "xbox": str(xbox or ""),
                "hub": hub_match.group(1).strip() if hub_match else "",
                "material": record_material,
                "actual": float(actual_value or 0),
                "notes": notes,
            }
        )

    records.sort(key=lambda row: (row["date"], row["xbox"], row["hub"], row["id"]))
    return {"success": True, "source": "database", "total": sum(row["actual"] for row in records), "records": records}


@app.get("/api/warehouse/movements")
def list_stock_movements(request: Request, limit: int = 50, program: str = DEFAULT_PROGRAM, db: Session = Depends(db_session)):
    program_key = normalize_program(program)
    query = (
        db.query(StockMovement)
        .options(
            joinedload(StockMovement.warehouse),
            joinedload(StockMovement.technician),
            joinedload(StockMovement.product),
        )
        .filter(StockMovement.program == program_key)
        .order_by(StockMovement.id.desc())
    )
    allowed = allowed_warehouse_ids(request, db, program_key)
    if allowed is not None:
        query = query.filter(StockMovement.warehouse_id.in_(allowed))
    else:
        query = query.filter(or_(StockMovement.warehouse_id.is_(None), StockMovement.warehouse_id.in_(regular_warehouse_ids_query(db, program_key))))
    rows = query.limit(min(limit, 200)).all()
    return {"success": True, "movements": [movement_to_dict(r) for r in rows]}


@app.get("/api/warehouse/audit-logs")
def list_audit_logs(request: Request, limit: int = 50, program: str = DEFAULT_PROGRAM, db: Session = Depends(db_session)):
    require_roles(request, "Admin")
    program_key = normalize_program(program)
    program_token = f'"program": "{program_key}"'
    if program_key == DEFAULT_PROGRAM:
        audit_filter = or_(AuditLog.details.contains(program_token), ~AuditLog.details.contains('"program"'))
    else:
        audit_filter = AuditLog.details.contains(program_token)
    rows = (
        db.query(AuditLog)
        .filter(audit_filter)
        .order_by(AuditLog.id.desc())
        .limit(min(limit, 200))
        .all()
    )
    return {
        "success": True,
        "logs": [
            {
                "id": row.id,
                "action": row.action,
                "entity_type": row.entity_type,
                "entity_id": row.entity_id,
                "actor": row.actor,
                "details": row.details,
                "created_at": row.created_at.isoformat() if row.created_at else "",
            }
            for row in rows
        ],
    }


@app.get("/api/warehouse/material-requisitions")
def list_material_requisitions(request: Request, limit: int = 50, viewer: str = "", role: str = "", program: str = DEFAULT_PROGRAM, db: Session = Depends(db_session)):
    program_key = normalize_program(program)
    viewer, role, requester_identity, manager_can_request = requisition_view_context(request, program_key)
    row_limit = max(0, min(limit, 200))
    query = (
        db.query(MaterialRequisition)
        .options(joinedload(MaterialRequisition.warehouse), selectinload(MaterialRequisition.items))
        .filter(MaterialRequisition.program == program_key)
        .order_by(MaterialRequisition.id.desc())
    )
    if normalize_usage_key(role) in {"admin", "management"}:
        visible_rows = query.limit(row_limit).all()
    else:
        rows = query.all()
        visible_rows = [r for r in rows if user_can_view_requisition(r, viewer, role, requester_identity, manager_can_request)]
    return {"success": True, "requisitions": [requisition_to_dict(r) for r in visible_rows[:row_limit]]}


def list_material_requisition_headers(limit: int = 50, db: Session = Depends(db_session), viewer: str = "", role: str = "", requester_identity: str = "", manager_can_request: bool = False, program: str = DEFAULT_PROGRAM, diagnostics: dict | None = None):
    program_key = normalize_program(program)
    row_limit = max(0, min(limit, 200))
    query = (
        db.query(MaterialRequisition)
        .options(joinedload(MaterialRequisition.warehouse))
        .filter(MaterialRequisition.program == program_key)
        .order_by(MaterialRequisition.id.desc())
    )
    query_started_at = time.perf_counter()
    filter_started_at = query_started_at
    rows_loaded = 0
    if normalize_usage_key(role) in {"admin", "management"}:
        visible_rows = query.limit(row_limit).all()
        query_ms = round((time.perf_counter() - query_started_at) * 1000, 1)
        filter_ms = 0.0
    else:
        rows = query.all()
        query_ms = round((time.perf_counter() - query_started_at) * 1000, 1)
        filter_started_at = time.perf_counter()
        visible_rows = [r for r in rows if user_can_view_requisition(r, viewer, role, requester_identity, manager_can_request)]
        filter_ms = round((time.perf_counter() - filter_started_at) * 1000, 1)
        rows_loaded = len(rows)
    visible_rows = visible_rows[:row_limit]
    serialization_started_at = time.perf_counter()
    requisitions = [requisition_header_to_dict(r) for r in visible_rows]
    if diagnostics is not None:
        diagnostics["mr_query_ms"] = query_ms
        diagnostics["mr_visibility_filter_ms"] = filter_ms
        diagnostics["mr_serialization_ms"] = round((time.perf_counter() - serialization_started_at) * 1000, 1)
        diagnostics["mr_rows_loaded"] = rows_loaded if rows_loaded else len(visible_rows)
        diagnostics["mr_rows_returned"] = len(visible_rows)
    return {"success": True, "requisitions": requisitions}


@app.get("/api/warehouse/material-requisitions/{requisition_id}")
def get_material_requisition(requisition_id: int, request: Request, viewer: str = "", role: str = "", program: str = DEFAULT_PROGRAM, db: Session = Depends(db_session)):
    program_key = normalize_program(program)
    viewer, role, requester_identity, manager_can_request = requisition_view_context(request, program_key)
    row = (
        db.query(MaterialRequisition)
        .options(
            joinedload(MaterialRequisition.warehouse),
            selectinload(MaterialRequisition.items).joinedload(MaterialRequisitionItem.product),
        )
        .filter(MaterialRequisition.id == requisition_id, MaterialRequisition.program == program_key)
        .first()
    )
    if row is None:
        raise HTTPException(status_code=404, detail="Material requisition not found")
    if not user_can_view_requisition(row, viewer, role, requester_identity, manager_can_request):
        raise HTTPException(status_code=403, detail="Not allowed to view this material requisition")
    result = requisition_to_dict(row)
    if program_key != SINGLE_RAN_PROGRAM and normalize_usage_key(role) in {"admin", "approval", "approver"}:
        try:
            result["map_allowance"] = mr_map_allowance_summary(db, row, program_key)
        except Exception:
            db.rollback()
            logger.exception("Could not build map allowance summary for MR %s", requisition_id)
            result["map_allowance"] = {
                "available": False,
                "area": result.get("site_id") or result.get("site_address") or "",
                "items": [],
                "reason": "Map comparison is temporarily unavailable.",
            }
    if program_key == SINGLE_RAN_PROGRAM:
        signed_copy = db.query(SrMaterialRequisitionSignedCopy).filter(
            SrMaterialRequisitionSignedCopy.requisition_id == row.id
        ).first()
        result["signed_copy"] = {
            "file_name": signed_copy.file_name,
            "uploaded_by": signed_copy.uploaded_by,
            "uploaded_at": signed_copy.uploaded_at.isoformat() if signed_copy.uploaded_at else "",
        } if signed_copy else None
    return {"success": True, "requisition": result}


@app.post("/api/warehouse/material-requisitions/{requisition_id}/signed-copy")
async def upload_sr_signed_mr_copy(requisition_id: int, request: Request, file: UploadFile = File(...), db: Session = Depends(db_session)):
    if normalize_program(getattr(request.state, "program", "")) != SINGLE_RAN_PROGRAM:
        raise HTTPException(status_code=404, detail="Not found")
    row = db.query(MaterialRequisition).filter(
        MaterialRequisition.id == requisition_id,
        MaterialRequisition.program == SINGLE_RAN_PROGRAM,
    ).first()
    if row is None:
        raise HTTPException(status_code=404, detail="Material requisition not found")
    viewer, role, requester_identity, manager_can_request = requisition_view_context(request, SINGLE_RAN_PROGRAM)
    if not user_can_view_requisition(row, viewer, role, requester_identity, manager_can_request):
        raise HTTPException(status_code=403, detail="Not allowed to upload a copy for this material requisition")
    if row.status != "issued":
        raise HTTPException(status_code=409, detail="Upload is available after the MR is issued")

    filename = os.path.basename(str(file.filename or "").replace("\\", "/")).strip()
    extension = os.path.splitext(filename)[1].lower()
    content = await file.read(10 * 1024 * 1024 + 1)
    if len(content) > 10 * 1024 * 1024:
        raise HTTPException(status_code=413, detail="File size must be 10 MB or less")
    signatures = {
        ".pdf": ("application/pdf", content.startswith(b"%PDF-")),
        ".jpg": ("image/jpeg", content.startswith(b"\xff\xd8\xff")),
        ".jpeg": ("image/jpeg", content.startswith(b"\xff\xd8\xff")),
        ".png": ("image/png", content.startswith(b"\x89PNG\r\n\x1a\n")),
    }
    detected = signatures.get(extension)
    if not filename or detected is None or not detected[1]:
        raise HTTPException(status_code=415, detail="Upload a valid PDF, JPG, or PNG file")

    signed_copy = db.query(SrMaterialRequisitionSignedCopy).filter(
        SrMaterialRequisitionSignedCopy.requisition_id == row.id
    ).first()
    if signed_copy is None:
        signed_copy = SrMaterialRequisitionSignedCopy(requisition_id=row.id)
        db.add(signed_copy)
    signed_copy.file_name = filename[:255]
    signed_copy.content_type = detected[0]
    signed_copy.file_data = content
    signed_copy.uploaded_by = request_actor(request)
    log_audit(db, "upload_signed_mr_copy", "material_requisition", row.order_number, request_actor(request), {"file_name": filename, "size": len(content)})
    db.commit()
    db.refresh(signed_copy)
    return {"success": True, "signed_copy": {"file_name": signed_copy.file_name, "uploaded_by": signed_copy.uploaded_by, "uploaded_at": signed_copy.uploaded_at.isoformat() if signed_copy.uploaded_at else ""}}


@app.get("/api/warehouse/material-requisitions/{requisition_id}/signed-copy")
def get_sr_signed_mr_copy(requisition_id: int, request: Request, db: Session = Depends(db_session)):
    if normalize_program(getattr(request.state, "program", "")) != SINGLE_RAN_PROGRAM:
        raise HTTPException(status_code=404, detail="Not found")
    row = db.query(MaterialRequisition).filter(
        MaterialRequisition.id == requisition_id,
        MaterialRequisition.program == SINGLE_RAN_PROGRAM,
    ).first()
    if row is None:
        raise HTTPException(status_code=404, detail="Material requisition not found")
    viewer, role, requester_identity, manager_can_request = requisition_view_context(request, SINGLE_RAN_PROGRAM)
    if not user_can_view_requisition(row, viewer, role, requester_identity, manager_can_request):
        raise HTTPException(status_code=403, detail="Not allowed to view this material requisition")
    signed_copy = db.query(SrMaterialRequisitionSignedCopy).filter(
        SrMaterialRequisitionSignedCopy.requisition_id == row.id
    ).first()
    if signed_copy is None:
        raise HTTPException(status_code=404, detail="No signed copy uploaded")
    filename = urllib.parse.quote(signed_copy.file_name, safe="")
    return Response(
        content=signed_copy.file_data,
        media_type=signed_copy.content_type,
        headers={"Content-Disposition": f"inline; filename*=UTF-8''{filename}", "X-Content-Type-Options": "nosniff", "Cache-Control": "private, no-store"},
    )


@app.get("/api/warehouse/material-requisition-history")
def list_material_requisition_history(
    request: Request,
    warehouse: str = "",
    area: str = "",
    technician: str = "",
    requester: str = "",
    status: str = "",
    date_from: str = "",
    date_to: str = "",
    viewer: str = "",
    role: str = "",
    program: str = DEFAULT_PROGRAM,
    db: Session = Depends(db_session),
):
    viewer, role, requester_identity, manager_can_request = requisition_view_context(request, program)
    payload = requisition_history_payload(
        db,
        warehouse=warehouse,
        area=area,
        technician=technician,
        requester=requester,
        status=status,
        date_from=date_from,
        date_to=date_to,
        viewer=viewer,
        role=role,
        requester_identity=requester_identity,
        manager_can_request=manager_can_request,
        program=program,
    )
    return {"success": True, **payload}


@app.get("/api/warehouse/material-requisition-history/export")
def export_material_requisition_history(
    request: Request,
    warehouse: str = "",
    area: str = "",
    technician: str = "",
    requester: str = "",
    status: str = "",
    date_from: str = "",
    date_to: str = "",
    viewer: str = "",
    role: str = "",
    program: str = DEFAULT_PROGRAM,
    db: Session = Depends(db_session),
):
    viewer, role, requester_identity, manager_can_request = requisition_view_context(request, program)
    payload = requisition_history_payload(
        db,
        warehouse=warehouse,
        area=area,
        technician=technician,
        requester=requester,
        status=status,
        date_from=date_from,
        date_to=date_to,
        viewer=viewer,
        role=role,
        requester_identity=requester_identity,
        manager_can_request=manager_can_request,
        program=program,
    )
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "MR History"
    sheet.append(["Order", "Date", "Warehouse", "Area", "Site Address", "Requester", "Technician", "Approver", "Status", "Items", "Total Qty", "Materials"])
    for row in payload["rows"]:
        sheet.append(
            [
                row["order_number"],
                row["creation_date"],
                row["warehouse"],
                row["site_id"],
                row["site_address"],
                row["requester_name"],
                row["team_leader"],
                row["receiver_name"],
                row["status"],
                row["item_count"],
                row["total_quantity"],
                row["materials_text"],
            ]
        )
    for col in ("A", "B", "C", "D", "E", "F", "G", "H", "I", "J", "K", "L"):
        sheet.column_dimensions[col].width = 18 if col != "L" else 56
    stream = io.BytesIO()
    workbook.save(stream)
    stream.seek(0)
    filename = f"mr-history-{datetime.now(TRIPOLI_TZ).strftime('%Y%m%d-%H%M%S')}.xlsx"
    headers = {"Content-Disposition": f'attachment; filename="{filename}"'}
    return StreamingResponse(
        stream,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers=headers,
    )


def excel_text(value) -> str:
    if value is None:
        return ""
    if isinstance(value, datetime):
        return value.strftime("%Y-%m-%d")
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return str(int(value)) if float(value).is_integer() else str(value)
    return str(value).strip()


def excel_key(value) -> str:
    return re.sub(r"[^a-z0-9]+", "", excel_text(value).lower())


def excel_qty(value) -> float:
    text = excel_text(value).replace(",", "")
    if not text:
        return 0
    try:
        return float(text)
    except ValueError:
        return 0


def sheet_grid(sheet) -> list[list[str]]:
    return [[excel_text(cell.value) for cell in row] for row in sheet.iter_rows()]


def nearby_sheet_value(grid: list[list[str]], row: int, col: int) -> str:
    label = excel_key(grid[row][col])
    offsets = [1, -1, 2, -2, 3, -3, 4, -4, 0]
    for offset in offsets:
        r = row + (1 if offset == 0 else 0)
        c = col if offset == 0 else col + offset
        if 0 <= r < len(grid) and 0 <= c < len(grid[r]):
            value = grid[r][c].strip()
            key = excel_key(value)
            if value and key != label and not key.endswith("name") and key not in {"date", "siteid", "warehouse", "warehousename"}:
                return value
    return ""


def find_sheet_value(grid: list[list[str]], *labels: str) -> str:
    wanted = {excel_key(label) for label in labels}
    for r, row in enumerate(grid):
        for c, value in enumerate(row):
            key = excel_key(value)
            if key in wanted:
                return nearby_sheet_value(grid, r, c)
    return ""


def product_lookup_maps(db: Session, program: str = DEFAULT_PROGRAM) -> tuple[dict[str, Product], dict[str, Product]]:
    program_key = normalize_program(program)
    exact: dict[str, Product] = {}
    material_keys: dict[str, Product] = {}
    for product in db.query(Product).filter(Product.program == program_key, Product.status == "active").all():
        for value in (product.sku, product.part_number, product_display_name(product), product.name):
            key = excel_key(value)
            if key:
                exact[key] = product
        material_key = canonical_material_key(product_display_name(product))
        if material_key:
            material_keys[material_key] = product
    return exact, material_keys


def find_product_for_import(exact: dict[str, Product], material_keys: dict[str, Product], *values: str) -> Product | None:
    for value in values:
        key = excel_key(value)
        if key in exact:
            return exact[key]
    for value in values:
        key = canonical_material_key(value)
        if key in material_keys:
            return material_keys[key]
    return None


def find_import_header(row: list[str]) -> dict[str, int]:
    mapping: dict[str, int] = {}
    for index, value in enumerate(row):
        key = excel_key(value)
        if key in {"partnbr", "partnumber", "partno", "part"}:
            mapping["part"] = index
        elif key in {"model", "sku", "itemname"}:
            mapping["model"] = index
        elif key in {"description", "descrition", "itemdescription", "itemdescrition", "itemdetail", "material", "materials"}:
            mapping["description"] = index
        elif key in {"uom", "unit"}:
            mapping["uom"] = index
        elif key in {"qty", "quantity"}:
            mapping["quantity"] = index
        elif key in {"remark", "remarks", "comment", "comments"}:
            mapping["remark"] = index
    return mapping


def parse_import_items(db: Session, grid: list[list[str]], program: str = DEFAULT_PROGRAM) -> list[MaterialRequisitionItemIn]:
    header_row = -1
    header: dict[str, int] = {}
    for index, row in enumerate(grid):
        candidate = find_import_header(row)
        if "description" in candidate and "quantity" in candidate and ("part" in candidate or "model" in candidate):
            header_row = index
            header = candidate
            break
    if header_row < 0:
        raise ValueError("Items table was not found")

    exact, material_keys = product_lookup_maps(db, program)
    items: list[MaterialRequisitionItemIn] = []
    empty_count = 0
    for row in grid[header_row + 1 :]:
        part = row[header["part"]].strip() if "part" in header and header["part"] < len(row) else ""
        model = row[header["model"]].strip() if "model" in header and header["model"] < len(row) else ""
        description = row[header["description"]].strip() if header["description"] < len(row) else ""
        qty = excel_qty(row[header["quantity"]] if header["quantity"] < len(row) else "")
        uom = row[header["uom"]].strip() if "uom" in header and header["uom"] < len(row) else "PCS"
        remark = row[header["remark"]].strip() if "remark" in header and header["remark"] < len(row) else ""
        if not part and not model and not description and qty <= 0:
            empty_count += 1
            if empty_count >= 5:
                break
            continue
        empty_count = 0
        if qty <= 0:
            continue
        product = find_product_for_import(exact, material_keys, model, part, description)
        if product is None:
            raise ValueError(f"Material not found: {model or part or description}")
        items.append(
            MaterialRequisitionItemIn(
                product_id=product.id,
                part_nbr=product_part_number(product.sku, product.part_number),
                model=product.sku,
                description=product_display_name(product),
                uom=uom or product.unit or "PCS",
                quantity=qty,
                remark=remark,
            )
        )
    if not items:
        raise ValueError("No valid item rows found")
    return items


SR_REQUEST_UPLOAD_MAX_BYTES = 5 * 1024 * 1024
SR_REQUEST_UPLOAD_MAX_ROWS = 500


def find_sr_request_upload_header(row: list[str]) -> dict[str, int]:
    mapping: dict[str, int] = {}
    for index, value in enumerate(row):
        key = excel_key(value)
        if key in {"part", "partno", "partnumber", "partnbr"}:
            mapping["part"] = index
        elif key in {"vendor", "supplier"}:
            mapping["vendor"] = index
        elif key in {"qty", "quantity", "requestedqty", "requestedquantity"}:
            mapping["quantity"] = index
        elif key in {"remark", "remarks", "comment", "comments", "note", "notes"}:
            mapping["remark"] = index
        elif key in {"description", "itemdescription", "materialdescription"}:
            mapping["description"] = index
    return mapping


def sr_request_upload_quantity(value, row_number: int) -> float:
    raw = excel_text(value).replace(",", "")
    try:
        quantity = float(raw)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"Row {row_number}: Quantity must be a number") from exc
    if not math.isfinite(quantity) or quantity <= 0:
        raise ValueError(f"Row {row_number}: Quantity must be greater than zero")
    return quantity


def sr_request_upload_error_summary(errors: list[str]) -> str:
    lines = [f"{index}. {error}" for index, error in enumerate(errors, start=1)]
    return f"Excel validation found {len(errors)} issue(s):\n" + "\n".join(lines)


def parse_sr_request_upload(
    db: Session,
    contents: bytes,
    warehouse_id: int,
    filename: str = "materials.xlsx",
    request_kind: str = "mr",
) -> dict:
    if not contents:
        raise ValueError("Choose an Excel file first")
    if len(contents) > SR_REQUEST_UPLOAD_MAX_BYTES:
        raise ValueError("Excel file must be 5 MB or smaller")
    if not str(filename or "").lower().endswith(".xlsx"):
        raise ValueError("Only .xlsx files are supported")
    try:
        workbook = load_workbook(io.BytesIO(contents), data_only=True, read_only=True)
    except Exception as exc:
        raise ValueError("Could not read the Excel file") from exc

    sheet = next((candidate for candidate in workbook.worksheets if candidate.sheet_state == "visible"), None)
    if sheet is None:
        raise ValueError("The Excel file does not contain a visible sheet")

    header_row = 0
    header: dict[str, int] = {}
    for row_number, values in enumerate(sheet.iter_rows(values_only=True), start=1):
        candidate = find_sr_request_upload_header([excel_text(value) for value in values])
        if {"part", "vendor", "quantity"}.issubset(candidate):
            header_row = row_number
            header = candidate
            break
        if row_number >= 20:
            break
    if not header_row:
        raise ValueError("Required columns were not found: Part #, Vendor, Quantity")

    products = (
        db.query(Product)
        .filter(Product.program == SINGLE_RAN_PROGRAM, Product.status == "active")
        .order_by(Product.id)
        .all()
    )
    product_lookup: dict[str, Product | None] = {}
    for product in products:
        for value in (product.part_number, product.sku):
            key = str(value or "").strip().casefold()
            if not key:
                continue
            if key not in product_lookup:
                product_lookup[key] = product
            elif product_lookup[key] is not None and product_lookup[key].id != product.id:
                product_lookup[key] = None

    aggregated: dict[int, dict] = {}
    source_rows: dict[int, list[int]] = {}
    errors: list[str] = []
    request_kind = str(request_kind or "mr").strip().lower()
    populated_rows = 0
    blank_rows = 0
    for row_number, values in enumerate(sheet.iter_rows(min_row=header_row + 1, values_only=True), start=header_row + 1):
        def cell(name: str) -> str:
            column = header.get(name, -1)
            return excel_text(values[column]) if 0 <= column < len(values) else ""

        part_number = cell("part").strip()
        vendor = cell("vendor").strip()
        description = cell("description").strip()
        quantity_text = cell("quantity").strip()
        remark = cell("remark").strip()
        if not part_number and not vendor and not description and not quantity_text and not remark:
            blank_rows += 1
            if blank_rows >= 10:
                break
            continue
        blank_rows = 0
        populated_rows += 1
        if populated_rows > SR_REQUEST_UPLOAD_MAX_ROWS:
            errors.append(f"The file exceeds the {SR_REQUEST_UPLOAD_MAX_ROWS}-row limit")
            break
        if not part_number:
            errors.append(f"Row {row_number}: Part # is required")
            continue
        if not vendor:
            errors.append(f"Row {row_number}: Vendor is required")
            continue
        try:
            quantity = sr_request_upload_quantity(quantity_text, row_number)
        except ValueError as exc:
            errors.append(str(exc))
            continue
        product = product_lookup.get(part_number.casefold())
        if product is None:
            errors.append(f"Row {row_number}: Part # not found or ambiguous: {part_number}")
            continue
        product_vendor = str(product.vendor or "").strip()
        if vendor.casefold() != product_vendor.casefold():
            errors.append(
                f"Row {row_number}: Vendor for {part_number} must be {product_vendor or 'defined in Setup'}"
            )
            continue
        current = aggregated.get(product.id)
        if current is None:
            current = {
                "product_id": product.id,
                "part_nbr": product_part_number(product.sku, product.part_number),
                "model": product.sku,
                "description": product_display_name(product),
                "vendor": product_vendor,
                "uom": product.unit or "PCS",
                "quantity": 0.0,
                "remark": "",
            }
            aggregated[product.id] = current
        current["quantity"] += quantity
        source_rows.setdefault(product.id, []).append(row_number)
        if remark and remark not in current["remark"].split("; "):
            current["remark"] = "; ".join(filter(None, [current["remark"], remark]))

    if errors and request_kind != "mr":
        summary = "; ".join(errors[:8])
        if len(errors) > 8:
            summary += f"; and {len(errors) - 8} more error(s)"
        raise ValueError(summary)
    if not aggregated:
        if errors and request_kind == "mr":
            raise ValueError(sr_request_upload_error_summary(errors))
        raise ValueError("No valid material rows were found")

    require_warehouse(db, warehouse_id, SINGLE_RAN_PROGRAM)
    items = list(aggregated.values())
    if request_kind != "mr":
        validate_reservable_stock(db, warehouse_id, [MaterialRequisitionItemIn(**item) for item in items], SINGLE_RAN_PROGRAM)
    reserved = reserved_stock_quantities(db, SINGLE_RAN_PROGRAM)
    balances = {
        row.product_id: float(row.quantity or 0)
        for row in db.query(StockBalance).filter(
            StockBalance.program == SINGLE_RAN_PROGRAM,
            StockBalance.warehouse_id == warehouse_id,
            StockBalance.product_id.in_(list(aggregated)),
        )
    }
    for item in items:
        held = float(reserved.get((warehouse_id, item["product_id"]), 0) or 0)
        stock = balances.get(item["product_id"], 0)
        available = max(stock - held, 0)
        item["available_quantity"] = available
        if request_kind == "mr" and item["quantity"] > available + 1e-9:
            rows = source_rows.get(item["product_id"], [])
            row_label = "Row" if len(rows) == 1 else "Rows"
            row_numbers = ", ".join(str(row) for row in rows)
            errors.append(
                f"{row_label} {row_numbers}: Insufficient available stock for Part # {item['part_nbr']} "
                f"({item['description']}). Requested {item['quantity']:g}, stock {stock:g}, "
                f"reserved {held:g}, available {available:g}."
            )
    if errors and request_kind == "mr":
        raise ValueError(sr_request_upload_error_summary(errors))
    return {
        "sheet": sheet.title,
        "items": items,
        "row_count": len(items),
        "total_quantity": sum(float(item["quantity"]) for item in items),
    }


def find_warehouse_for_import(db: Session, grid: list[list[str]], default_warehouse_id: int = 0, program: str = DEFAULT_PROGRAM) -> Warehouse:
    program_key = normalize_program(program)
    name = find_sheet_value(grid, "Warehouse name", "Warehouse")
    row = None
    if name:
        row = db.query(Warehouse).filter(
            Warehouse.program == program_key,
            or_(Warehouse.status.is_(None), Warehouse.status != VIRTUAL_DAMAGE_WAREHOUSE_STATUS),
            func.lower(Warehouse.name) == name.lower(),
        ).first()
        if row is None:
            key = normalize_usage_key(name)
            row = next((w for w in db.query(Warehouse).filter(
                Warehouse.program == program_key,
                or_(Warehouse.status.is_(None), Warehouse.status != VIRTUAL_DAMAGE_WAREHOUSE_STATUS),
            ).all() if normalize_usage_key(w.name) == key), None)
    if row is None and default_warehouse_id:
        row = db.query(Warehouse).filter(
            Warehouse.id == default_warehouse_id,
            Warehouse.program == program_key,
            or_(Warehouse.status.is_(None), Warehouse.status != VIRTUAL_DAMAGE_WAREHOUSE_STATUS),
        ).first()
    if row is None:
        raise ValueError("Warehouse was not found in the sheet")
    return row


def material_requisition_import_program(request: Request, submitted_program: str = "") -> str:
    session_program = normalize_program(
        getattr(request.state, "session_program", getattr(request.state, "program", DEFAULT_PROGRAM))
    )
    submitted_program = str(submitted_program or "").strip()
    if submitted_program and not is_valid_program_value(submitted_program):
        raise HTTPException(status_code=400, detail="Invalid program scope")
    if submitted_program and normalize_program(submitted_program) != session_program:
        raise HTTPException(status_code=403, detail="Program scope does not match this session")
    return session_program


MR_ORDER_PATTERN = re.compile(r"^MR-([A-Z0-9]+)-(\d+)$")


def material_requisition_warehouse_code(warehouse: Warehouse) -> str:
    """Return the stable short code used in MR numbers for a warehouse."""
    key = normalize_usage_key(warehouse.name or "")
    if "freezone" in key:
        return "FZ"
    if "tripoli" in key:
        return "TRI"
    if any(token in key for token in ("misurata", "misrata", "misrat")):
        return "MIS"

    words = re.findall(r"[A-Za-z0-9]+", warehouse.name or "")
    initials = "".join(word[0] for word in words).upper()
    return initials[:4] or f"WH{warehouse.id}"


def is_material_requisition_number_for_warehouse(order_number: str, warehouse: Warehouse) -> bool:
    match = MR_ORDER_PATTERN.fullmatch(str(order_number or "").strip().upper())
    return bool(match and match.group(1) == material_requisition_warehouse_code(warehouse))


def next_material_requisition_number(db: Session, warehouse: Warehouse, program: str = DEFAULT_PROGRAM) -> str:
    """Return the next MR number within the selected warehouse's own sequence."""
    program_key = normalize_program(program)
    warehouse_code = material_requisition_warehouse_code(warehouse)
    highest = 0
    values = (
        db.query(MaterialRequisition.order_number)
        .filter(
            MaterialRequisition.program == program_key,
            MaterialRequisition.warehouse_id == warehouse.id,
        )
        .all()
    )
    for (value,) in values:
        match = MR_ORDER_PATTERN.fullmatch(str(value or "").strip().upper())
        if match and match.group(1) == warehouse_code:
            highest = max(highest, int(match.group(2)))

    candidate = highest + 1
    while (
        db.query(MaterialRequisition.id)
        .filter(
            MaterialRequisition.program == program_key,
            MaterialRequisition.order_number == f"MR-{warehouse_code}-{candidate:04d}",
        )
        .first()
    ):
        candidate += 1
    return f"MR-{warehouse_code}-{candidate:04d}"


def migrate_legacy_material_requisition_numbers() -> None:
    """Give old numeric MRs a warehouse-specific number without changing their data."""
    for program_key, session_factory in all_sessionmakers():
        try:
            with session_factory() as db:
                rows = (
                    db.query(MaterialRequisition)
                    .options(joinedload(MaterialRequisition.warehouse))
                    .filter(MaterialRequisition.program == normalize_program(program_key))
                    .all()
                )
                legacy_rows = [row for row in rows if not is_material_requisition_number_for_warehouse(row.order_number, row.warehouse)]
                if not legacy_rows:
                    continue

                next_sequence: dict[int, int] = {}
                for row in rows:
                    if not is_material_requisition_number_for_warehouse(row.order_number, row.warehouse):
                        continue
                    match = MR_ORDER_PATTERN.fullmatch(row.order_number.strip().upper())
                    next_sequence[row.warehouse_id] = max(next_sequence.get(row.warehouse_id, 0), int(match.group(2)))

                legacy_rows.sort(key=lambda row: (str(row.creation_date or ""), str(row.created_at or ""), row.id))
                changes: list[tuple[MaterialRequisition, str, str]] = []
                for row in legacy_rows:
                    next_sequence[row.warehouse_id] = next_sequence.get(row.warehouse_id, 0) + 1
                    new_order_number = f"MR-{material_requisition_warehouse_code(row.warehouse)}-{next_sequence[row.warehouse_id]:04d}"
                    changes.append((row, str(row.order_number or ""), new_order_number))

                # Temporary values avoid unique-index conflicts if a legacy value
                # happens to look like a new MR number in another warehouse.
                for row, _old_order_number, _new_order_number in changes:
                    row.order_number = f"__mr_renumber_{row.id}__"
                db.flush()

                for row, old_order_number, new_order_number in changes:
                    row.order_number = new_order_number
                    db.query(StockMovement).filter(
                        StockMovement.program == normalize_program(program_key),
                        StockMovement.reference == old_order_number,
                    ).update({StockMovement.reference: new_order_number}, synchronize_session=False)
                    db.query(MaterialScanLog).filter(
                        MaterialScanLog.material_requisition_id == row.id,
                        MaterialScanLog.note == f"MR {old_order_number}",
                    ).update({MaterialScanLog.note: f"MR {new_order_number}"}, synchronize_session=False)
                    db.query(AuditLog).filter(
                        AuditLog.entity_type == "material_requisition",
                        AuditLog.entity_id == old_order_number,
                    ).update({AuditLog.entity_id: new_order_number}, synchronize_session=False)
                    db.add(
                        AuditLog(
                            action="renumber_material_requisition",
                            entity_type="material_requisition",
                            entity_id=new_order_number,
                            actor="system",
                            details=json.dumps(
                                {
                                    "program": normalize_program(program_key),
                                    "warehouse": row.warehouse.name if row.warehouse else "",
                                    "previous_order_number": old_order_number,
                                }
                            ),
                        )
                    )
                db.commit()
                logger.info("%s MR number migration completed for %s records", program_key, len(changes))
        except Exception:
            logger.exception("%s MR number migration failed", program_key)


migrate_legacy_material_requisition_numbers()


def add_previous_mr_numbers_to_notes() -> None:
    """Show the legacy MR number in the request note after a renumbering."""
    for program_key, session_factory in all_sessionmakers():
        try:
            with session_factory() as db:
                audit_rows = (
                    db.query(AuditLog)
                    .filter(
                        AuditLog.action == "renumber_material_requisition",
                        AuditLog.entity_type == "material_requisition",
                    )
                    .all()
                )
                changed = 0
                for audit in audit_rows:
                    try:
                        details = json.loads(audit.details or "{}")
                    except (TypeError, ValueError):
                        continue
                    previous_number = str(details.get("previous_order_number") or "").strip()
                    if not previous_number:
                        continue
                    row = (
                        db.query(MaterialRequisition)
                        .filter(
                            MaterialRequisition.program == normalize_program(program_key),
                            MaterialRequisition.order_number == audit.entity_id,
                        )
                        .first()
                    )
                    if row is None:
                        continue
                    note = f"Previous MR No: {previous_number}"
                    current_comment = (row.requester_comment or "").strip()
                    if note.lower() in current_comment.lower():
                        continue
                    row.requester_comment = f"{current_comment}\n{note}".strip()
                    changed += 1
                if changed:
                    db.commit()
                    logger.info("%s added previous MR numbers to %s request notes", program_key, changed)
        except Exception:
            logger.exception("%s previous MR note migration failed", program_key)


add_previous_mr_numbers_to_notes()


@app.get("/api/warehouse/sr-request-items/template")
def download_sr_request_items_template(request: Request, program: str = DEFAULT_PROGRAM):
    if normalize_program(program) != SINGLE_RAN_PROGRAM:
        raise HTTPException(status_code=404, detail="Excel request upload is available for Single RAN only")
    require_roles(request, "Admin", "Management", "Requester", "Warehouse Manager")
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "Materials"
    sheet.append(["Part #", "Vendor", "Description", "Quantity", "Remark"])
    sheet.freeze_panes = "A2"
    sheet.auto_filter.ref = "A1:E1"
    sheet.column_dimensions["A"].width = 24
    sheet.column_dimensions["B"].width = 18
    sheet.column_dimensions["C"].width = 56
    sheet.column_dimensions["D"].width = 14
    sheet.column_dimensions["E"].width = 42
    instructions = workbook.create_sheet("Instructions")
    instructions.append(["Column", "Requirement"])
    instructions.append(["Part #", "Required. Must exactly match an active Single RAN material."])
    instructions.append(["Vendor", "Required. Must match the material vendor in Setup."])
    instructions.append(["Description", "Optional. The system uses the official description saved in Single RAN."])
    instructions.append(["Quantity", "Required. Enter a number greater than zero."])
    instructions.append(["Remark", "Optional."])
    instructions.column_dimensions["A"].width = 18
    instructions.column_dimensions["B"].width = 70
    output = io.BytesIO()
    workbook.save(output)
    output.seek(0)
    return StreamingResponse(
        output,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": 'attachment; filename="Single-RAN-MR-TR-Items-Template.xlsx"'},
    )


@app.post("/api/warehouse/sr-request-items/preview-excel")
async def preview_sr_request_items_excel(
    request: Request,
    workbook: UploadFile = File(...),
    request_kind: str = Form("mr"),
    warehouse_id: int = Form(...),
    program: str = Form(DEFAULT_PROGRAM),
    db: Session = Depends(db_session),
):
    if normalize_program(program) != SINGLE_RAN_PROGRAM:
        raise HTTPException(status_code=404, detail="Excel request upload is available for Single RAN only")
    kind = str(request_kind or "").strip().lower()
    if kind == "mr":
        require_material_request_access(request, program)
    elif kind == "transfer":
        require_roles(request, "Admin", "Management", "Requester", "Warehouse Manager")
    else:
        raise HTTPException(status_code=400, detail="Request type must be MR or Transfer")
    contents = await workbook.read(SR_REQUEST_UPLOAD_MAX_BYTES + 1)
    try:
        result = parse_sr_request_upload(
            db,
            contents,
            warehouse_id,
            workbook.filename or "materials.xlsx",
            request_kind=kind,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"success": True, **result}


def import_mr_sheet(
    db: Session,
    sheet,
    filename: str,
    default_warehouse_id: int,
    actor: str,
    request: Request,
    program: str = DEFAULT_PROGRAM,
) -> MaterialRequisition:
    program_key = normalize_program(program)
    grid = sheet_grid(sheet)
    warehouse = find_warehouse_for_import(db, grid, default_warehouse_id, program_key)
    require_warehouse_access(request, db, warehouse.id, program_key)
    items = parse_import_items(db, grid, program_key)
    today = local_today()
    order_number = next_material_requisition_number(db, warehouse, program_key)
    row = MaterialRequisition(
        program=program_key,
        order_number=order_number,
        creation_date=find_sheet_value(grid, "Creation Date", "Date") or today,
        warehouse_id=warehouse.id,
        entity=find_sheet_value(grid, "Entity") or "Rollout",
        project_name=find_sheet_value(grid, "Project Name") or PROGRAM_LABELS[program_key],
        site_id=find_sheet_value(grid, "Site ID", "Area Name") or sheet.title,
        site_address=find_sheet_value(grid, "Site Address", "Site Adress") or "",
        wo_no=find_sheet_value(grid, "WO No") or "",
        product_domain=find_sheet_value(grid, "Product Domain") or "Passive",
        team_leader=find_sheet_value(grid, "Team Leader", "Receiver/TEL") or "",
        receiver_tel=find_sheet_value(grid, "Receiver/TEL") or "",
        request_shipment_time=find_sheet_value(grid, "Request Shipment Time") or today,
        request_arrived_site_time=find_sheet_value(grid, "Request arrived site time") or today,
        requester_name=find_sheet_value(grid, "Requester Name", "Requester") or actor or "Import",
        requester_title=find_sheet_value(grid, "Requester Title") or "Requester",
        requester_date=today,
        requester_comment=f"Imported from {filename} / {sheet.title}",
        receiver_name=find_sheet_value(grid, "Approver Name", "Receiver Name", "Receiver") or "Imported Approval",
        receiver_title=find_sheet_value(grid, "Approver Title", "Receiver Title") or "Approval",
        receiver_date=today,
        status="approved",
        created_by=actor or "Import",
    )
    db.add(row)
    db.flush()
    for index, item in enumerate(items, start=1):
        product = db.get(Product, item.product_id) if item.product_id else None
        db.add(
            MaterialRequisitionItem(
                requisition_id=row.id,
                line_no=index,
                product_id=item.product_id,
                part_nbr=item.part_nbr,
                model=item.model,
                description=item.description,
                vendor=str(product.vendor or "").strip() if program_key == SINGLE_RAN_PROGRAM and product else "",
                uom=item.uom,
                quantity=item.quantity,
                remark=item.remark,
            )
        )
    db.flush()
    issue_material_requisition_row(db, row, actor or "Import")
    log_audit(db, "import_material_requisition_excel", "material_requisition", row.order_number, actor or "Import", {"file": filename, "sheet": sheet.title})
    return row


@app.post("/api/warehouse/material-requisitions/import-excel")
async def import_material_requisition_excels(
    request: Request,
    files: list[UploadFile] = File(...),
    default_warehouse_id: int = Form(0),
    actor: str = Form("Import"),
    program: str = Form(""),
    db: Session = Depends(db_session),
):
    require_roles(request, "Admin", "Management", "Requester", "Approval", "Warehouse Manager")
    require_roles(request, "Admin", "Management", "Warehouse Manager")
    program_key = material_requisition_import_program(request, program)
    actor = request_actor(request)
    if default_warehouse_id:
        require_warehouse_access(request, db, default_warehouse_id, program_key)
    results = []
    imported_rows: list[MaterialRequisition] = []
    for upload in files:
        try:
            content = await upload.read()
            workbook = load_workbook(io.BytesIO(content), data_only=True)
        except Exception as exc:
            results.append({"file": upload.filename, "sheet": "", "success": False, "message": "Could not read Excel file"})
            continue
        for sheet in workbook.worksheets:
            if sheet.sheet_state != "visible":
                continue
            try:
                row = import_mr_sheet(
                    db,
                    sheet,
                    upload.filename or "MR.xlsx",
                    default_warehouse_id,
                    actor,
                    request,
                    program_key,
                )
                db.commit()
                db.refresh(row)
                imported_rows.append(row)
                results.append({"file": upload.filename, "sheet": sheet.title, "success": True, "order": row.order_number})
            except Exception as exc:
                db.rollback()
                detail = exc.detail if isinstance(exc, HTTPException) else str(exc)
                results.append({"file": upload.filename, "sheet": sheet.title, "success": False, "message": detail})
    clear_warehouse_cache()
    return {
        "success": True,
        "imported": len(imported_rows),
        "failed": len([r for r in results if not r["success"]]),
        "results": results,
        "requisitions": [requisition_to_dict(r) for r in imported_rows],
    }


def list_material_transfer_headers(limit: int = 50, db: Session = Depends(db_session), viewer: str = "", role: str = "", program: str = DEFAULT_PROGRAM):
    program_key = normalize_program(program)
    rows = (
        db.query(MaterialTransfer)
        .options(joinedload(MaterialTransfer.from_warehouse), joinedload(MaterialTransfer.to_warehouse))
        .filter(MaterialTransfer.program == program_key)
        .order_by(MaterialTransfer.id.desc())
        .all()
    )
    visible_rows = [r for r in rows if user_can_view_transfer(r, viewer, role)]
    return {"success": True, "transfers": [transfer_to_dict(r, include_items=False) for r in visible_rows[: min(limit, 200)]]}


@app.get("/api/warehouse/material-transfers")
def list_material_transfers(request: Request, limit: int = 50, viewer: str = "", role: str = "", program: str = DEFAULT_PROGRAM, db: Session = Depends(db_session)):
    program_key = normalize_program(program)
    viewer, role = request_scope_viewer(request), current_user(request).role
    rows = (
        db.query(MaterialTransfer)
        .options(
            joinedload(MaterialTransfer.from_warehouse),
            joinedload(MaterialTransfer.to_warehouse),
            selectinload(MaterialTransfer.items).joinedload(MaterialTransferItem.product),
        )
        .filter(MaterialTransfer.program == program_key)
        .order_by(MaterialTransfer.id.desc())
        .all()
    )
    visible_rows = [r for r in rows if user_can_view_transfer(r, viewer, role)]
    return {"success": True, "transfers": [transfer_to_dict(r) for r in visible_rows[: min(limit, 200)]]}


@app.get("/api/warehouse/material-transfers/{transfer_id}")
def get_material_transfer(transfer_id: int, request: Request, viewer: str = "", role: str = "", program: str = DEFAULT_PROGRAM, db: Session = Depends(db_session)):
    program_key = normalize_program(program)
    viewer, role = request_scope_viewer(request), current_user(request).role
    row = db.query(MaterialTransfer).filter(MaterialTransfer.id == transfer_id, MaterialTransfer.program == program_key).first()
    if row is None:
        raise HTTPException(status_code=404, detail="Material transfer not found")
    if not user_can_view_transfer(row, viewer, role):
        raise HTTPException(status_code=403, detail="Not allowed to view this material transfer")
    return {"success": True, "transfer": transfer_to_dict(row)}


def list_material_return_headers(limit: int = 50, program: str = DEFAULT_PROGRAM, db: Session = Depends(db_session)):
    program_key = normalize_program(program)
    rows = (
        db.query(MaterialReturn)
        .options(joinedload(MaterialReturn.warehouse))
        .filter(MaterialReturn.program == program_key)
        .order_by(MaterialReturn.id.desc())
        .limit(min(limit, 200))
        .all()
    )
    return {"success": True, "returns": [material_return_to_dict(r, include_items=False) for r in rows]}


@app.get("/api/warehouse/material-returns")
def list_material_returns(request: Request, limit: int = 50, program: str = DEFAULT_PROGRAM, db: Session = Depends(db_session)):
    program_key = normalize_program(program)
    viewer, role = request_scope_viewer(request), current_user(request).role
    query = (
        db.query(MaterialReturn)
        .options(
            joinedload(MaterialReturn.warehouse),
            selectinload(MaterialReturn.items).joinedload(MaterialReturnItem.product),
        )
        .filter(MaterialReturn.program == program_key)
        .order_by(MaterialReturn.id.desc())
    )
    allowed = allowed_warehouse_ids(request, db, program_key)
    if allowed is not None:
        query = query.filter(MaterialReturn.warehouse_id.in_(allowed))
    rows = query.limit(min(limit, 200)).all()
    return {"success": True, "returns": [material_return_to_dict(r) for r in rows if user_can_view_material_return(r, viewer, role)]}


@app.get("/api/warehouse/material-returns/{return_id}")
def get_material_return(return_id: int, request: Request, program: str = DEFAULT_PROGRAM, db: Session = Depends(db_session)):
    program_key = normalize_program(program)
    viewer, role = request_scope_viewer(request), current_user(request).role
    row = db.query(MaterialReturn).options(joinedload(MaterialReturn.warehouse)).filter(MaterialReturn.id == return_id, MaterialReturn.program == program_key).first()
    if row is None:
        raise HTTPException(status_code=404, detail="Material return not found")
    if not user_can_view_material_return(row, viewer, role):
        raise HTTPException(status_code=403, detail="Not allowed to view this material return")
    return {"success": True, "return": material_return_to_dict(row)}


@app.get("/api/warehouse/notifications")
def warehouse_notifications(request: Request, user: str = "", program: str = DEFAULT_PROGRAM, db: Session = Depends(db_session)):
    program_key = normalize_program(program)
    user = request_actor(request)
    pending = db.query(MaterialRequisition).filter(MaterialRequisition.program == program_key, MaterialRequisition.status == "pending_approval").all()
    pending_transfers = (
        db.query(MaterialTransfer)
        .options(joinedload(MaterialTransfer.from_warehouse), joinedload(MaterialTransfer.to_warehouse))
        .filter(MaterialTransfer.program == program_key, MaterialTransfer.status == "pending_approval")
        .all()
    )
    pending_returns = (
        db.query(MaterialReturn)
        .options(joinedload(MaterialReturn.warehouse))
        .filter(MaterialReturn.program == program_key, MaterialReturn.status == "pending_warehouse")
        .all()
    )
    user_key = normalize_usage_key(user)
    approval_count = len(pending) if not user_key else sum(1 for row in pending if normalize_usage_key(row.receiver_name) == user_key)
    transfer_approval_count = len(pending_transfers) if not user_key else sum(
        1 for row in pending_transfers if normalize_usage_key(row.approver_name) == user_key
    )
    approved_rows = (
        db.query(MaterialRequisition)
        .options(joinedload(MaterialRequisition.warehouse))
        .filter(MaterialRequisition.program == program_key, MaterialRequisition.status == "approved")
        .all()
    )
    approved_transfer_rows = (
        db.query(MaterialTransfer)
        .options(joinedload(MaterialTransfer.from_warehouse), joinedload(MaterialTransfer.to_warehouse))
        .filter(MaterialTransfer.program == program_key, MaterialTransfer.status == "approved")
        .all()
    )
    approved_count = len(approved_rows) if not user_key else sum(
        1 for row in approved_rows if warehouse_manager_handles_mr(user, row)
    )
    approved_transfer_count = len(approved_transfer_rows) if not user_key else sum(
        1
        for row in approved_transfer_rows
        if warehouse_scope_matches(user, row.from_warehouse.name if row.from_warehouse else "")
        or warehouse_scope_matches(user, row.to_warehouse.name if row.to_warehouse else "")
    )
    pending_return_count = len(pending_returns) if not user_key else sum(
        1 for row in pending_returns if warehouse_scope_matches(user, row.warehouse.name if row.warehouse else "")
    )
    return {
        "success": True,
        "approval_count": approval_count + transfer_approval_count,
        "warehouse_queue_count": approved_count + approved_transfer_count + pending_return_count,
    }


@app.get("/api/warehouse/receive-orders")
def list_receive_orders(request: Request, limit: int = 50, offset: int = 0, program: str = DEFAULT_PROGRAM, db: Session = Depends(db_session)):
    program_key = normalize_program(program)
    query = (
        db.query(ReceiveOrder)
        .options(joinedload(ReceiveOrder.warehouse), selectinload(ReceiveOrder.items).joinedload(ReceiveOrderItem.product))
        .filter(ReceiveOrder.program == program_key)
        .order_by(ReceiveOrder.id.desc())
    )
    allowed = allowed_warehouse_ids(request, db, program_key)
    if allowed is not None:
        query = query.filter(ReceiveOrder.warehouse_id.in_(allowed))
    rows = query.offset(max(offset, 0)).limit(min(max(limit, 1), 200)).all()
    return {"success": True, "receipts": [receive_order_to_dict(r) for r in rows]}


@app.get("/api/warehouse/receive-orders/{order_id}")
def get_receive_order(order_id: int, request: Request, program: str = DEFAULT_PROGRAM, db: Session = Depends(db_session)):
    program_key = normalize_program(program)
    row = (
        db.query(ReceiveOrder)
        .options(joinedload(ReceiveOrder.warehouse), selectinload(ReceiveOrder.items).joinedload(ReceiveOrderItem.product))
        .filter(ReceiveOrder.id == order_id, ReceiveOrder.program == program_key)
        .first()
    )
    if row is None:
        raise HTTPException(status_code=404, detail="Receipt not found")
    require_warehouse_access(request, db, row.warehouse_id, program_key)
    return {"success": True, "receipt": receive_order_to_dict(row)}


@app.get("/api/warehouse/receive-orders/{order_id}/invoice")
def download_receive_order_invoice(order_id: int, request: Request, program: str = DEFAULT_PROGRAM, db: Session = Depends(db_session)):
    require_roles(request, "Admin", "Management", "Warehouse Manager")
    program_key = normalize_program(program)
    row = (
        db.query(ReceiveOrder)
        .options(undefer(ReceiveOrder.invoice_file_data))
        .filter(ReceiveOrder.id == order_id, ReceiveOrder.program == program_key)
        .first()
    )
    if row is None:
        raise HTTPException(status_code=404, detail="Receipt not found")
    require_warehouse_access(request, db, row.warehouse_id, program_key)
    if not row.invoice_file_data:
        raise HTTPException(status_code=404, detail="No invoice file attached to this receipt")
    filename = os.path.basename(str(row.invoice_file_name or "invoice")) or "invoice"
    return StreamingResponse(
        io.BytesIO(row.invoice_file_data),
        media_type=row.invoice_file_content_type or "application/octet-stream",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


def list_receive_order_headers(limit: int = 50, program: str = DEFAULT_PROGRAM, db: Session = Depends(db_session)):
    program_key = normalize_program(program)
    rows = (
        db.query(ReceiveOrder)
        .options(joinedload(ReceiveOrder.warehouse))
        .filter(ReceiveOrder.program == program_key)
        .order_by(ReceiveOrder.id.desc())
        .limit(min(limit, 200))
        .all()
    )
    return {"success": True, "receipts": [receive_order_header_to_dict(r) for r in rows]}


@app.post("/api/warehouse/material-requisitions")
def create_material_requisition(data: MaterialRequisitionIn, request: Request, db: Session = Depends(db_session)):
    program_key = normalize_program(data.program)
    user = require_material_request_access(request, program_key)
    actor = request_actor(request)
    submission_token = data.submission_token.strip()
    if submission_token and len(submission_token) > 128:
        raise HTTPException(status_code=400, detail="Invalid MR submission token")
    if submission_token:
        token_identity = f"{program_key}:{normalize_usage_key(actor)}:{submission_token}"
        if db.bind and db.bind.dialect.name == "postgresql":
            lock_key = int.from_bytes(hashlib.sha256(token_identity.encode("utf-8")).digest()[:8], "big", signed=True)
            db.execute(text("SELECT pg_advisory_xact_lock(:lock_key)"), {"lock_key": lock_key})
        previous_submit = (
            db.query(AuditLog)
            .filter(
                AuditLog.action == "material_requisition_submission_token",
                AuditLog.entity_type == "material_requisition_submission",
                AuditLog.entity_id == token_identity,
            )
            .order_by(AuditLog.id.desc())
            .first()
        )
        if previous_submit:
            try:
                previous_details = json.loads(previous_submit.details or "{}")
                previous_id = int(previous_details.get("requisition_id") or 0)
            except (TypeError, ValueError, json.JSONDecodeError):
                previous_id = 0
            previous_row = (
                db.query(MaterialRequisition)
                .filter(MaterialRequisition.id == previous_id, MaterialRequisition.program == program_key)
                .first()
                if previous_id
                else None
            )
            if previous_row:
                return {
                    "success": True,
                    "duplicate_submission": True,
                    "issue_order": None,
                    "requisition": requisition_to_dict(previous_row),
                }
    data.site_id = resolved_site_name(db, program_key, data.site_id)
    warehouse = require_warehouse(db, data.warehouse_id, program_key)
    if user.role.strip().lower() == "warehouse manager" and not user_can_access_warehouse(user, warehouse):
        raise HTTPException(status_code=403, detail="You do not have access to this warehouse")
    data.created_by = actor
    data.requester_name = data.created_by
    if not data.items:
        raise HTTPException(status_code=400, detail="At least one item is required")
    products_by_id = validate_material_requisition_part_numbers(db, data.items, program_key)
    validate_reservable_stock(db, data.warehouse_id, data.items, program_key)

    order_number = next_material_requisition_number(db, warehouse, program_key)
    row = MaterialRequisition(
        program=program_key,
        order_number=order_number,
        creation_date=data.creation_date,
        warehouse_id=data.warehouse_id,
        entity=data.entity,
        project_name=data.project_name,
        site_id=data.site_id,
        site_address=data.site_address,
        wo_no=data.wo_no,
        product_domain=data.product_domain,
        team_leader=data.team_leader,
        receiver_tel=data.receiver_tel,
        request_shipment_time=data.request_shipment_time,
        request_arrived_site_time=data.request_arrived_site_time,
        requester_name=data.requester_name,
        requester_title=data.requester_title,
        requester_signature=data.requester_signature,
        requester_date=data.requester_date,
        requester_comment=data.requester_comment,
        receiver_name=data.receiver_name.strip() or "Mustafa",
        receiver_title=data.receiver_title,
        receiver_signature=data.receiver_signature,
        receiver_date=data.receiver_date,
        receiver_comment=data.receiver_comment,
        return_reason=data.return_reason,
        status="draft",
        created_by=data.created_by,
    )
    db.add(row)
    db.flush()

    for index, item in enumerate(data.items, start=1):
        product = products_by_id[item.product_id]
        item_vendor = item.vendor.strip()
        if program_key == SINGLE_RAN_PROGRAM:
            if product is None:
                raise HTTPException(status_code=400, detail="Choose a Single RAN material from the search results")
            product_vendor = str(product.vendor or "").strip()
            if not item_vendor:
                raise HTTPException(status_code=400, detail=f"Vendor is required for {product_display_name(product)}")
            if product_vendor and item_vendor.casefold() != product_vendor.casefold():
                raise HTTPException(status_code=400, detail=f"Vendor does not match {product_display_name(product)}")
            item_vendor = product_vendor or item_vendor
        db.add(
            MaterialRequisitionItem(
                requisition_id=row.id,
                line_no=index,
                product_id=item.product_id,
                part_nbr=product_part_number(product.sku, product.part_number),
                model=item.model or (product.sku if product else ""),
                description=material_display_name(item.description or product_display_name(product), product.sku if product else ""),
                vendor=item_vendor if program_key == SINGLE_RAN_PROGRAM else "",
                uom=item.uom or (product.unit if product else "PCS"),
                quantity=item.quantity,
                remark=item.remark,
            )
        )

    db.flush()
    issue_order = None
    if data.issue_immediately and user.role.strip().lower() == "admin":
        row.status = "approved"
        issue_order = issue_material_requisition_row(db, row)
    else:
        row.status = "pending_approval"

    log_audit(
        db,
        "create_material_requisition",
        "material_requisition",
        row.order_number,
        data.created_by,
        data.model_dump(exclude={"submission_token"}),
    )
    if submission_token:
        db.add(
            AuditLog(
                action="material_requisition_submission_token",
                entity_type="material_requisition_submission",
                entity_id=token_identity,
                actor=data.created_by,
                details=json.dumps(
                    {"requisition_id": row.id, "order_number": row.order_number, "program": program_key}
                ),
            )
        )
    db.commit()
    db.refresh(row)
    if row.status == "pending_approval":
        try:
            notify_mr_created(row, db)
        except Exception:
            logger.exception("MR notification failed after save: %s", row.order_number)
    return {"success": True, "issue_order": issue_order, "requisition": requisition_to_dict(row)}


@app.post("/api/warehouse/material-requisitions/{requisition_id}/resubmit")
def resubmit_material_requisition(requisition_id: int, data: MaterialRequisitionIn, request: Request, db: Session = Depends(db_session)):
    program_key = normalize_program(data.program)
    user = require_material_request_access(request, program_key)
    data.site_id = resolved_site_name(db, program_key, data.site_id)
    row = (
        db.query(MaterialRequisition)
        .filter(MaterialRequisition.id == requisition_id, MaterialRequisition.program == program_key)
        .with_for_update()
        .first()
    )
    if row is None:
        raise HTTPException(status_code=404, detail="Material requisition not found")
    if user.role.strip().lower() != "admin" and normalize_usage_key(row.created_by) != normalize_usage_key(request_actor(request)):
        raise HTTPException(status_code=403, detail="You can only resubmit your own requisitions")
    if str(row.status or "").strip().lower() == "issued" or material_requisition_has_issue_history(db, row):
        raise HTTPException(
            status_code=409,
            detail=(
                "An issued material requisition cannot be edited or have its lines replaced. "
                "Use a controlled reversal/void workflow; inventory history must be preserved."
            ),
        )
    if row.status != "returned_for_edit":
        raise HTTPException(status_code=400, detail=f"MR cannot be edited from status {row.status}")
    warehouse = require_warehouse(db, data.warehouse_id, program_key)
    if user.role.strip().lower() == "warehouse manager" and not user_can_access_warehouse(user, warehouse):
        raise HTTPException(status_code=403, detail="You do not have access to this warehouse")
    if not data.items:
        raise HTTPException(status_code=400, detail="At least one item is required")
    products_by_id = validate_material_requisition_part_numbers(db, data.items, program_key)
    validate_reservable_stock(db, data.warehouse_id, data.items, program_key, exclude_requisition_id=row.id)

    row.creation_date = data.creation_date
    row.warehouse_id = data.warehouse_id
    row.entity = data.entity
    row.project_name = data.project_name
    row.site_id = data.site_id
    row.site_address = data.site_address
    row.wo_no = data.wo_no
    row.product_domain = data.product_domain
    row.team_leader = data.team_leader
    row.receiver_tel = data.receiver_tel
    row.request_shipment_time = data.request_shipment_time
    row.request_arrived_site_time = data.request_arrived_site_time
    row.requester_name = request_actor(request)
    row.requester_title = data.requester_title
    row.requester_signature = data.requester_signature
    row.requester_date = data.requester_date
    row.requester_comment = data.requester_comment
    row.receiver_name = data.receiver_name.strip() or "Mustafa"
    row.receiver_title = data.receiver_title
    row.receiver_signature = data.receiver_signature
    row.receiver_date = data.receiver_date
    row.receiver_comment = data.receiver_comment
    row.return_reason = ""
    row.status = "pending_approval"

    db.query(MaterialRequisitionItem).filter(MaterialRequisitionItem.requisition_id == row.id).delete()
    for index, item in enumerate(data.items, start=1):
        product = products_by_id[item.product_id]
        item_vendor = item.vendor.strip()
        if program_key == SINGLE_RAN_PROGRAM:
            if product is None:
                raise HTTPException(status_code=400, detail="Choose a Single RAN material from the search results")
            product_vendor = str(product.vendor or "").strip()
            if not item_vendor:
                raise HTTPException(status_code=400, detail=f"Vendor is required for {product_display_name(product)}")
            if product_vendor and item_vendor.casefold() != product_vendor.casefold():
                raise HTTPException(status_code=400, detail=f"Vendor does not match {product_display_name(product)}")
            item_vendor = product_vendor or item_vendor
        db.add(
            MaterialRequisitionItem(
                requisition_id=row.id,
                line_no=index,
                product_id=item.product_id,
                part_nbr=product_part_number(product.sku, product.part_number),
                model=item.model or (product.sku if product else ""),
                description=material_display_name(item.description or product_display_name(product), product.sku if product else ""),
                vendor=item_vendor if program_key == SINGLE_RAN_PROGRAM else "",
                uom=item.uom or (product.unit if product else "PCS"),
                quantity=item.quantity,
                remark=item.remark,
            )
        )

    log_audit(db, "resubmit_material_requisition", "material_requisition", row.order_number, request_actor(request), data.model_dump())
    db.commit()
    db.refresh(row)
    try:
        notify_mr_created(row, db)
    except Exception:
        logger.exception("MR notification failed after resubmit: %s", row.order_number)
    return {"success": True, "requisition": requisition_to_dict(row)}


@app.post("/api/warehouse/material-transfers")
def create_material_transfer(data: MaterialTransferIn, request: Request, db: Session = Depends(db_session)):
    user = require_roles(request, "Admin", "Management", "Requester", "Warehouse Manager")
    program_key = normalize_program(data.program)
    if user.role.strip().lower() == "requester":
        require_warehouse(db, data.from_warehouse_id, program_key)
    else:
        require_warehouse_access(request, db, data.from_warehouse_id, program_key)
    require_warehouse(db, data.to_warehouse_id, program_key)
    if data.from_warehouse_id == data.to_warehouse_id:
        raise HTTPException(status_code=400, detail="From and To warehouse must be different")
    if not data.items:
        raise HTTPException(status_code=400, detail="At least one item is required")
    validate_reservable_stock(db, data.from_warehouse_id, data.items, program_key)

    row = MaterialTransfer(
        program=program_key,
        transfer_number=next_number(db, MaterialTransfer, "TR"),
        transfer_date=data.transfer_date or local_today(),
        from_warehouse_id=data.from_warehouse_id,
        to_warehouse_id=data.to_warehouse_id,
        reference_no=data.reference_no.strip(),
        reason=data.reason.strip(),
        requester_name=request_actor(request),
        requester_title=data.requester_title.strip(),
        approver_name=data.approver_name.strip(),
        approver_title=data.approver_title.strip(),
        receiver_name=data.receiver_name.strip(),
        status="pending_approval",
        created_by=request_actor(request),
    )
    db.add(row)
    db.flush()

    for index, item in enumerate(data.items, start=1):
        product = require_product(db, item.product_id, program_key)
        db.add(
            MaterialTransferItem(
                transfer_id=row.id,
                line_no=index,
                product_id=item.product_id,
                part_nbr=product_part_number(product.sku, product.part_number),
                description=product_display_name(product),
                uom=product.unit,
                quantity=item.quantity,
                remark=item.remark.strip(),
            )
        )

    log_audit(db, "create_material_transfer", "material_transfer", row.transfer_number, row.created_by, data.model_dump())
    db.commit()
    db.refresh(row)
    notify_transfer_created(row, db)
    return {"success": True, "transfer_number": row.transfer_number, "transfer": transfer_to_dict(row)}


@app.post("/api/warehouse/material-transfers/{transfer_id}/return-for-edit")
def return_material_transfer_for_edit(transfer_id: int, data: MaterialRequisitionActionIn, request: Request, db: Session = Depends(db_session)):
    require_roles(request, "Admin", "Management", "Approval")
    program_key = normalize_program(data.program)
    row = (
        db.query(MaterialTransfer)
        .filter(MaterialTransfer.id == transfer_id, MaterialTransfer.program == program_key)
        .with_for_update()
        .first()
    )
    if row is None:
        raise HTTPException(status_code=404, detail="Material transfer not found")
    if row.status != "pending_approval":
        raise HTTPException(status_code=400, detail=f"Transfer cannot be returned for edit from status {row.status}")
    comment = data.comment.strip()
    if not comment:
        raise HTTPException(status_code=400, detail="Return reason is required")
    actor = request_actor(request)
    row.approver_name = actor or row.approver_name
    row.approver_title = data.title or row.approver_title
    row.approver_date = local_today()
    row.approver_comment = comment
    row.status = "returned_for_edit"
    log_audit(db, "return_material_transfer_for_edit", "material_transfer", row.transfer_number, actor or "approval", data.model_dump())
    db.commit()
    db.refresh(row)
    notify_transfer_returned_for_edit(row, db)
    return {"success": True, "transfer": transfer_to_dict(row)}


@app.post("/api/warehouse/material-transfers/{transfer_id}/return-by-destination")
def return_material_transfer_by_destination(transfer_id: int, data: MaterialRequisitionActionIn, request: Request, db: Session = Depends(db_session)):
    require_roles(request, "Admin", "Management", "Warehouse Manager")
    program_key = normalize_program(data.program)
    row = (
        db.query(MaterialTransfer)
        .filter(MaterialTransfer.id == transfer_id, MaterialTransfer.program == program_key)
        .with_for_update()
        .first()
    )
    if row is None:
        raise HTTPException(status_code=404, detail="Material transfer not found")
    if row.status != "approved":
        raise HTTPException(status_code=400, detail=f"Transfer cannot be returned from status {row.status}")
    require_warehouse_access(request, db, row.to_warehouse_id, program_key)
    comment = data.comment.strip()
    if not comment:
        raise HTTPException(status_code=400, detail="Return reason is required")

    actor = request_actor(request)
    row.receiver_name = actor or row.receiver_name
    row.receiver_date = local_today()
    row.receiver_comment = comment
    row.status = "returned_for_edit"
    log_audit(
        db,
        "return_material_transfer_by_destination",
        "material_transfer",
        row.transfer_number,
        actor or "warehouse_manager",
        data.model_dump(),
    )
    db.commit()
    db.refresh(row)
    notify_transfer_returned_by_destination(row, db)
    return {"success": True, "transfer": transfer_to_dict(row)}


@app.post("/api/warehouse/material-transfers/{transfer_id}/resubmit")
def resubmit_material_transfer(transfer_id: int, data: MaterialTransferIn, request: Request, db: Session = Depends(db_session)):
    user = require_roles(request, "Admin", "Management", "Requester", "Warehouse Manager")
    program_key = normalize_program(data.program)
    row = (
        db.query(MaterialTransfer)
        .filter(MaterialTransfer.id == transfer_id, MaterialTransfer.program == program_key)
        .with_for_update()
        .first()
    )
    if row is None:
        raise HTTPException(status_code=404, detail="Material transfer not found")
    role_key = normalize_usage_key(user.role)
    if role_key not in {"admin", "management"} and normalize_usage_key(row.created_by) != normalize_usage_key(request_actor(request)):
        raise HTTPException(status_code=403, detail="You can only resubmit your own material transfers")
    if row.status != "returned_for_edit":
        raise HTTPException(status_code=400, detail=f"Transfer cannot be edited from status {row.status}")
    if role_key == "requester":
        require_warehouse(db, data.from_warehouse_id, program_key)
    else:
        require_warehouse_access(request, db, data.from_warehouse_id, program_key)
    require_warehouse(db, data.to_warehouse_id, program_key)
    if data.from_warehouse_id == data.to_warehouse_id:
        raise HTTPException(status_code=400, detail="From and To warehouse must be different")
    if not data.items:
        raise HTTPException(status_code=400, detail="At least one item is required")
    validate_reservable_stock(db, data.from_warehouse_id, data.items, program_key, exclude_transfer_id=row.id)

    validated_items = []
    for item in data.items:
        product = require_product(db, item.product_id, program_key)
        validated_items.append((item, product))

    row.transfer_date = data.transfer_date or local_today()
    row.from_warehouse_id = data.from_warehouse_id
    row.to_warehouse_id = data.to_warehouse_id
    row.reference_no = data.reference_no.strip()
    row.reason = data.reason.strip()
    row.requester_name = request_actor(request)
    row.requester_title = data.requester_title.strip()
    row.approver_name = data.approver_name.strip()
    row.approver_title = data.approver_title.strip()
    row.approver_date = ""
    row.approver_comment = ""
    row.receiver_name = data.receiver_name.strip()
    row.receiver_date = ""
    row.receiver_comment = ""
    row.status = "pending_approval"

    db.query(MaterialTransferItem).filter(MaterialTransferItem.transfer_id == row.id).delete()
    for index, (item, product) in enumerate(validated_items, start=1):
        db.add(
            MaterialTransferItem(
                transfer_id=row.id,
                line_no=index,
                product_id=item.product_id,
                part_nbr=product_part_number(product.sku, product.part_number),
                description=product_display_name(product),
                uom=product.unit,
                quantity=item.quantity,
                remark=item.remark.strip(),
            )
        )

    log_audit(db, "resubmit_material_transfer", "material_transfer", row.transfer_number, request_actor(request), data.model_dump())
    db.commit()
    db.refresh(row)
    notify_transfer_created(row, db)
    return {"success": True, "transfer": transfer_to_dict(row)}


@app.post("/api/warehouse/material-transfers/{transfer_id}/approve")
def approve_material_transfer(transfer_id: int, data: MaterialRequisitionActionIn, request: Request, db: Session = Depends(db_session)):
    require_roles(request, "Admin", "Management", "Approval")
    program_key = normalize_program(data.program)
    row = (
        db.query(MaterialTransfer)
        .filter(MaterialTransfer.id == transfer_id, MaterialTransfer.program == program_key)
        .with_for_update()
        .first()
    )
    if row is None:
        raise HTTPException(status_code=404, detail="Material transfer not found")
    if row.status != "pending_approval":
        raise HTTPException(status_code=400, detail=f"Transfer cannot be approved from status {row.status}")
    validate_reservable_stock(db, row.from_warehouse_id, row.items, program_key, exclude_transfer_id=row.id)
    actor = request_actor(request)
    row.approver_name = actor or row.approver_name
    row.approver_title = data.title or row.approver_title
    row.approver_date = local_today()
    row.approver_comment = data.comment
    row.status = "approved"
    log_audit(db, "approve_material_transfer", "material_transfer", row.transfer_number, actor or "approval", data.model_dump())
    db.commit()
    db.refresh(row)
    notify_transfer_approved(row, db)
    return {"success": True, "transfer": transfer_to_dict(row)}


@app.post("/api/warehouse/material-transfers/{transfer_id}/reject")
def reject_material_transfer(transfer_id: int, data: MaterialRequisitionActionIn, request: Request, db: Session = Depends(db_session)):
    require_roles(request, "Admin", "Management", "Approval")
    program_key = normalize_program(data.program)
    row = (
        db.query(MaterialTransfer)
        .filter(MaterialTransfer.id == transfer_id, MaterialTransfer.program == program_key)
        .with_for_update()
        .first()
    )
    if row is None:
        raise HTTPException(status_code=404, detail="Material transfer not found")
    if row.status != "pending_approval":
        raise HTTPException(status_code=400, detail=f"Transfer cannot be rejected from status {row.status}")
    actor = request_actor(request)
    row.approver_name = actor or row.approver_name
    row.approver_title = data.title or row.approver_title
    row.approver_date = local_today()
    row.approver_comment = data.comment
    row.status = "rejected"
    log_audit(db, "reject_material_transfer", "material_transfer", row.transfer_number, actor or "approval", data.model_dump())
    db.commit()
    db.refresh(row)
    return {"success": True, "transfer": transfer_to_dict(row)}


@app.post("/api/warehouse/material-transfers/{transfer_id}/confirm")
def confirm_material_transfer(transfer_id: int, request: Request, data: MaterialRequisitionActionIn = MaterialRequisitionActionIn(), db: Session = Depends(db_session)):
    require_roles(request, "Admin", "Management", "Warehouse Manager")
    program_key = normalize_program(data.program)
    row = (
        db.query(MaterialTransfer)
        .filter(MaterialTransfer.id == transfer_id, MaterialTransfer.program == program_key)
        .with_for_update()
        .first()
    )
    if row is None:
        raise HTTPException(status_code=404, detail="Material transfer not found")
    if row.status != "approved":
        raise HTTPException(status_code=400, detail=f"Transfer cannot be confirmed from status {row.status}")
    require_warehouse_access(request, db, row.to_warehouse_id, program_key)
    actor = request_actor(request)

    for item in row.items:
        product = require_product(db, item.product_id, program_key)
        from_balance = locked_stock_balance(db, row.from_warehouse_id, item.product_id, program_key)
        if from_balance.quantity < item.quantity:
            raise HTTPException(
                status_code=400,
                detail=f"Insufficient stock for {product_display_name(product)}. Requested {item.quantity}, available {from_balance.quantity}.",
            )

    for item in row.items:
        from_balance = locked_stock_balance(db, row.from_warehouse_id, item.product_id, program_key)
        to_balance = locked_stock_balance(db, row.to_warehouse_id, item.product_id, program_key)
        from_balance.quantity -= item.quantity
        to_balance.quantity += item.quantity
        db.add(
            StockMovement(
                program=program_key,
                movement_type="transfer_out",
                product_id=item.product_id,
                warehouse_id=row.from_warehouse_id,
                quantity=-item.quantity,
                reference=row.transfer_number,
                note=f"Transfer to {row.to_warehouse.name if row.to_warehouse else row.to_warehouse_id}",
                created_by=actor,
            )
        )
        db.add(
            StockMovement(
                program=program_key,
                movement_type="transfer_in",
                product_id=item.product_id,
                warehouse_id=row.to_warehouse_id,
                quantity=item.quantity,
                reference=row.transfer_number,
                note=f"Transfer from {row.from_warehouse.name if row.from_warehouse else row.from_warehouse_id}",
                created_by=actor,
            )
        )

    row.receiver_name = actor
    row.receiver_date = local_today()
    row.receiver_comment = data.comment
    row.status = "transferred"
    log_audit(db, "confirm_material_transfer", "material_transfer", row.transfer_number, actor, data.model_dump())
    db.commit()
    db.refresh(row)
    return {"success": True, "transfer": transfer_to_dict(row)}


def return_condition_is_damaged(condition: str) -> bool:
    return normalize_usage_key(condition) in {"damage", "damaged"}


SR_DAMAGE_SERIAL_MARKER = "__SR_DAMAGE_SERIAL__:"
SR_DAMAGE_PENDING_NEW = "pending_damage_new"
SR_DAMAGE_PENDING_ISSUED = "pending_damage_issued"


def normalize_damage_serials(values: list[str]) -> list[str]:
    return [str(value or "").strip() for value in values if str(value or "").strip()]


def encode_sr_damage_remark(serial_number: str, remark: str = "") -> str:
    payload = {"serial_number": serial_number.strip(), "remark": str(remark or "").strip()}
    return SR_DAMAGE_SERIAL_MARKER + json.dumps(payload, ensure_ascii=True, separators=(",", ":"))


def decode_sr_damage_remark(value: str = "") -> tuple[str, str]:
    text_value = str(value or "")
    if not text_value.startswith(SR_DAMAGE_SERIAL_MARKER):
        return "", text_value
    try:
        payload = json.loads(text_value[len(SR_DAMAGE_SERIAL_MARKER):])
    except (TypeError, ValueError, json.JSONDecodeError):
        return "", text_value
    return str(payload.get("serial_number") or "").strip(), str(payload.get("remark") or "").strip()


def lock_product_serial(db: Session, program: str, serial_number: str) -> ProductSerial | None:
    return (
        db.query(ProductSerial)
        .filter(
            ProductSerial.program == normalize_program(program),
            func.lower(func.trim(ProductSerial.serial_number)) == serial_number.strip().lower(),
        )
        .with_for_update()
        .first()
    )


def reserve_sr_damage_serial(
    db: Session,
    product: Product,
    serial_number: str,
    requester_submission: bool,
) -> ProductSerial:
    serial = serial_number.strip()
    row = lock_product_serial(db, SINGLE_RAN_PROGRAM, serial)
    if row is not None:
        if row.product_id != product.id:
            raise HTTPException(status_code=400, detail=f"Serial {serial} belongs to another material")
        if row.status != "with_technician":
            raise HTTPException(status_code=400, detail=f"Serial {serial} is not available for a Damage return ({row.status})")
        if requester_submission:
            row.status = SR_DAMAGE_PENDING_ISSUED
        return row

    row = ProductSerial(
        program=SINGLE_RAN_PROGRAM,
        product_id=product.id,
        serial_number=serial,
        status=SR_DAMAGE_PENDING_NEW if requester_submission else "damaged",
    )
    db.add(row)
    return row


@app.post("/api/warehouse/damage-inventory/reconcile")
def reconcile_damaged_returns(request: Request, program: str = DEFAULT_PROGRAM, db: Session = Depends(db_session)):
    actor = require_roles(request, "Admin")
    program_key = normalize_program(program)
    if is_single_ran(program_key):
        raise HTTPException(status_code=400, detail="Single RAN Damage returns must be submitted with Serial Numbers")
    damage_warehouse = get_or_create_virtual_damage_warehouse(db, program_key)
    lines = (
        db.query(MaterialReturnItem, MaterialReturn, Product, Warehouse)
        .join(MaterialReturn, MaterialReturn.id == MaterialReturnItem.return_id)
        .join(Product, Product.id == MaterialReturnItem.product_id)
        .join(Warehouse, Warehouse.id == MaterialReturn.warehouse_id)
        .filter(
            MaterialReturn.program == program_key,
            MaterialReturn.status == "confirmed",
            func.lower(func.trim(MaterialReturnItem.condition)).in_(["damage", "damaged"]),
        )
        .order_by(MaterialReturn.id.asc(), MaterialReturnItem.line_no.asc())
        .with_for_update(of=MaterialReturn)
        .all()
    )
    migrated_lines = 0
    migrated_quantity = 0.0
    already_in_damage = 0
    duplicate_lines = 0
    for item, return_row, product, source in lines:
        movements = db.query(StockMovement).filter(
            StockMovement.program == program_key,
            StockMovement.movement_type == "damage_in",
            StockMovement.source_item_id == item.id,
        ).order_by(StockMovement.id.asc()).with_for_update().all()
        if len(movements) > 1:
            duplicate_lines += 1
            continue
        if movements:
            movement = movements[0]
            if movement.warehouse_id == damage_warehouse.id:
                already_in_damage += 1
                continue
            old_warehouse = db.get(Warehouse, movement.warehouse_id) if movement.warehouse_id else None
            old_balance = db.query(StockBalance).filter(
                StockBalance.program == program_key,
                StockBalance.warehouse_id == old_warehouse.id,
                StockBalance.product_id == item.product_id,
            ).with_for_update().first() if old_warehouse else None
            quantity = float(movement.quantity or item.quantity or 0)
            if old_balance is not None and float(old_balance.quantity or 0) < quantity:
                duplicate_lines += 1
                continue
            if old_balance is not None:
                old_balance.quantity = float(old_balance.quantity or 0) - quantity
            locked_stock_balance(db, damage_warehouse.id, item.product_id, program_key).quantity += quantity
            movement.warehouse_id = damage_warehouse.id
            movement.note = f"{movement.note or ''} | Consolidated into Damage warehouse from {source.name}".strip(" |")
        else:
            quantity = float(item.quantity or 0)
            locked_stock_balance(db, damage_warehouse.id, item.product_id, program_key).quantity += quantity
            db.add(StockMovement(
                program=program_key,
                movement_type="damage_in",
                product_id=item.product_id,
                warehouse_id=damage_warehouse.id,
                quantity=quantity,
                reference=return_row.return_number,
                source_item_id=item.id,
                note=f"Historical damaged return imported from {source.name}; site {return_row.site_id or return_row.site_address}",
                created_by=actor.username,
            ))
        migrated_lines += 1
        migrated_quantity += quantity

    log_audit(db, "reconcile_damaged_returns", "warehouse", damage_warehouse.name, actor.username, {
        "program": program_key,
        "migrated_lines": migrated_lines,
        "migrated_quantity": migrated_quantity,
        "duplicate_lines": duplicate_lines,
    })
    db.commit()
    clear_warehouse_cache()
    return {
        "success": True,
        "warehouse": damage_warehouse.name,
        "migrated_lines": migrated_lines,
        "migrated_quantity": migrated_quantity,
        "already_in_damage": already_in_damage,
        "duplicate_lines_requires_review": duplicate_lines,
    }


@app.post("/api/warehouse/material-returns")
def create_material_return(data: MaterialReturnIn, request: Request, db: Session = Depends(db_session)):
    user = require_roles(request, "Admin", "Management", "Warehouse Manager", "Requester")
    program_key = normalize_program(data.program)
    source_warehouse = require_warehouse(db, data.warehouse_id, program_key)
    requester_submission = user.role.strip().lower() == "requester"
    site_inventory_enabled = site_inventory_integration_enabled(
        "SITE_INVENTORY_RETURN_ENABLED", program_key, normalize_program
    )
    material_status = str(data.material_status or "New").strip()
    if is_single_ran(program_key):
        allowed_material_statuses = {"dismantle": "Dismantle", "new": "New"}
        material_status = allowed_material_statuses.get(material_status.casefold(), "")
        if not material_status:
            raise HTTPException(status_code=400, detail="Material Status must be Dismantle or New")
    else:
        material_status = ""
    if not requester_submission:
        require_warehouse_access(request, db, data.warehouse_id, program_key)
    data.created_by = request_actor(request)
    if not data.items:
        raise HTTPException(status_code=400, detail="At least one item is required")

    row = MaterialReturn(
        program=program_key,
        return_number=next_number(db, MaterialReturn, "RET"),
        return_date=data.return_date or local_today(),
        site_id=canonical_site_area_name(data.site_id),
        site_address=data.site_address.strip(),
        warehouse_id=data.warehouse_id,
        returned_by=data.returned_by.strip(),
        received_by="" if requester_submission else data.created_by,
        reason=data.reason.strip(),
        status="pending_warehouse" if requester_submission else "confirmed",
        created_by=data.created_by.strip() or "manager",
    )
    db.add(row)
    db.flush()
    if is_single_ran(program_key):
        row.sr_material_status = SrMaterialReturnStatus(status=material_status)

    stock_added_quantity = 0
    damaged_quantity_quarantined = 0
    damaged_quantity_pending = 0
    virtual_warehouse = None
    prepared_items: list[tuple[MaterialReturnItemIn, Product, bool, float, str, ProductSerial | None]] = []
    seen_damage_serials: set[str] = set()
    for item in data.items:
        product = require_product(db, item.product_id, program_key)
        damaged = return_condition_is_damaged(item.condition)
        if is_single_ran(program_key) and damaged:
            serial_numbers = normalize_damage_serials(item.serial_numbers)
            if not serial_numbers:
                raise HTTPException(status_code=400, detail=f"Serial Number is required for damaged material {product_part_number(product.sku, product.part_number)}")
            if item.quantity != len(serial_numbers):
                raise HTTPException(status_code=400, detail=f"Damaged quantity for {product_part_number(product.sku, product.part_number)} must equal its serial count")
            for serial_number in serial_numbers:
                serial_key = serial_number.casefold()
                if serial_key in seen_damage_serials:
                    raise HTTPException(status_code=400, detail=f"Duplicate Damage serial in this return: {serial_number}")
                seen_damage_serials.add(serial_key)
                serial_row = reserve_sr_damage_serial(db, product, serial_number, requester_submission)
                prepared_items.append((item, product, damaged, 1, serial_number, serial_row))
            continue
        prepared_items.append((item, product, damaged, item.quantity, "", None))

    return_lines = []
    for index, (item, product, damaged, item_quantity, serial_number, serial_row) in enumerate(prepared_items, start=1):
        return_item = MaterialReturnItem(
            return_id=row.id,
            line_no=index,
            product_id=item.product_id,
            part_nbr=product_part_number(product.sku, product.part_number),
            description=product_display_name(product),
            uom=product.unit,
            quantity=item_quantity,
            condition=item.condition.strip() or "Good",
            remark=encode_sr_damage_remark(serial_number, item.remark) if serial_number else item.remark.strip(),
        )
        db.add(return_item)
        db.flush()
        return_lines.append((return_item, item, product, damaged, item_quantity, serial_number, serial_row))

    site_receipt = None
    site_lines_by_id = {}
    if not requester_submission and site_inventory_enabled:
        site_receipt, validated_lines = prepare_material_return_receipt(
            db, program_key, row.site_id, [entry[0] for entry in return_lines]
        )
        site_lines_by_id = {entry[0].id: entry[1:] for entry in validated_lines}

    for return_item, item, product, damaged, item_quantity, serial_number, serial_row in return_lines:
        if requester_submission:
            if damaged:
                damaged_quantity_pending += item_quantity
            continue

        if site_inventory_enabled:
            site_product, site_quantity, site_uom = site_lines_by_id[return_item.id]
        if damaged:
            virtual_warehouse = virtual_warehouse or get_or_create_virtual_damage_warehouse(db, program_key, source_warehouse)
            locked_stock_balance(db, virtual_warehouse.id, item.product_id, program_key).quantity += item_quantity
            damaged_quantity_quarantined += item_quantity
            if serial_row is not None:
                serial_row.status = "damaged"
                serial_row.warehouse_id = virtual_warehouse.id
                serial_row.technician_id = None
        else:
            locked_stock_balance(db, data.warehouse_id, item.product_id, program_key).quantity += item_quantity
            stock_added_quantity += item_quantity
        if site_inventory_enabled:
            post_material_return_site_movement(
                db,
                program=program_key,
                site_id=site_receipt.id,
                return_id=row.id,
                return_number=row.return_number,
                line_id=return_item.id,
                product_id=site_product.id,
                quantity=site_quantity,
                uom=site_uom,
                actor=row.created_by,
                effective_date=local_today(),
            )
        db.add(
            StockMovement(
                program=program_key,
                movement_type="damage_in" if damaged else "return_in",
                product_id=item.product_id,
                warehouse_id=virtual_warehouse.id if damaged else data.warehouse_id,
                quantity=item_quantity,
                serial_number=serial_number,
                reference=row.return_number,
                source_item_id=return_item.id,
                note=(
                    f"Damaged return quarantined from {source_warehouse.name}; site {row.site_id or row.site_address}"
                    if damaged else f"Returned from site {row.site_id or row.site_address}: {item.condition.strip() or 'Good'}"
                ),
                created_by=row.created_by,
            )
        )

    log_audit(
        db,
        "submit_material_return" if requester_submission else "create_material_return",
        "material_return",
        row.return_number,
        row.created_by,
        data.model_dump(),
    )
    db.commit()
    db.refresh(row)
    clear_warehouse_cache()
    return {
        "success": True,
        "return_number": row.return_number,
        "return": material_return_to_dict(row),
        "stock_added_quantity": stock_added_quantity,
        "damaged_quantity_quarantined": damaged_quantity_quarantined,
        "damaged_quantity_pending": damaged_quantity_pending,
    }


@app.post("/api/warehouse/material-returns/{return_id}/approve")
def approve_material_return(return_id: int, data: MaterialRequisitionActionIn, request: Request, db: Session = Depends(db_session)):
    require_roles(request, "Admin", "Management", "Warehouse Manager")
    program_key = normalize_program(data.program)
    row = (
        db.query(MaterialReturn)
        .options(selectinload(MaterialReturn.items), joinedload(MaterialReturn.warehouse))
        .filter(MaterialReturn.id == return_id, MaterialReturn.program == program_key)
        .with_for_update(of=MaterialReturn)
        .first()
    )
    if row is None:
        raise HTTPException(status_code=404, detail="Material return not found")
    if row.status != "pending_warehouse":
        raise HTTPException(status_code=400, detail=f"Return cannot be approved from status {row.status}")
    require_warehouse_access(request, db, row.warehouse_id, program_key)

    actor = request_actor(request)
    site_inventory_enabled = site_inventory_integration_enabled(
        "SITE_INVENTORY_RETURN_ENABLED", program_key, normalize_program
    )
    stock_added_quantity = 0
    damaged_quantity_quarantined = 0
    source_warehouse = require_warehouse(db, row.warehouse_id, program_key)
    virtual_warehouse = None
    site_receipt = None
    site_lines_by_id = {}
    if site_inventory_enabled:
        site_receipt, validated_lines = prepare_material_return_receipt(
            db, program_key, row.site_id, row.items
        )
        site_lines_by_id = {entry[0].id: entry[1:] for entry in validated_lines}
    for item in row.items:
        if site_inventory_enabled:
            site_product, site_quantity, site_uom = site_lines_by_id[item.id]
        if return_condition_is_damaged(item.condition):
            serial_number, _display_remark = decode_sr_damage_remark(item.remark)
            serial_row = None
            if is_single_ran(program_key):
                if not serial_number or item.quantity != 1:
                    raise HTTPException(status_code=400, detail="Every Single RAN damaged return unit requires one Serial Number")
                serial_row = lock_product_serial(db, program_key, serial_number)
                if serial_row is None or serial_row.product_id != item.product_id or serial_row.status not in {SR_DAMAGE_PENDING_NEW, SR_DAMAGE_PENDING_ISSUED}:
                    raise HTTPException(status_code=400, detail=f"Damage serial is no longer pending or belongs to another material: {serial_number}")
            virtual_warehouse = virtual_warehouse or get_or_create_virtual_damage_warehouse(db, program_key, source_warehouse)
            locked_stock_balance(db, virtual_warehouse.id, item.product_id, program_key).quantity += item.quantity
            damaged_quantity_quarantined += item.quantity
            if serial_row is not None:
                serial_row.status = "damaged"
                serial_row.warehouse_id = virtual_warehouse.id
                serial_row.technician_id = None
            db.add(
                StockMovement(
                    program=program_key,
                    movement_type="damage_in",
                    product_id=item.product_id,
                    warehouse_id=virtual_warehouse.id,
                    quantity=item.quantity,
                    serial_number=serial_number,
                    reference=row.return_number,
                    source_item_id=item.id,
                    note=f"Approved damaged return quarantined from {source_warehouse.name}; site {row.site_id or row.site_address}",
                    created_by=actor,
                )
            )
            if site_inventory_enabled:
                post_material_return_site_movement(
                    db,
                    program=program_key,
                    site_id=site_receipt.id,
                    return_id=row.id,
                    return_number=row.return_number,
                    line_id=item.id,
                    product_id=site_product.id,
                    quantity=site_quantity,
                    uom=site_uom,
                    actor=actor,
                    effective_date=local_today(),
                )
            continue
        locked_stock_balance(db, row.warehouse_id, item.product_id, program_key).quantity += item.quantity
        stock_added_quantity += item.quantity
        db.add(
            StockMovement(
                program=program_key,
                movement_type="return_in",
                product_id=item.product_id,
                warehouse_id=row.warehouse_id,
                quantity=item.quantity,
                reference=row.return_number,
                source_item_id=item.id,
                note=f"Approved return from site {row.site_id or row.site_address}: {item.condition or 'Good'}",
                created_by=actor,
            )
        )
        if site_inventory_enabled:
            post_material_return_site_movement(
                db,
                program=program_key,
                site_id=site_receipt.id,
                return_id=row.id,
                return_number=row.return_number,
                line_id=item.id,
                product_id=site_product.id,
                quantity=site_quantity,
                uom=site_uom,
                actor=actor,
                effective_date=local_today(),
            )
    row.received_by = actor
    row.status = "confirmed"
    log_audit(db, "approve_material_return", "material_return", row.return_number, actor, data.model_dump())
    db.commit()
    db.refresh(row)
    clear_warehouse_cache()
    return {
        "success": True,
        "return": material_return_to_dict(row),
        "stock_added_quantity": stock_added_quantity,
        "damaged_quantity_quarantined": damaged_quantity_quarantined,
    }


@app.post("/api/warehouse/material-returns/{return_id}/reject")
def reject_material_return(return_id: int, data: MaterialRequisitionActionIn, request: Request, db: Session = Depends(db_session)):
    require_roles(request, "Admin", "Management", "Warehouse Manager")
    program_key = normalize_program(data.program)
    row = db.query(MaterialReturn).options(joinedload(MaterialReturn.warehouse), selectinload(MaterialReturn.items)).filter(
        MaterialReturn.id == return_id,
        MaterialReturn.program == program_key,
    ).first()
    if row is None:
        raise HTTPException(status_code=404, detail="Material return not found")
    if row.status != "pending_warehouse":
        raise HTTPException(status_code=400, detail=f"Return cannot be rejected from status {row.status}")
    require_warehouse_access(request, db, row.warehouse_id, program_key)
    if is_single_ran(program_key):
        for item in row.items:
            if not return_condition_is_damaged(item.condition):
                continue
            serial_number, _display_remark = decode_sr_damage_remark(item.remark)
            if not serial_number:
                continue
            serial_row = lock_product_serial(db, program_key, serial_number)
            if serial_row is None:
                continue
            if serial_row.status == SR_DAMAGE_PENDING_NEW:
                db.delete(serial_row)
            elif serial_row.status == SR_DAMAGE_PENDING_ISSUED:
                serial_row.status = "with_technician"
    row.status = "rejected"
    row.received_by = request_actor(request)
    log_audit(db, "reject_material_return", "material_return", row.return_number, request_actor(request), data.model_dump())
    db.commit()
    db.refresh(row)
    return {"success": True, "return": material_return_to_dict(row)}


@app.post("/api/warehouse/material-requisitions/{requisition_id}/signature")
def sign_material_requisition(requisition_id: int, data: MaterialRequisitionSignatureIn, request: Request, db: Session = Depends(db_session)):
    program_key = normalize_program(data.program)
    row = db.query(MaterialRequisition).filter(MaterialRequisition.id == requisition_id, MaterialRequisition.program == program_key).first()
    if row is None:
        raise HTTPException(status_code=404, detail="Material requisition not found")
    actor = request_actor(request)
    if current_user(request).role.strip().lower() == "requester":
        if normalize_usage_key(row.created_by) != normalize_usage_key(actor) and current_user(request).role.strip().lower() != "admin":
            raise HTTPException(status_code=403, detail="You can only sign your own requisition")
        row.requester_name = actor
        row.requester_title = data.title or row.requester_title
        row.requester_date = data.date or row.requester_date
        row.requester_comment = data.comment
        row.requester_signature = data.signature
    else:
        require_roles(request, "Admin", "Approval", "Warehouse Manager")
        require_warehouse_access(request, db, row.warehouse_id, program_key)
        row.receiver_name = actor
        row.receiver_title = data.title or row.receiver_title
        row.receiver_date = data.date or row.receiver_date
        row.receiver_comment = data.comment
        row.receiver_signature = data.signature
    if row.status != "issued" and row.requester_signature and row.receiver_signature:
        row.status = "signed"
    log_audit(db, "sign_material_requisition", "material_requisition", row.order_number, actor, data.model_dump())
    db.commit()
    db.refresh(row)
    return {"success": True, "requisition": requisition_to_dict(row)}


@app.post("/api/warehouse/material-requisitions/{requisition_id}/approve")
def approve_material_requisition(requisition_id: int, data: MaterialRequisitionActionIn, request: Request, db: Session = Depends(db_session)):
    user = require_roles(request, "Admin", "Approval")
    program_key = normalize_program(data.program)
    row = (
        db.query(MaterialRequisition)
        .filter(MaterialRequisition.id == requisition_id, MaterialRequisition.program == program_key)
        .with_for_update()
        .first()
    )
    if row is None:
        raise HTTPException(status_code=404, detail="Material requisition not found")
    if row.status not in {"pending_approval", "draft", "rejected"}:
        raise HTTPException(status_code=400, detail=f"MR cannot be approved from status {row.status}")
    validate_reservable_stock(db, row.warehouse_id, row.items, program_key, exclude_requisition_id=row.id)
    actor = request_actor(request)
    # All Approval users share the approval queue. Record the person who
    # completed the action instead of relying on the draft's placeholder name.
    row.receiver_name = actor
    row.receiver_title = data.title or row.receiver_title
    row.receiver_date = local_today()
    row.receiver_comment = data.comment
    if data.signature:
        row.receiver_signature = data.signature
    row.status = "approved"
    log_audit(db, "approve_material_requisition", "material_requisition", row.order_number, actor or "approver", data.model_dump())
    db.commit()
    db.refresh(row)
    notify_mr_approved(row, db)
    return {"success": True, "requisition": requisition_to_dict(row)}


@app.post("/api/warehouse/material-requisitions/{requisition_id}/reject")
def reject_material_requisition(requisition_id: int, data: MaterialRequisitionActionIn, request: Request, db: Session = Depends(db_session)):
    user = require_roles(request, "Admin", "Approval")
    program_key = normalize_program(data.program)
    row = (
        db.query(MaterialRequisition)
        .filter(MaterialRequisition.id == requisition_id, MaterialRequisition.program == program_key)
        .with_for_update()
        .first()
    )
    if row is None:
        raise HTTPException(status_code=404, detail="Material requisition not found")
    if row.status not in {"pending_approval", "draft"}:
        raise HTTPException(status_code=400, detail=f"MR cannot be rejected from status {row.status}")
    actor = request_actor(request)
    row.receiver_name = actor
    row.receiver_title = data.title or row.receiver_title
    row.receiver_date = local_today()
    row.receiver_comment = data.comment
    row.status = "rejected"
    log_audit(db, "reject_material_requisition", "material_requisition", row.order_number, actor or "approver", data.model_dump())
    db.commit()
    db.refresh(row)
    notify_mr_rejected(row, db)
    return {"success": True, "requisition": requisition_to_dict(row)}


@app.post("/api/warehouse/material-requisitions/{requisition_id}/return-for-edit")
def return_material_requisition_for_edit(requisition_id: int, data: MaterialRequisitionActionIn, request: Request, db: Session = Depends(db_session)):
    user = require_roles(request, "Admin", "Approval", "Warehouse Manager")
    program_key = normalize_program(data.program)
    row = (
        db.query(MaterialRequisition)
        .filter(MaterialRequisition.id == requisition_id, MaterialRequisition.program == program_key)
        .with_for_update()
        .first()
    )
    if row is None:
        raise HTTPException(status_code=404, detail="Material requisition not found")
    role_key = normalize_usage_key(user.role)
    # Approval can return pending requests; warehouse managers can return
    # approved requests assigned to their warehouse.
    returning_from_approval = (
        role_key in {"approval", "approver", "admin"}
        and row.status == "pending_approval"
    )
    returning_from_warehouse = role_key in {"admin", "warehousemanager"} and row.status == "approved"
    if not returning_from_approval and not returning_from_warehouse:
        raise HTTPException(status_code=400, detail=f"MR cannot be returned for edit from status {row.status}")
    if not returning_from_approval:
        require_warehouse_access(request, db, row.warehouse_id, program_key)
    actor = request_actor(request)
    row.receiver_name = actor or row.receiver_name
    row.receiver_title = data.title or row.receiver_title
    row.receiver_date = local_today()
    row.receiver_comment = data.comment
    row.return_reason = data.comment
    row.status = "returned_for_edit"
    log_audit(db, "return_material_requisition_for_edit", "material_requisition", row.order_number, actor or "reviewer", data.model_dump())
    db.commit()
    db.refresh(row)
    notify_mr_returned_for_edit(row, db)
    return {"success": True, "requisition": requisition_to_dict(row)}


@app.post("/api/warehouse/material-requisitions/{requisition_id}/issue")
def issue_material_requisition(requisition_id: int, request: Request, data: MaterialRequisitionActionIn = MaterialRequisitionActionIn(), db: Session = Depends(db_session)):
    require_roles(request, "Admin", "Management", "Warehouse Manager")
    program_key = normalize_program(data.program)
    row = (
        db.query(MaterialRequisition)
        .filter(MaterialRequisition.id == requisition_id, MaterialRequisition.program == program_key)
        .with_for_update()
        .first()
    )
    if row is None:
        raise HTTPException(status_code=404, detail="Material requisition not found")
    require_warehouse_access(request, db, row.warehouse_id, program_key)
    issue_order = issue_material_requisition_row(db, row, request_actor(request))
    db.commit()
    db.refresh(row)
    notify_mr_issued(row, db)
    return {"success": True, "issue_order": issue_order, "requisition": requisition_to_dict(row)}


@app.post("/api/warehouse/material-requisitions/{requisition_id}/delete")
def delete_material_requisition(requisition_id: int, request: Request, data: MaterialRequisitionActionIn = MaterialRequisitionActionIn(), db: Session = Depends(db_session)):
    require_roles(request, "Admin")
    row = (
        db.query(MaterialRequisition)
        .options(selectinload(MaterialRequisition.items), joinedload(MaterialRequisition.warehouse))
        .filter(MaterialRequisition.id == requisition_id, MaterialRequisition.program == normalize_program(data.program))
        .with_for_update(of=MaterialRequisition)
        .first()
    )
    if row is None:
        raise HTTPException(status_code=404, detail="Material requisition not found")
    try:
        result = delete_material_requisition_row(db, row, request_actor(request))
        db.commit()
    except Exception:
        db.rollback()
        raise
    return {"success": True, **result}


@app.post("/api/warehouse/receive")
def receive_stock(data: ReceiveIn, request: Request, db: Session = Depends(db_session)):
    require_roles(request, "Admin", "Management", "Warehouse Manager")
    program_key = normalize_program(data.program)
    require_warehouse_access(request, db, data.warehouse_id, program_key)
    data.created_by = request_actor(request)
    if not data.items:
        raise HTTPException(status_code=400, detail="At least one item is required")

    order = ReceiveOrder(
        program=program_key,
        order_number=data.receipt_number.strip() or next_number(db, ReceiveOrder, "GRN"),
        supplier=data.supplier.strip(),
        receipt_date=data.receipt_date,
        invoice_number=data.invoice_number.strip(),
        warehouse_id=data.warehouse_id,
        created_by=data.created_by,
    )
    db.add(order)
    db.flush()

    for item in data.items:
        product = require_product(db, item.product_id, program_key)
        if data.supplier.strip():
            product.vendor = data.supplier.strip()
        validate_serial_count(product, item.quantity, item.serial_numbers)
        stock_balance(db, data.warehouse_id, item.product_id, program_key).quantity += item.quantity

        serials = item.serial_numbers if product.tracking_type == "serialized" else [""]
        for serial in serials:
            if serial:
                exists = (
                    db.query(ProductSerial)
                    .filter(ProductSerial.program == program_key, ProductSerial.serial_number == serial)
                    .first()
                )
                if exists:
                    raise HTTPException(status_code=400, detail=f"Serial already exists: {serial}")
                db.add(
                    ProductSerial(
                        program=program_key,
                        product_id=item.product_id,
                        serial_number=serial,
                        status="in_warehouse",
                        warehouse_id=data.warehouse_id,
                    )
                )
            db.add(ReceiveOrderItem(receive_order_id=order.id, product_id=item.product_id, quantity=1 if serial else item.quantity, serial_number=serial))
            db.add(
                StockMovement(
                    program=program_key,
                    movement_type="receive",
                    product_id=item.product_id,
                    warehouse_id=data.warehouse_id,
                    quantity=1 if serial else item.quantity,
                    serial_number=serial,
                    reference=order.order_number,
                    created_by=data.created_by,
                )
            )

    log_audit(db, "receive_stock", "receive_order", order.order_number, data.created_by, data.model_dump())
    try:
        db.commit()
    except Exception:
        db.rollback()
        raise
    return {"success": True, "order_number": order.order_number}


@app.get("/api/warehouse/receive-inventory/excel-template")
def download_sr_receive_excel_template(request: Request):
    if normalize_program(getattr(request.state, "program", "")) != SINGLE_RAN_PROGRAM:
        raise HTTPException(status_code=404, detail="Not found")
    require_roles(request, "Admin", "Management", "Warehouse Manager")
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "Materials"
    sheet.append(["SKU", "Part #", "Description", "Quantity", "Unit", "QR Code"])
    for column, width in {"A": 22, "B": 24, "C": 56, "D": 14, "E": 14, "F": 24}.items():
        sheet.column_dimensions[column].width = width
    sheet.freeze_panes = "A2"
    stream = io.BytesIO()
    workbook.save(stream)
    stream.seek(0)
    return StreamingResponse(
        stream,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": 'attachment; filename="sr-receive-inventory-template.xlsx"'},
    )


def receive_excel_file_from_form(form) -> tuple[str, bytes]:
    uploaded = form.get("items_file")
    if not uploaded or not getattr(uploaded, "filename", ""):
        raise HTTPException(status_code=400, detail="Choose an Excel file first")
    filename = os.path.basename(str(uploaded.filename).replace("\\", "/"))
    content = uploaded.file.read(MAX_INVOICE_FILE_BYTES + 1)
    if len(content) > MAX_INVOICE_FILE_BYTES:
        raise HTTPException(status_code=400, detail="Excel file must be 10 MB or smaller")
    return filename, content


def validate_sr_receive_excel_scope(items: list[dict], supplier: str, warehouse: Warehouse) -> None:
    for item in items:
        row_number = item["row_number"]
        row_vendor = item.get("excel_vendor", "").strip()
        row_warehouse = item.get("excel_warehouse", "").strip()
        if row_vendor and (not supplier or normalize_usage_key(row_vendor) != normalize_usage_key(supplier)):
            raise HTTPException(status_code=400, detail=f"Excel row {row_number} vendor does not match the Vendor field")
        if row_warehouse and normalize_usage_key(row_warehouse) != normalize_usage_key(warehouse.name):
            raise HTTPException(status_code=400, detail=f"Excel row {row_number} warehouse does not match the selected WH")


@app.post("/api/warehouse/receive-inventory/preview-excel")
async def preview_sr_receive_excel(request: Request, db: Session = Depends(db_session)):
    if normalize_program(getattr(request.state, "program", "")) != SINGLE_RAN_PROGRAM:
        raise HTTPException(status_code=404, detail="Not found")
    require_roles(request, "Admin", "Management", "Warehouse Manager")
    form = await request.form()
    try:
        warehouse_id = int(form.get("warehouse_id", ""))
    except (TypeError, ValueError) as exc:
        raise HTTPException(status_code=400, detail="Select a warehouse before previewing the Excel file") from exc
    warehouse = require_warehouse_access(request, db, warehouse_id, SINGLE_RAN_PROGRAM)
    filename, content = receive_excel_file_from_form(form)
    items = parse_sr_receive_workbook(content, filename)
    validate_sr_receive_excel_scope(items, str(form.get("supplier", "") or "").strip(), warehouse)
    safe_items = [{key: value for key, value in item.items() if not key.startswith("excel_")} for item in items]
    return {"success": True, "file_name": filename, "row_count": len(safe_items), "items": safe_items}


@app.post("/api/warehouse/receive-inventory/bulk")
async def receive_inventory_bulk(request: Request, db: Session = Depends(db_session)):
    if normalize_program(getattr(request.state, "program", "")) != SINGLE_RAN_PROGRAM:
        raise HTTPException(status_code=404, detail="Not found")
    require_roles(request, "Admin", "Management", "Warehouse Manager")
    form = await request.form()
    filename, content = receive_excel_file_from_form(form)
    parsed_items = parse_sr_receive_workbook(content, filename)
    raw = {
        "program": SINGLE_RAN_PROGRAM,
        "receipt_date": str(form.get("receipt_date", "") or "").strip(),
        "receipt_number": str(form.get("receipt_number", "") or "").strip(),
        "invoice_number": str(form.get("invoice_number", "") or "").strip(),
        "supplier": str(form.get("supplier", "") or "").strip(),
        "warehouse_id": form.get("warehouse_id", ""),
        "items": [{key: value for key, value in item.items() if not key.startswith("excel_") and key != "row_number"} for item in parsed_items],
        "created_by": request_actor(request),
    }
    try:
        data = InventoryReceiveBulkIn.model_validate(raw)
    except ValidationError as exc:
        raise HTTPException(status_code=422, detail=exc.errors()) from exc
    warehouse = require_warehouse_access(request, db, data.warehouse_id, SINGLE_RAN_PROGRAM)
    validate_sr_receive_excel_scope(parsed_items, data.supplier, warehouse)

    invoice_file_name = invoice_file_content_type = ""
    invoice_file_data = None
    invoice_upload = form.get("invoice_file")
    if invoice_upload and getattr(invoice_upload, "filename", ""):
        invoice_file_name = os.path.basename(str(invoice_upload.filename).replace("\\", "/"))
        invoice_extension = os.path.splitext(invoice_file_name)[1].lower()
        if invoice_extension not in INVOICE_FILE_EXTENSIONS:
            raise HTTPException(status_code=400, detail="Invoice must be a PDF, PNG, JPG, or JPEG file")
        invoice_file_name = re.sub(r"[^A-Za-z0-9._-]", "_", invoice_file_name)
        invoice_file_data = await invoice_upload.read(MAX_INVOICE_FILE_BYTES + 1)
        if not invoice_file_data or len(invoice_file_data) > MAX_INVOICE_FILE_BYTES:
            raise HTTPException(status_code=400, detail="Invoice file must be non-empty and 10 MB or smaller")
        invoice_file_content_type = INVOICE_CONTENT_TYPES[invoice_extension]

    order = ReceiveOrder(
        program=SINGLE_RAN_PROGRAM,
        order_number=data.receipt_number or next_number(db, ReceiveOrder, "SR-GRN"),
        supplier=data.supplier,
        receipt_date=data.receipt_date,
        invoice_number=data.invoice_number,
        invoice_file_name=invoice_file_name,
        invoice_file_content_type=invoice_file_content_type,
        invoice_file_data=invoice_file_data,
        warehouse_id=data.warehouse_id,
        created_by=data.created_by,
    )
    db.add(order)
    db.flush()
    received_items = []
    for index, item in enumerate(data.items):
        sku = item.sku.strip()
        name = material_display_name(item.name.strip(), sku)
        product = db.query(Product).filter(Product.program == SINGLE_RAN_PROGRAM, Product.sku == sku).first()
        if product is None and item.part_number.strip():
            matches = db.query(Product).filter(
                Product.program == SINGLE_RAN_PROGRAM,
                Product.part_number == item.part_number.strip(),
            )
            if data.supplier:
                matches = matches.filter(func.lower(Product.vendor) == data.supplier.lower())
            found = matches.limit(2).all()
            if len(found) > 1:
                raise HTTPException(status_code=400, detail=f"Excel row {parsed_items[index]['row_number']}: Part # matches multiple materials; include SKU")
            product = found[0] if found else None
        if product is not None and product.tracking_type == "serialized":
            raise HTTPException(status_code=400, detail=f"Excel row {parsed_items[index]['row_number']}: serialized materials must be received with their serial numbers")
        if product is None:
            product = Product(
                program=SINGLE_RAN_PROGRAM,
                sku=sku,
                part_number=product_part_number(sku, item.part_number),
                category=item.category.strip(),
                name=name,
                item_detail=name,
                vendor=data.supplier,
                qr_code=item.qr_code.strip(),
                unit=item.unit.strip() or "PCS",
                tracking_type="bulk",
                min_stock=0,
            )
            db.add(product)
            db.flush()
        else:
            product.part_number = product_part_number(sku, item.part_number or product.part_number)
            product.name = material_display_name(name, sku) or product.name
            product.item_detail = product.item_detail or name
            product.unit = item.unit.strip() or product.unit or "PCS"
            product.qr_code = item.qr_code.strip() or product.qr_code
            product.category = item.category.strip() or product.category
            if data.supplier:
                product.vendor = data.supplier

        stock_balance(db, data.warehouse_id, product.id, SINGLE_RAN_PROGRAM).quantity += item.quantity
        db.add(ReceiveOrderItem(receive_order_id=order.id, product_id=product.id, quantity=item.quantity, serial_number=""))
        db.add(StockMovement(
            program=SINGLE_RAN_PROGRAM,
            movement_type="receive",
            product_id=product.id,
            warehouse_id=data.warehouse_id,
            quantity=item.quantity,
            serial_number="",
            reference=order.order_number,
            created_by=data.created_by,
            note=f"Excel inventory receive: {filename}",
        ))
        received_items.append({"sku": product.sku, "name": product_display_name(product), "quantity": item.quantity, "unit": product.unit})

    log_audit(db, "receive_inventory_excel", "receive_order", order.order_number, data.created_by, {"file_name": filename, "row_count": len(received_items), "warehouse": warehouse.name})
    try:
        db.commit()
    except Exception as exc:
        db.rollback()
        raise HTTPException(status_code=400, detail="Receipt number already exists or bulk receive failed") from exc
    return {"success": True, "order_number": order.order_number, "row_count": len(received_items), "items": received_items}


@app.post("/api/warehouse/receive-inventory")
async def receive_inventory(request: Request, db: Session = Depends(db_session)):
    data, invoice_file_name, invoice_file_content_type, invoice_file_data = await inventory_receive_payload(request)
    require_roles(request, "Admin", "Management", "Warehouse Manager")
    program_key = normalize_program(data.program)
    require_warehouse_access(request, db, data.warehouse_id, program_key)
    data.created_by = request_actor(request)
    sku = data.sku.strip()
    name = material_display_name(data.name.strip(), sku)
    if not sku:
        raise HTTPException(status_code=400, detail="SKU is required")
    if not name:
        raise HTTPException(status_code=400, detail="Material name is required")

    product = db.query(Product).filter(Product.program == program_key, Product.sku == sku).first()
    if product is None:
        product = Product(
            program=program_key,
            sku=sku,
            part_number=product_part_number(sku, data.part_number),
            category=data.category.strip(),
            name=name,
            item_detail=name,
            vendor=data.supplier.strip(),
            qr_code=data.qr_code.strip(),
            unit=data.unit.strip() or "PCS",
            tracking_type="bulk",
            min_stock=0,
        )
        db.add(product)
        db.flush()
    else:
        product.part_number = product_part_number(sku, data.part_number or product.part_number)
        product.name = material_display_name(name, sku) or product.name
        product.item_detail = product.item_detail or name
        product.unit = data.unit.strip() or product.unit or "PCS"
        product.qr_code = data.qr_code.strip() or product.qr_code
        product.category = data.category.strip() or product.category
        if data.supplier.strip():
            product.vendor = data.supplier.strip()

    order = ReceiveOrder(
        program=program_key,
        order_number=data.receipt_number.strip() or next_number(db, ReceiveOrder, "GRN"),
        supplier=data.supplier.strip(),
        receipt_date=data.receipt_date,
        invoice_number=data.invoice_number.strip(),
        invoice_file_name=invoice_file_name,
        invoice_file_content_type=invoice_file_content_type,
        invoice_file_data=invoice_file_data,
        warehouse_id=data.warehouse_id,
        created_by=data.created_by,
    )
    db.add(order)
    db.flush()

    stock_balance(db, data.warehouse_id, product.id, program_key).quantity += data.quantity
    db.add(ReceiveOrderItem(receive_order_id=order.id, product_id=product.id, quantity=data.quantity, serial_number=""))
    db.add(
        StockMovement(
            program=program_key,
            movement_type="receive",
            product_id=product.id,
            warehouse_id=data.warehouse_id,
            quantity=data.quantity,
            serial_number="",
            reference=order.order_number,
            created_by=data.created_by,
            note=f"Inventory receive: {data.receipt_number.strip()}",
        )
    )
    log_audit(db, "receive_inventory", "receive_order", order.order_number, data.created_by, data.model_dump())
    try:
        db.commit()
    except Exception as exc:
        db.rollback()
        raise HTTPException(status_code=400, detail="Receipt number already exists or receive failed") from exc
    db.refresh(order)
    db.refresh(product)
    balance = stock_balance(db, data.warehouse_id, product.id, program_key)
    return {
        "success": True,
        "order_number": order.order_number,
        "product": product_to_dict(product),
        "receipt": receive_order_to_dict(order),
        "balance": balance.quantity,
    }


@app.post("/api/warehouse/receive-inventory/multi")
async def receive_inventory_multi(request: Request, db: Session = Depends(db_session)):
    require_roles(request, "Admin", "Management", "Warehouse Manager")
    form = await request.form()
    try:
        items = json.loads(str(form.get("items", "[]")))
        data = InventoryReceiveBulkIn.model_validate({
            "program": normalize_program(getattr(request.state, "program", form.get("program", DEFAULT_PROGRAM))),
            "receipt_date": str(form.get("receipt_date", "") or "").strip(),
            "receipt_number": str(form.get("receipt_number", "") or "").strip(),
            "invoice_number": str(form.get("invoice_number", "") or "").strip(),
            "supplier": str(form.get("supplier", "") or "").strip(),
            "warehouse_id": form.get("warehouse_id", ""),
            "items": items,
            "created_by": request_actor(request),
        })
    except (json.JSONDecodeError, ValidationError) as exc:
        detail = exc.errors() if isinstance(exc, ValidationError) else "Invalid material items"
        raise HTTPException(status_code=422, detail=detail) from exc

    program_key = normalize_program(data.program)
    warehouse = require_warehouse_access(request, db, data.warehouse_id, program_key)
    products_by_sku = {}
    for index, item in enumerate(data.items, start=1):
        sku = item.sku.strip()
        name = material_display_name(item.name.strip(), sku)
        if not sku or not name:
            raise HTTPException(status_code=400, detail=f"Material row {index} requires SKU and material name")
        key = normalize_usage_key(sku)
        product = products_by_sku.get(key)
        if key not in products_by_sku:
            product = db.query(Product).filter(Product.program == program_key, Product.sku == sku).first()
            products_by_sku[key] = product
        if product is not None and product.tracking_type == "serialized":
            raise HTTPException(status_code=400, detail=f"Material row {index}: serialized material must be received with serial numbers")

    invoice_file_name = invoice_file_content_type = ""
    invoice_file_data = None
    invoice_upload = form.get("invoice_file")
    if invoice_upload and getattr(invoice_upload, "filename", ""):
        invoice_file_name = os.path.basename(str(invoice_upload.filename).replace("\\", "/"))
        extension = os.path.splitext(invoice_file_name)[1].lower()
        if extension not in INVOICE_FILE_EXTENSIONS:
            raise HTTPException(status_code=400, detail="Invoice must be a PDF, PNG, JPG, or JPEG file")
        invoice_file_name = re.sub(r"[^A-Za-z0-9._-]", "_", invoice_file_name)
        invoice_file_data = await invoice_upload.read(MAX_INVOICE_FILE_BYTES + 1)
        if not invoice_file_data or len(invoice_file_data) > MAX_INVOICE_FILE_BYTES:
            raise HTTPException(status_code=400, detail="Invoice file must be non-empty and 10 MB or smaller")
        invoice_file_content_type = INVOICE_CONTENT_TYPES[extension]

    order = ReceiveOrder(
        program=program_key,
        order_number=data.receipt_number or next_number(db, ReceiveOrder, "SR-GRN" if program_key == SINGLE_RAN_PROGRAM else "GRN"),
        supplier=data.supplier,
        receipt_date=data.receipt_date,
        invoice_number=data.invoice_number,
        invoice_file_name=invoice_file_name,
        invoice_file_content_type=invoice_file_content_type,
        invoice_file_data=invoice_file_data,
        warehouse_id=data.warehouse_id,
        created_by=data.created_by,
    )
    db.add(order)
    db.flush()
    received_items = []
    for item in data.items:
        sku = item.sku.strip()
        key = normalize_usage_key(sku)
        name = material_display_name(item.name.strip(), sku)
        product = products_by_sku.get(key)
        if product is None:
            product = Product(
                program=program_key,
                sku=sku,
                part_number=product_part_number(sku, item.part_number),
                category=item.category.strip(),
                name=name,
                item_detail=name,
                vendor=data.supplier,
                qr_code=item.qr_code.strip(),
                unit=item.unit.strip() or "PCS",
                tracking_type="bulk",
                min_stock=0,
            )
            db.add(product)
            db.flush()
            products_by_sku[key] = product
        else:
            product.part_number = product_part_number(sku, item.part_number or product.part_number)
            product.name = material_display_name(name, sku) or product.name
            product.item_detail = product.item_detail or name
            product.unit = item.unit.strip() or product.unit or "PCS"
            product.qr_code = item.qr_code.strip() or product.qr_code
            product.category = item.category.strip() or product.category
            if data.supplier:
                product.vendor = data.supplier

        stock_balance(db, data.warehouse_id, product.id, program_key).quantity += item.quantity
        db.add(ReceiveOrderItem(receive_order_id=order.id, product_id=product.id, quantity=item.quantity, serial_number=""))
        db.add(StockMovement(
            program=program_key,
            movement_type="receive",
            product_id=product.id,
            warehouse_id=data.warehouse_id,
            quantity=item.quantity,
            serial_number="",
            reference=order.order_number,
            created_by=data.created_by,
            note="Multi-item inventory receive",
        ))
        received_items.append({"sku": product.sku, "name": product_display_name(product), "quantity": item.quantity, "unit": product.unit})

    log_audit(db, "receive_inventory_multi", "receive_order", order.order_number, data.created_by, {"row_count": len(received_items), "warehouse": warehouse.name})
    try:
        db.commit()
    except Exception as exc:
        db.rollback()
        raise HTTPException(status_code=400, detail="Receipt number already exists or multi-item receive failed") from exc
    return {"success": True, "order_number": order.order_number, "row_count": len(received_items), "items": received_items}


@app.post("/api/warehouse/adjust-inventory")
def adjust_inventory(data: InventoryAdjustmentIn, request: Request, db: Session = Depends(db_session)):
    require_roles(request, "Admin", "Management", "Warehouse Manager")
    program_key = normalize_program(data.program)
    require_warehouse_access(request, db, data.warehouse_id, program_key)
    data.created_by = request_actor(request)
    product = db.query(Product).filter(Product.program == program_key, Product.sku == data.sku.strip()).first()
    if product is None:
        raise HTTPException(status_code=404, detail="SKU not found")

    balance = stock_balance(db, data.warehouse_id, product.id, program_key)
    old_quantity = balance.quantity or 0
    delta = data.quantity - old_quantity
    balance.quantity = data.quantity

    if delta:
        db.add(
            StockMovement(
                program=program_key,
                movement_type="adjustment",
                product_id=product.id,
                warehouse_id=data.warehouse_id,
                quantity=delta,
                serial_number="",
                reference=f"ADJ-{local_today()}",
                created_by=data.created_by,
                note=data.note.strip() or f"Stock adjusted from {old_quantity} to {data.quantity}",
            )
        )
    log_audit(
        db,
        "adjust_inventory",
        "stock_balance",
        f"{data.warehouse_id}:{product.id}",
        data.created_by,
        {"sku": product.sku, "old_quantity": old_quantity, "new_quantity": data.quantity, "delta": delta, "note": data.note},
    )
    db.commit()
    return {
        "success": True,
        "sku": product.sku,
        "product": product_display_name(product),
        "old_quantity": old_quantity,
        "new_quantity": data.quantity,
        "delta": delta,
    }


@app.post("/api/warehouse/issue")
def issue_to_technician(data: IssueIn, request: Request, db: Session = Depends(db_session)):
    require_roles(request, "Admin", "Management", "Warehouse Manager")
    program_key = normalize_program(data.program)
    require_warehouse_access(request, db, data.warehouse_id, program_key)
    data.created_by = request_actor(request)
    require_technician(db, data.technician_id, program_key)
    if not data.items:
        raise HTTPException(status_code=400, detail="At least one item is required")

    order = IssueOrder(
        program=program_key,
        order_number=next_number(db, IssueOrder, "ISS"),
        warehouse_id=data.warehouse_id,
        technician_id=data.technician_id,
        created_by=data.created_by,
    )
    db.add(order)
    db.flush()

    for item in data.items:
        product = require_product(db, item.product_id, program_key)
        validate_serial_count(product, item.quantity, item.serial_numbers)
        balance = stock_balance(db, data.warehouse_id, item.product_id, program_key)
        if balance.quantity < item.quantity:
            warehouse = db.get(Warehouse, data.warehouse_id)
            warehouse_name = warehouse.name if warehouse else str(data.warehouse_id)
            material_name = product_display_name(product) or product.sku or f"product {product.id}"
            raise HTTPException(
                status_code=400,
                detail=(
                    f"Insufficient stock for {material_name} in {warehouse_name}. "
                    f"Requested {item.quantity}, available {balance.quantity}."
                ),
            )
        balance.quantity -= item.quantity
        technician_balance(db, data.technician_id, item.product_id, program_key).quantity += item.quantity

        serials = item.serial_numbers if product.tracking_type == "serialized" else [""]
        for serial in serials:
            if serial:
                serial_row = (
                    db.query(ProductSerial)
                    .filter(
                        ProductSerial.product_id == item.product_id,
                        ProductSerial.program == program_key,
                        ProductSerial.serial_number == serial,
                        ProductSerial.status == "in_warehouse",
                        ProductSerial.warehouse_id == data.warehouse_id,
                    )
                    .first()
                )
                if serial_row is None:
                    raise HTTPException(status_code=400, detail=f"Serial not available in warehouse: {serial}")
                serial_row.status = "with_technician"
                serial_row.warehouse_id = None
                serial_row.technician_id = data.technician_id

            db.add(IssueOrderItem(issue_order_id=order.id, product_id=item.product_id, quantity=1 if serial else item.quantity, serial_number=serial))
            db.add(
                StockMovement(
                    program=program_key,
                    movement_type="issue_to_technician",
                    product_id=item.product_id,
                    warehouse_id=data.warehouse_id,
                    technician_id=data.technician_id,
                    quantity=-(1 if serial else item.quantity),
                    serial_number=serial,
                    reference=order.order_number,
                    created_by=data.created_by,
                )
            )

    log_audit(db, "issue_to_technician", "issue_order", order.order_number, data.created_by, data.model_dump())
    try:
        db.commit()
    except Exception:
        db.rollback()
        raise
    return {"success": True, "order_number": order.order_number}
