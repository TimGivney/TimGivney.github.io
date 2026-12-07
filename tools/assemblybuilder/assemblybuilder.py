#!/usr/bin/env python3
"""PartsBender Assembly Builder — a local BOM purchasing and costing tool."""
from __future__ import annotations

import argparse
import base64
import csv
from collections import Counter, defaultdict
from email.parser import BytesParser
from email.policy import HTTP
import hashlib
import io
import json
import math
import os
import re
import shutil
import socket
import sqlite3
import sys
import tempfile
import threading
import uuid
import webbrowser
import zipfile
from datetime import date, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse

import openpyxl
from openpyxl.comments import Comment
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter
from openpyxl.worksheet.datavalidation import DataValidation


PORT = int(os.environ.get("ASSEMBLYBUILDER_PORT", "8766"))
MAX_UPLOAD = 200 * 2**20
BASE = Path(sys.executable).resolve().parent if getattr(sys, "frozen", False) else Path(__file__).resolve().parent
RES = Path(getattr(sys, "_MEIPASS", BASE))
LOGO = RES / "logo.png"
if not LOGO.exists():
    LOGO = BASE.parent / "partsfinder" / "logo.png"
CONFIG_PATH = BASE / "AssemblyBuilder.config.json"
DEFAULT_DATA_NAME = "AssemblyBuilder_data" if getattr(sys, "frozen", False) and sys.platform != "win32" \
    else "AssemblyBuilder"


def _configured_data_dir() -> str:
    try:
        value = json.loads(CONFIG_PATH.read_text(encoding="utf-8")).get("data_dir")
        return str(value or "").strip()
    except (OSError, ValueError, AttributeError):
        return ""


DATA = Path(os.environ.get("ASSEMBLYBUILDER_DATA_DIR") or _configured_data_dir() or
            str(BASE / DEFAULT_DATA_NAME)).expanduser()
DB_PATH = DATA / "assemblies.db"
RAW = DATA / "raw"
FILES = DATA / "files"
EXPORTS = DATA / "exports"
IMAGES = DATA / "images"
IMAGES_IN = DATA / "images_in"
DRAWINGS_IN = DATA / "drawings_in"
PREVIEWS: dict[str, dict] = {}
DWG_PREVIEWS: dict[str, dict] = {}
_DB_INIT_LOCK = threading.RLock()
_INITIALIZED_DBS: set[str] = set()


def configure_data_dir(path: str | Path) -> None:
    """Set a data folder explicitly (used by tests and portable deployments)."""
    global DATA, DB_PATH, RAW, FILES, EXPORTS, IMAGES, IMAGES_IN, DRAWINGS_IN
    DATA = Path(path)
    DB_PATH = DATA / "assemblies.db"
    RAW = DATA / "raw"
    FILES = DATA / "files"
    EXPORTS = DATA / "exports"
    IMAGES = DATA / "images"
    IMAGES_IN = DATA / "images_in"
    DRAWINGS_IN = DATA / "drawings_in"


SCHEMA = """
CREATE TABLE IF NOT EXISTS parts (
 key TEXT PRIMARY KEY, part_number TEXT, g_number TEXT, description TEXT, material TEXT,
 classification TEXT, supplier TEXT, supplier_type TEXT, hs_code TEXT, weight_kg REAL,
 suggested_code TEXT, notes TEXT, updated TEXT, exw_cny REAL, tool_cny REAL, tool_usd_override REAL,
 tool_unit_usd_override REAL, markup_cny_override REAL, exw_usd_override REAL, freight_usd_override REAL, moq REAL,
 labour_hours REAL, packaging_usd REAL, duty_exempt INTEGER DEFAULT 0, web_rrp_aud REAL,
 catalogue_rrp_aud REAL,
 po_value_usd_override REAL, landed_usd_override REAL, landed_checkpoint_usd_override REAL,
 cost_notes TEXT, local_supply INTEGER DEFAULT 0, origin TEXT DEFAULT 'CN',
 origin_currency TEXT DEFAULT '', origin_cost REAL);
CREATE TABLE IF NOT EXISTS part_costs (
 id INTEGER PRIMARY KEY, part_key TEXT, unit_cost REAL, currency TEXT, supplier TEXT,
 moq REAL, date TEXT, source TEXT, note TEXT, quote_date_raw TEXT);
CREATE TABLE IF NOT EXISTS assemblies (
 code TEXT PRIMARY KEY, name TEXT, type TEXT NOT NULL DEFAULT 'ASSEMBLY', revision TEXT,
 drawing_ref TEXT, notes TEXT, labour_hours REAL DEFAULT 0, labour_rate REAL DEFAULT 0,
 labour_currency TEXT DEFAULT 'AUD', active INTEGER DEFAULT 1, labour_cny REAL,
 packaging_usd REAL, weight_kg REAL, hs_code TEXT, web_rrp_aud REAL, catalogue_rrp_aud REAL,
 reference_landed_usd REAL,
 exw_cny REAL, po_value_usd_override REAL, landed_checkpoint_usd_override REAL,
 duty_exempt INTEGER DEFAULT 0,
 local_supply INTEGER DEFAULT 0, origin TEXT DEFAULT 'CN', origin_currency TEXT DEFAULT '',
 origin_cost REAL, paint_hours REAL DEFAULT 0, paint_rate_cny REAL DEFAULT 0,
 paint_material_cny REAL DEFAULT 0, paint_tools_cny REAL DEFAULT 0);
CREATE TABLE IF NOT EXISTS assembly_other_costs (
 id INTEGER PRIMARY KEY, assembly_code TEXT, name TEXT, amount REAL, currency TEXT DEFAULT 'AUD');
CREATE TABLE IF NOT EXISTS bom_lines (
 id INTEGER PRIMARY KEY, assembly_code TEXT, item TEXT, qty REAL, part_key TEXT,
 part_number_raw TEXT, description TEXT, material TEXT, section TEXT DEFAULT 'BUILD',
 notes TEXT, sort INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS bom_revisions (
 id INTEGER PRIMARY KEY, assembly_code TEXT, revision TEXT, ts TEXT, summary TEXT, snapshot_json TEXT);
CREATE TABLE IF NOT EXISTS edits (
 id INTEGER PRIMARY KEY, ts TEXT, tbl TEXT, row_id TEXT, field TEXT, old TEXT, new TEXT,
 undone INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS files (
 id INTEGER PRIMARY KEY, assembly_code TEXT, kind TEXT, filename TEXT, stored_path TEXT,
 revision TEXT, uploaded TEXT, sha256 TEXT);
CREATE TABLE IF NOT EXISTS flags (
 id INTEGER PRIMARY KEY, assembly_code TEXT, item TEXT, issue TEXT, resolved INTEGER DEFAULT 0,
 resolved_note TEXT);
CREATE TABLE IF NOT EXISTS orders (
 id INTEGER PRIMARY KEY, ref TEXT, created TEXT, lines_json TEXT, notes TEXT);
CREATE TABLE IF NOT EXISTS fx (currency TEXT PRIMARY KEY, rate_to_aud REAL DEFAULT 0, date TEXT);
CREATE TABLE IF NOT EXISTS destinations (
 id INTEGER PRIMARY KEY, name TEXT, currency TEXT DEFAULT 'AUD', freight_per_unit REAL DEFAULT 0,
 freight_per_shipment REAL DEFAULT 0, insurance_pct REAL DEFAULT 0, customs_basis TEXT DEFAULT 'FOB',
 duty_pct REAL DEFAULT 0, fees_per_shipment REAL DEFAULT 0, local_delivery_per_unit REAL DEFAULT 0,
 gst_vat_pct REAL DEFAULT 0, gst_recoverable INTEGER DEFAULT 0, contingency_pct REAL DEFAULT 0,
 fx_buffer_pct REAL DEFAULT 0, target_margin_pct REAL DEFAULT 0);
CREATE TABLE IF NOT EXISTS assembly_dest (
 assembly_code TEXT, dest_id INTEGER, duty_pct_override REAL, hs_code TEXT, current_sell_price REAL,
 PRIMARY KEY (assembly_code, dest_id));
CREATE TABLE IF NOT EXISTS check_ignores (
 code TEXT NOT NULL, item TEXT NOT NULL, "check" TEXT NOT NULL, message TEXT NOT NULL,
 note TEXT, ts TEXT, PRIMARY KEY(code,item,"check",message));
CREATE TABLE IF NOT EXISTS issues (
 id INTEGER PRIMARY KEY, ts TEXT, ref TEXT, recipient TEXT, assembly_code TEXT, revision TEXT,
 drawing_rev TEXT, pack_rev TEXT, bom_hash TEXT, drawing_file_id INTEGER, drawing_sha256 TEXT,
 pack_file_id INTEGER, pack_sha256 TEXT);
CREATE TABLE IF NOT EXISTS dwg_tables (
 file_id INTEGER, page INTEGER, x0 REAL, y0 REAL, x1 REAL, y1 REAL,
 header_rows INTEGER, columns_json TEXT, revhist_json TEXT, PRIMARY KEY(file_id,page));
CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS cost_settings (key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS destination_overrides (
 destination TEXT NOT NULL, key TEXT NOT NULL, value TEXT, PRIMARY KEY(destination,key));
CREATE TABLE IF NOT EXISTS hs_duty (
 destination TEXT NOT NULL, hs_code TEXT NOT NULL, duty_pct REAL NOT NULL,
 PRIMARY KEY(destination,hs_code));
CREATE TABLE IF NOT EXISTS product_dest_duty (
 product_code TEXT NOT NULL, destination TEXT NOT NULL, duty_pct REAL NOT NULL,
 PRIMARY KEY(product_code,destination));
CREATE TABLE IF NOT EXISTS fx_usd (
 currency TEXT PRIMARY KEY, usd_per_unit REAL, updated TEXT);
CREATE TABLE IF NOT EXISTS cost_flows (
 id INTEGER PRIMARY KEY, scope TEXT NOT NULL, destination TEXT NOT NULL,
 blocks_json TEXT NOT NULL, updated TEXT, UNIQUE(scope,destination));
CREATE TABLE IF NOT EXISTS cost_override_choices (
 product_scope TEXT NOT NULL, product_code TEXT NOT NULL, checkpoint TEXT NOT NULL,
 use_calculated INTEGER NOT NULL DEFAULT 0, PRIMARY KEY(product_scope,product_code,checkpoint));
CREATE TABLE IF NOT EXISTS images (
 code TEXT PRIMARY KEY, filename TEXT NOT NULL, sha256 TEXT NOT NULL, source TEXT, ts TEXT, mtime REAL);
CREATE TABLE IF NOT EXISTS folder_scan (
 path TEXT PRIMARY KEY, size INTEGER, mtime REAL, sha256 TEXT, result TEXT, scanned TEXT);
CREATE TABLE IF NOT EXISTS folder_mappings (
 stem TEXT PRIMARY KEY, assembly_code TEXT NOT NULL);
"""


def db(path: str | Path | None = None) -> sqlite3.Connection:
    target = Path(path) if path else DB_PATH
    folder = target.parent
    folder.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(target, timeout=10)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA busy_timeout=10000")
    key = str(target.resolve())
    try:
        if key not in _INITIALIZED_DBS:
            with _DB_INIT_LOCK:
                if key not in _INITIALIZED_DBS:
                    con.execute("PRAGMA journal_mode=WAL")
                    con.executescript(SCHEMA)
                    additions = {
                        "parts": {"suggested_code": "TEXT", "updated": "TEXT", "exw_cny": "REAL",
                                  "tool_cny": "REAL", "tool_usd_override": "REAL",
                                  "tool_unit_usd_override": "REAL", "markup_cny_override": "REAL",
                                  "exw_usd_override": "REAL", "freight_usd_override": "REAL",
                                  "moq": "REAL", "labour_hours": "REAL",
                                  "packaging_usd": "REAL", "duty_exempt": "INTEGER DEFAULT 0",
                                  "web_rrp_aud": "REAL", "catalogue_rrp_aud": "REAL",
                                  "po_value_usd_override": "REAL",
                                  "landed_usd_override": "REAL", "landed_checkpoint_usd_override": "REAL",
                                  "cost_notes": "TEXT", "local_supply": "INTEGER DEFAULT 0",
                                  "origin": "TEXT DEFAULT 'CN'", "origin_currency": "TEXT DEFAULT ''",
                                  "origin_cost": "REAL"},
                        "part_costs": {"quote_date_raw": "TEXT"},
                        "assemblies": {"labour_hours": "REAL DEFAULT 0", "labour_rate": "REAL DEFAULT 0",
                                       "labour_currency": "TEXT DEFAULT 'AUD'", "active": "INTEGER DEFAULT 1",
                                       "labour_cny": "REAL", "packaging_usd": "REAL", "weight_kg": "REAL",
                                       "hs_code": "TEXT", "web_rrp_aud": "REAL", "catalogue_rrp_aud": "REAL",
                                       "reference_landed_usd": "REAL",
                                       "exw_cny": "REAL", "po_value_usd_override": "REAL",
                                       "landed_checkpoint_usd_override": "REAL", "duty_exempt": "INTEGER DEFAULT 0",
                                       "local_supply": "INTEGER DEFAULT 0",
                                       "origin": "TEXT DEFAULT 'CN'", "origin_currency": "TEXT DEFAULT ''",
                                       "origin_cost": "REAL", "paint_hours": "REAL DEFAULT 0",
                                       "paint_rate_cny": "REAL DEFAULT 0", "paint_material_cny": "REAL DEFAULT 0",
                                       "paint_tools_cny": "REAL DEFAULT 0"},
                        "bom_lines": {"section": "TEXT DEFAULT 'BUILD'", "notes": "TEXT", "sort": "INTEGER DEFAULT 0"},
                        "destinations": {"fx_buffer_pct": "REAL DEFAULT 0", "target_margin_pct": "REAL DEFAULT 0"},
                        "issues": {"drawing_file_id": "INTEGER", "drawing_sha256": "TEXT",
                                   "pack_file_id": "INTEGER", "pack_sha256": "TEXT"},
                        "images": {"mtime": "REAL"},
                    }
                    for table, columns in additions.items():
                        present = {row[1] for row in con.execute(f"PRAGMA table_info({table})")}
                        for column, declaration in columns.items():
                            if column not in present:
                                con.execute(f"ALTER TABLE {table} ADD COLUMN {column} {declaration}")
                    con.executescript("""CREATE INDEX IF NOT EXISTS ix_bom_assembly ON bom_lines(assembly_code,sort,id);
                                         CREATE INDEX IF NOT EXISTS ix_bom_part ON bom_lines(part_key);
                                         CREATE INDEX IF NOT EXISTS ix_cost_part ON part_costs(part_key);
                                         CREATE INDEX IF NOT EXISTS ix_flag_assembly ON flags(assembly_code,resolved);
                                         CREATE INDEX IF NOT EXISTS ix_issue_assembly_ts ON issues(assembly_code,ts);
                                         CREATE INDEX IF NOT EXISTS ix_check_ignores_code ON check_ignores(code);""")
                    con.execute("INSERT OR IGNORE INTO fx(currency, rate_to_aud, date) VALUES('AUD', 1, '')")
                    if con.execute("SELECT COUNT(*) FROM destinations").fetchone()[0] == 0:
                        for name, basis in (("Australia", "FOB"), ("Europe", "CIF"), ("USA", "FOB")):
                            con.execute("INSERT INTO destinations(name, currency, customs_basis) VALUES(?, 'AUD', ?)",
                                        (name, basis))
                    seed_cost_defaults(con)
                    con.commit()
                    _INITIALIZED_DBS.add(key)
        with _DB_INIT_LOCK:
            changed_dates = False
            for row in con.execute("""SELECT id,date,quote_date_raw FROM part_costs
                                      WHERE quote_date_raw IS NULL OR date NOT GLOB '????-??-??'"""):
                raw = row["quote_date_raw"] or row["date"]
                normalized = parse_date(row["date"]) or parse_date(raw)
                if normalized and (normalized != row["date"] or row["quote_date_raw"] != raw):
                    con.execute("UPDATE part_costs SET quote_date_raw=?,date=? WHERE id=?",
                                (raw, normalized, row["id"]))
                    changed_dates = True
            if changed_dates:
                con.commit()
        return con
    except Exception:
        con.close()
        raise


def now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def parse_date(value) -> str:
    if isinstance(value, datetime):
        return value.date().isoformat()
    if isinstance(value, date):
        return value.isoformat()
    raw = clean(value)
    if not raw:
        return ""
    try:
        return datetime.fromisoformat(raw.replace("Z", "+00:00")).date().isoformat()
    except ValueError:
        pass
    for pattern in ("%d/%m/%Y", "%d-%m-%Y", "%Y/%m/%d", "%Y-%m", "%b %Y", "%B %Y"):
        try:
            parsed = datetime.strptime(raw, pattern)
            return (parsed.replace(day=1) if pattern in ("%Y-%m", "%b %Y", "%B %Y")
                    else parsed).date().isoformat()
        except ValueError:
            continue
    return ""


def safe_cell(value):
    if isinstance(value, str) and value.strip(" -") and value[:1] in ("=", "+", "-", "@", "\t", "\r"):
        return "'" + value
    return value


def sanitize_workbook(wb) -> None:
    for sheet in wb.worksheets:
        for row in sheet.iter_rows():
            for cell in row:
                cell.value = safe_cell(cell.value)


def insert_part_cost(con: sqlite3.Connection, part_key_value: str, unit_cost: float, currency: str,
                     supplier: str, moq, quote_date, source: str, note: str = "") -> sqlite3.Cursor:
    raw = clean(quote_date)
    return con.execute("INSERT INTO part_costs(part_key,unit_cost,currency,supplier,moq,date,source,note,quote_date_raw) "
                       "VALUES(?,?,?,?,?,?,?,?,?)",
                       (part_key_value, unit_cost, currency, supplier, moq, parse_date(quote_date), source, note, raw))


def price_exists(con: sqlite3.Connection, price: dict) -> bool:
    return con.execute("""SELECT 1 FROM part_costs WHERE part_key=? AND unit_cost IS ?
                          AND upper(COALESCE(currency,'AUD'))=? AND COALESCE(supplier,'')=?
                          AND COALESCE(date,'')=? LIMIT 1""",
                       (price["part_key"], price["unit_cost"], clean(price.get("currency")).upper() or "AUD",
                        clean(price.get("supplier")),
                        parse_date(price.get("quote_date_raw", price.get("date"))))).fetchone() is not None


def clean(value) -> str:
    if value is None:
        return ""
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    return str(value).strip()


def number(value, default: float | None = None) -> float | None:
    if value in (None, ""):
        return default
    if isinstance(value, bool):
        return default
    if isinstance(value, (int, float)):
        return float(value)
    text = re.sub(r"[^\d.\-]", "", str(value))
    try:
        return float(text)
    except ValueError:
        return default


def normalize_description(value: str) -> str:
    text = clean(value).upper().replace("″", '"').replace("“", '"').replace("”", '"')
    text = text.replace("''", '"')
    return re.sub(r"\s+", " ", text).strip()


def part_key(part_number: str, description: str) -> str:
    number_text = clean(part_number)
    if number_text.upper() not in ("", "-", "----", "HARDWARE"):
        return number_text.upper()
    return "HW:" + normalize_description(description)


def dict_rows(cursor) -> list[dict]:
    return [dict(row) for row in cursor.fetchall()]


def record_edit(con: sqlite3.Connection, table: str, row_id, field: str, old, new) -> None:
    con.execute("INSERT INTO edits(ts,tbl,row_id,field,old,new) VALUES(?,?,?,?,?,?)",
                (now(), table, str(row_id), field, None if old is None else str(old),
                 None if new is None else str(new)))


def record_snapshot_edit(con: sqlite3.Connection, table: str, row_id, field: str, old, after) -> None:
    record_edit(con, table, row_id, field, old, json.dumps(dict(after), ensure_ascii=False))


def latest_cost(con: sqlite3.Connection, key: str):
    return con.execute("SELECT * FROM part_costs WHERE part_key=? ORDER BY COALESCE(date,'' ) DESC,id DESC LIMIT 1",
                       (key,)).fetchone()


def cost_aud(con: sqlite3.Connection, amount: float | None, currency: str | None) -> float | None:
    if amount is None:
        return None
    row = con.execute("SELECT rate_to_aud FROM fx WHERE currency=?", ((currency or "AUD").upper(),)).fetchone()
    if not row or ((currency or "AUD").upper() != "AUD" and not float(row[0] or 0)):
        return None
    return float(amount) * float(row[0])


def assembly_snapshot(con: sqlite3.Connection, code: str) -> dict:
    assembly = con.execute("SELECT * FROM assemblies WHERE code=?", (code,)).fetchone()
    if not assembly:
        return {}
    return {"assembly": dict(assembly),
            "bom": dict_rows(con.execute("SELECT item,qty,part_key,part_number_raw,description,material,section,notes,sort "
                                         "FROM bom_lines WHERE assembly_code=? ORDER BY sort,id", (code,))),
            "other_costs": dict_rows(con.execute("SELECT name,amount,currency FROM assembly_other_costs "
                                                  "WHERE assembly_code=? ORDER BY id", (code,)))}


def write_snapshot(con: sqlite3.Connection, code: str, revision: str | None = None,
                   summary: str = "Workbook import") -> None:
    assembly = con.execute("SELECT revision FROM assemblies WHERE code=?", (code,)).fetchone()
    if not assembly:
        return
    rev = revision if revision is not None else assembly["revision"]
    con.execute("INSERT INTO bom_revisions(assembly_code,revision,ts,summary,snapshot_json) VALUES(?,?,?,?,?)",
                (code, rev, now(), summary, json.dumps(assembly_snapshot(con, code), ensure_ascii=False)))


def explode_bom(con: sqlite3.Connection, assembly_code: str, multiplier: float = 1,
                stack: tuple[str, ...] = ()) -> list[dict]:
    if assembly_code in stack:
        chain = " → ".join((*stack, assembly_code))
        raise ValueError(f"Sub-assembly cycle detected: {chain}")
    rows = con.execute("SELECT * FROM bom_lines WHERE assembly_code=? ORDER BY sort,id", (assembly_code,)).fetchall()
    out = []
    for row in rows:
        qty = float(row["qty"] or 0) * multiplier
        child = row["part_key"]
        if child and con.execute("SELECT 1 FROM assemblies WHERE code=?", (child,)).fetchone():
            out.extend(explode_bom(con, child, qty, (*stack, assembly_code)))
        else:
            part = con.execute("SELECT * FROM parts WHERE key=?", (child,)).fetchone() if child else None
            cost = latest_cost(con, child) if child else None
            out.append({**dict(row), "qty": qty, "assembly_code": assembly_code,
                        "part_number": (part["part_number"] if part else None) or row["part_number_raw"],
                        "g_number": part["g_number"] if part else None,
                        "description": (part["description"] if part else None) or row["description"],
                        "material": (part["material"] if part else None) or row["material"],
                        "supplier": part["supplier"] if part else None,
                        "classification": part["classification"] if part else None,
                        "unit_cost": cost["unit_cost"] if cost else None,
                        "currency": cost["currency"] if cost else None,
                        "section": row["section"] or "BUILD"})
    return out


def hardware_qty(qty: float, key: str, classification: str | None = None, overage_pct: float = 0) -> int | float:
    applies = (key or "").upper().startswith(("HW:", "HW-")) or (classification or "").upper() == "HW"
    value = qty * (1 + overage_pct / 100) if applies else qty
    return math.ceil(value) if applies else value


def landed_cost(*, exploded_lines: list[dict], fx: dict[str, float], fx_buffer_pct: float,
                labour_hours: float, labour_rate: float, labour_currency: str,
                other_costs: list[dict], destination: dict, units: float,
                duty_pct_override: float | None = None, current_sell_price: float | None = None) -> dict:
    """Return an exact landed-cost build-up in AUD, plus the destination currency amount."""
    def conv(amount: float, currency: str) -> float:
        rate = float(fx.get((currency or "AUD").upper(), 0) or 0)
        return float(amount or 0) * rate * (1 + fx_buffer_pct / 100 if (currency or "AUD").upper() != "AUD" else 1)

    material = 0.0
    missing = []
    for line in exploded_lines:
        cost = line.get("unit_cost")
        currency = (line.get("currency") or "AUD").upper()
        if cost is None:
            missing.append({**line, "missing_reason": "no price"})
            continue
        if currency not in fx or (currency != "AUD" and not float(fx.get(currency) or 0)):
            missing.append({**line, "missing_reason": f"no FX rate for {currency}"})
            continue
        material += float(line.get("qty") or 0) * conv(float(cost), currency)
    labour = conv(float(labour_hours or 0) * float(labour_rate or 0), labour_currency or "AUD")
    other = sum(conv(float(row.get("amount") or 0), row.get("currency") or "AUD") for row in other_costs)
    exw = material + labour + other
    units = max(float(units or 1), 1)
    freight = float(destination.get("freight_per_unit") or 0) + float(destination.get("freight_per_shipment") or 0) / units
    insurance = float(destination.get("insurance_pct") or 0) / 100 * (exw + freight)
    basis = (destination.get("customs_basis") or "FOB").upper()
    customs_value = exw if basis == "FOB" else exw + freight + insurance
    duty_pct = duty_pct_override if duty_pct_override is not None else float(destination.get("duty_pct") or 0)
    duty = duty_pct / 100 * customs_value
    fees = float(destination.get("fees_per_shipment") or 0) / units
    local = float(destination.get("local_delivery_per_unit") or 0)
    gst_vat = float(destination.get("gst_vat_pct") or 0) / 100 * (exw + freight + insurance + duty)
    subtotal = exw + freight + insurance + duty + fees + local + (0 if destination.get("gst_recoverable") else gst_vat)
    contingency = float(destination.get("contingency_pct") or 0) / 100 * subtotal
    landed = subtotal + contingency
    margin = float(destination.get("target_margin_pct") or 0)
    target = landed / (1 - margin / 100) if margin < 100 else None
    sell = number(current_sell_price)
    dest_cur = (destination.get("currency") or "AUD").upper()
    dest_rate = float(fx.get(dest_cur, 0) or 0)
    actual_margin = (sell - landed) / sell * 100 if sell else None
    lines = {"material": material, "labour": labour, "other": other, "exw": exw, "freight": freight,
             "insurance": insurance, "customs_value": customs_value, "duty": duty, "fees": fees,
             "local": local, "gst_vat": gst_vat, "subtotal": subtotal, "contingency": contingency,
             "landed": landed, "sell_at_target": target, "actual_margin_pct": actual_margin,
             "landed_in_dest_currency": landed / dest_rate if dest_rate else None}
    return {"lines": lines, "missing_prices": missing, "duty_pct": duty_pct, "units": units}


COST_SETTINGS_DEFAULTS = {
    "duty_pct": 7, "freight_usd_per_kg": 4, "internal_markup_pct": 45,
    "tooling_markup_pct": 15, "rrp_markup": 2, "target_margin_pct": 50,
    "labour_usd_per_hr": 7.5, "hedge_pct": 3, "tier2_discount_pct": 10,
    "tier1_discount_pct": 20, "kit_rrp_multiplier": 2.25, "assembly_aud_rate": 0.68,
    "labour_au_usd_per_hr": 75, "approver_initials": "TG",
}
COST_FX_DEFAULTS = {"CNY": 0.1503, "AUD": 0.6628, "EUR": 1 / 0.9167, "CAD": 0.7005, "USD": 1}


def _block(block_type: str, label: str, params: dict | None = None) -> dict:
    return {"id": uuid.uuid4().hex[:10], "type": block_type, "label": label,
            "enabled": True, "params": params or {}}


def default_cost_flow(scope: str) -> list[dict]:
    if scope == "part":
        return [
            _block("exw", "EXW CNY"), _block("markup", "Internal markup", {"setting": "internal_markup_pct"}),
            _block("fx", "Convert CNY to USD", {"from": "CNY"}), _block("labour", "Labour"),
            _block("packaging", "Packaging"),
            _block("checkpoint", "PO value", {"name": "PO value", "input_only": True}),
            _block("tooling", "Tooling"), _block("freight_kg", "Freight by weight"),
            _block("checkpoint", "Landed", {"name": "Landed"}),
            _block("pct_of", "Duty", {"setting": "duty_pct", "of": "Landed"}),
            _block("pct_of", "Hedge", {"setting": "hedge_pct", "of": "Landed"}),
            _block("checkpoint", "Total landed", {"name": "Total landed"}),
            _block("multiply", "RRP", {"setting": "rrp_markup", "checkpoint": "RRP"}),
        ]
    if scope == "kit":
        return [
            _block("children", "Kit contents", {"checkpoint": "Total landed"}),
            _block("kit_labour", "Kit labour"), _block("checkpoint", "Total landed", {"name": "Total landed"}),
            _block("multiply", "RRP", {"setting": "kit_rrp_multiplier", "checkpoint": "RRP"}),
        ]
    if scope == "assembly":
        return [
            _block("exw", "EXW CNY"), _block("paint", "Paint"),
            _block("markup", "Internal markup", {"setting": "internal_markup_pct"}),
            _block("fx", "Convert CNY to USD", {"from": "CNY"}), _block("labour", "Labour"),
            _block("packaging", "Packaging"), _block("checkpoint", "PO value", {"name": "PO value"}),
            _block("freight_kg", "Freight by weight"), _block("checkpoint", "Landed", {"name": "Landed"}),
            _block("pct_of", "Duty", {"setting": "duty_pct", "of": "Landed"}),
            _block("pct_of", "Hedge", {"setting": "hedge_pct", "of": "Landed"}),
            _block("checkpoint", "Total landed", {"name": "Total landed"}),
            _block("multiply", "RRP", {"setting": "rrp_markup", "checkpoint": "RRP"}),
        ]
    return [
        _block("children", "Assembly contents", {"checkpoint": "PO value"}),
        _block("paint", "Paint"),
        _block("labour", "Labour"), _block("packaging", "Packaging"),
        _block("checkpoint", "PO value", {"name": "PO value"}),
        _block("freight_kg", "Freight by weight"), _block("checkpoint", "Landed", {"name": "Landed"}),
        _block("pct_of", "Duty", {"setting": "duty_pct", "of": "Landed"}),
        _block("pct_of", "Hedge", {"setting": "hedge_pct", "of": "Landed"}),
        _block("checkpoint", "Total landed", {"name": "Total landed"}),
        _block("multiply", "RRP", {"setting": "rrp_markup", "checkpoint": "RRP"}),
    ]


def seed_cost_defaults(con: sqlite3.Connection) -> None:
    if not con.execute("SELECT 1 FROM cost_settings LIMIT 1").fetchone():
        con.executemany("INSERT INTO cost_settings(key,value) VALUES(?,?)",
                        [(key, str(value)) for key, value in COST_SETTINGS_DEFAULTS.items()])
    if not con.execute("SELECT 1 FROM fx_usd LIMIT 1").fetchone():
        con.executemany("INSERT INTO fx_usd(currency,usd_per_unit,updated) VALUES(?,?,?)",
                        [(currency, rate, now()) for currency, rate in COST_FX_DEFAULTS.items()])
    con.execute("INSERT OR IGNORE INTO destination_overrides(destination,key,value) VALUES('US','duty_pct','48')")
    legacy_assembly_shape = [(block["type"], block["label"], block.get("params", {}),
                              block.get("enabled", True))
                             for block in default_cost_flow("assembly_bom")]
    for destination in ("AU", "US", "EU"):
        for scope in ("part", "kit", "assembly_bom"):
            con.execute("INSERT OR IGNORE INTO cost_flows(scope,destination,blocks_json,updated) VALUES(?,?,?,?)",
                        (scope, destination, json.dumps(default_cost_flow(scope)), now()))
        existing = con.execute("SELECT blocks_json FROM cost_flows WHERE scope='assembly' AND destination=?",
                               (destination,)).fetchone()
        if existing:
            try:
                existing_shape = [(block["type"], block["label"], block.get("params", {}),
                                   block.get("enabled", True))
                                  for block in json.loads(existing["blocks_json"])]
            except (TypeError, ValueError, KeyError):
                existing_shape = []
            if existing_shape == legacy_assembly_shape:
                con.execute("INSERT OR IGNORE INTO cost_flows(scope,destination,blocks_json,updated) VALUES(?,?,?,?)",
                            ("assembly_bom", destination, existing["blocks_json"], now()))
                con.execute("UPDATE cost_flows SET blocks_json=?,updated=? WHERE scope='assembly' AND destination=?",
                            (json.dumps(default_cost_flow("assembly")), now(), destination))
        else:
            con.execute("INSERT INTO cost_flows(scope,destination,blocks_json,updated) VALUES(?,?,?,?)",
                        ("assembly", destination, json.dumps(default_cost_flow("assembly")), now()))
        for scope in ("assembly", "assembly_bom"):
            flow = con.execute("SELECT blocks_json FROM cost_flows WHERE scope=? AND destination=?",
                               (scope, destination)).fetchone()
            if not flow:
                continue
            try:
                existing = json.loads(flow["blocks_json"])
                existing_shape = [(block["type"], block["label"], block.get("params", {}),
                                   block.get("enabled", True)) for block in existing]
            except (TypeError, ValueError, KeyError):
                continue
            current_default = default_cost_flow(scope)
            legacy_default = [block for block in current_default if block["type"] != "paint"]
            legacy_shape = [(block["type"], block["label"], block.get("params", {}),
                             block.get("enabled", True)) for block in legacy_default]
            if existing_shape == legacy_shape:
                con.execute("UPDATE cost_flows SET blocks_json=?,updated=? WHERE scope=? AND destination=?",
                            (json.dumps(current_default), now(), scope, destination))


def cost_settings(con: sqlite3.Connection, destination: str = "AU", origin: str = "CN") -> dict:
    destination = clean(destination).upper() or "AU"
    origin = clean(origin).upper() or "CN"
    settings = dict(COST_SETTINGS_DEFAULTS)
    settings.update({row["key"]: row["value"] for row in con.execute("SELECT key,value FROM cost_settings")})
    destination_overrides = {row["key"]: row["value"] for row in con.execute(
        "SELECT key,value FROM destination_overrides WHERE destination=?", (destination,))}
    route_overrides = {row["key"]: row["value"] for row in con.execute(
        "SELECT key,value FROM destination_overrides WHERE destination=?", (f"{origin}>{destination}",))}
    settings.update(destination_overrides)
    settings.update(route_overrides)
    if origin != "CN" and "internal_markup_pct" not in destination_overrides and \
            "internal_markup_pct" not in route_overrides:
        settings["internal_markup_pct"] = 0
    return {key: number(value, value) if key != "approver_initials" else clean(value)
            for key, value in settings.items()}


def get_cost_flow(con: sqlite3.Connection, scope: str, destination: str) -> list[dict]:
    row = con.execute("SELECT blocks_json FROM cost_flows WHERE scope=? AND destination=?",
                      (scope, destination)).fetchone()
    return json.loads(row[0]) if row else default_cost_flow(scope)


def _cost_fx(con: sqlite3.Connection) -> dict[str, float]:
    return {row["currency"]: float(row["usd_per_unit"] or 0)
            for row in con.execute("SELECT currency,usd_per_unit FROM fx_usd")}


def resolve_cost_duty(con: sqlite3.Connection, product_code: str, destination: str, origin: str,
                      hs_code: str, duty_exempt: bool = False) -> tuple[float, str]:
    if duty_exempt:
        return 0.0, "exempt"
    row = con.execute("SELECT duty_pct FROM product_dest_duty WHERE product_code=? AND destination=?",
                      (product_code, destination)).fetchone()
    if row:
        return float(row["duty_pct"]), "product"
    row = con.execute("SELECT duty_pct FROM hs_duty WHERE destination=? AND hs_code=?",
                      (destination, clean(hs_code))).fetchone()
    if row:
        return float(row["duty_pct"]), "HS"
    for key, source in ((f"{origin}>{destination}", "route"), (destination, "destination")):
        row = con.execute("SELECT value FROM destination_overrides WHERE destination=? AND key='duty_pct'",
                          (key,)).fetchone()
        if row:
            return float(number(row["value"], COST_SETTINGS_DEFAULTS["duty_pct"])), source
    row = con.execute("SELECT value FROM cost_settings WHERE key='duty_pct'").fetchone()
    return float(number(row["value"], COST_SETTINGS_DEFAULTS["duty_pct"]) if row else
                 COST_SETTINGS_DEFAULTS["duty_pct"]), "default"


def evaluate_cost_product(con: sqlite3.Connection, code: str, scope: str = "part",
                          destination: str = "AU", stack: tuple[str, ...] = (),
                          cache: dict | None = None) -> dict:
    """Evaluate a product flow, reporting running values in their current currency."""
    requested_scope = scope.lower()
    destination = destination.upper()
    cache = cache if cache is not None else {}
    cache_key = (requested_scope, destination, code)
    if cache_key in cache:
        return cache[cache_key]
    scope = requested_scope
    if scope in ("kit", "assembly", "assembly_bom"):
        if code in stack:
            raise ValueError("Sub-assembly cycle detected: " + " → ".join((*stack, code)))
        record = con.execute("SELECT * FROM assemblies WHERE code=?", (code,)).fetchone()
        if not record:
            raise ValueError(f"assembly not found: {code}")
        product = dict(record)
        if clean(record["type"]).upper() == "KIT":
            scope = "kit"
        elif requested_scope == "assembly_bom":
            scope = "assembly_bom"
        else:
            scope = "assembly"
    else:
        record = con.execute("SELECT * FROM parts WHERE key=?", (code,)).fetchone()
        if not record:
            raise ValueError(f"part not found: {code}")
        product = dict(record)
        scope = "part"

    origin = clean(product.get("origin")).upper() or "CN"
    origin_currency = "CNY" if origin == "CN" else clean(product.get("origin_currency")).upper()
    local_supply = bool(product.get("local_supply")) or origin == destination
    if scope == "assembly" and product.get("exw_cny") is None and not (
            origin != "CN" and number(product.get("origin_cost")) is not None and origin_currency):
        bom_result = evaluate_cost_product(con, code, "assembly_bom", destination, stack, cache)
        result = {**bom_result, "scope": "assembly", "calculated_scope": "assembly_bom",
                  "fallback_from_bom": True}
        cache[cache_key] = result
        return result

    settings = cost_settings(con, destination, origin)
    fx = _cost_fx(con)
    blocks = get_cost_flow(con, scope, destination)
    running = 0.0
    running_currency = "USD"
    checkpoints: dict[str, float] = {}
    results, missing = [], []
    has_exw = (product.get("exw_cny") is not None if origin == "CN" else
               product.get("origin_cost") is not None and bool(origin_currency)) \
        if scope in ("part", "assembly") else True
    duty_pct, duty_source = resolve_cost_duty(
        con, code, destination, origin, clean(product.get("hs_code")),
        bool(product.get("duty_exempt")) if destination == "AU" else False)
    if local_supply:
        duty_pct, duty_source = 0.0, "local"
    au_reference_landed = product.get("reference_landed_usd") if destination == "AU" else None
    override_scope = scope if scope in ("part", "kit") else "assembly"
    override_choices = {row["checkpoint"]: bool(row["use_calculated"])
                        for row in con.execute("""SELECT checkpoint,use_calculated FROM cost_override_choices
                            WHERE product_scope=? AND product_code=?""", (override_scope, code))}

    def setting_value(key: str) -> float:
        return float(number(settings.get(key), 0) or 0)

    for item in blocks:
        before = running
        before_currency = running_currency
        params = item.get("params") or {}
        kind = item.get("type")
        override_info = None
        fx_multiplier = None
        if item.get("enabled", True):
            if kind == "exw":
                exw_value = number(product.get("exw_cny")) if origin == "CN" else number(product.get("origin_cost"))
                if exw_value is None:
                    has_exw = False
                    if origin != "CN" and not origin_currency:
                        missing.append("no origin currency")
                running = float(exw_value or 0)
                running_currency = origin_currency or "USD"
            elif kind == "markup":
                markup_override = number(product.get("markup_cny_override"))
                if markup_override is not None and running_currency == "CNY":
                    calculated = running * setting_value(params.get("setting", "internal_markup_pct")) / 100
                    running += markup_override
                    override_info = {"checkpoint": "Markup", "override_value": markup_override,
                                     "calculated_value": calculated, "use_calculated": False}
                else:
                    running *= 1 + setting_value(params.get("setting", "internal_markup_pct")) / 100
            elif kind == "fx":
                currency = "CNY" if origin == "CN" else origin_currency
                rate = fx.get(currency)
                if not currency:
                    missing.append("no origin currency")
                    running = 0.0
                elif not rate:
                    missing.append(f"no FX rate for {currency}")
                    running = 0.0
                else:
                    calculated = running * rate
                    exw_override = number(product.get("exw_usd_override")) if scope == "part" else None
                    if exw_override is not None:
                        running = exw_override
                        override_info = {"checkpoint": "EXW USD", "override_value": exw_override,
                                         "calculated_value": calculated, "use_calculated": False}
                    else:
                        running = calculated
                    fx_multiplier = rate
                running_currency = "USD"
            elif kind == "labour":
                if scope in ("part", "assembly"):
                    hours = number(product.get("labour_hours"), 0) or 0
                    running += hours * setting_value("labour_usd_per_hr")
                else:
                    amount = number(product.get("labour_cny"), 0) or 0
                    rate = fx.get("CNY")
                    if amount and not rate:
                        missing.append("no FX rate for CNY")
                    else:
                        running += amount * (rate or 0)
            elif kind == "packaging":
                running += number(product.get("packaging_usd"), 0) or 0
            elif kind == "tooling":
                tool, moq = number(product.get("tool_cny"), 0) or 0, number(product.get("moq"), 0) or 0
                rate = fx.get("CNY")
                tool_usd = number(product.get("tool_usd_override"))
                tool_unit_override = number(product.get("tool_unit_usd_override"))
                if tool_unit_override is not None:
                    calculated = tool_usd / moq if tool_usd is not None and moq else \
                        tool * (1 + setting_value("tooling_markup_pct") / 100) * (rate or 0) / moq if moq else 0
                    running += tool_unit_override
                    override_info = {"checkpoint": "Tooling per unit", "override_value": tool_unit_override,
                                     "calculated_value": calculated, "use_calculated": False}
                elif tool_usd is not None and moq:
                    running += tool_usd / moq
                    calculated = tool * (1 + setting_value("tooling_markup_pct") / 100) * (rate or 0) / moq
                    override_info = {"checkpoint": "Tooling USD", "override_value": tool_usd / moq,
                                     "calculated_value": calculated, "use_calculated": False}
                elif tool and not rate:
                    missing.append("no FX rate for CNY")
                elif tool and moq:
                    running += tool * (1 + setting_value("tooling_markup_pct") / 100) * rate / moq
            elif kind == "freight_kg":
                freight_override = number(product.get("freight_usd_override")) \
                    if scope == "part" and destination == "AU" else None
                calculated = (number(product.get("weight_kg"), 0) or 0) * setting_value("freight_usd_per_kg")
                if freight_override is not None:
                    running += freight_override
                    override_info = {"checkpoint": "Freight", "override_value": freight_override,
                                     "calculated_value": calculated, "use_calculated": False}
                else:
                    running += calculated
            elif kind == "pct_of":
                pct = duty_pct if params.get("setting") == "duty_pct" else \
                    setting_value(params.get("setting", ""))
                running += checkpoints.get(params.get("of", ""), 0) * pct / 100
            elif kind == "checkpoint":
                name = clean(params.get("name") or item.get("label"))
                override_field = {"PO value": "po_value_usd_override",
                                  "Landed": "landed_checkpoint_usd_override",
                                  "Total landed": "landed_usd_override"}.get(name)
                override_value = product.get(override_field) if override_field and destination == "AU" else None
                if name == "Total landed" and scope == "assembly" and au_reference_landed is not None:
                    override_value = au_reference_landed
                checkpoint_value = running
                if override_value is not None:
                    calculated_value = running
                    use_calculated = override_choices.get(name, False)
                    checkpoint_value = calculated_value if use_calculated else float(override_value)
                    if not params.get("input_only"):
                        running = checkpoint_value
                    override_info = {"checkpoint": name, "override_value": float(override_value),
                                     "calculated_value": calculated_value,
                                     "use_calculated": use_calculated}
                    running_currency = "USD"
                checkpoints[name] = checkpoint_value
            elif kind == "children":
                if scope == "part":
                    missing.append("children block is only valid for kits and assemblies")
                else:
                    child_checkpoint = clean(params.get("checkpoint")) or "Total landed"
                    child_lines = con.execute(
                        "SELECT part_key,qty,item FROM bom_lines WHERE assembly_code=? ORDER BY sort,id", (code,))
                    child_lines = list(child_lines)
                    if not child_lines:
                        missing.append("No BOM")
                    for line in child_lines:
                        child_key = clean(line["part_key"])
                        qty = number(line["qty"], 0) or 0
                        if not child_key:
                            missing.append(f"unpriced child on item {line['item'] or '(blank)'}")
                            continue
                        child_assembly = con.execute("SELECT type FROM assemblies WHERE code=?", (child_key,)).fetchone()
                        child_scope = "kit" if child_assembly and clean(child_assembly["type"]).upper() == "KIT" \
                            else "assembly_bom" if child_assembly and scope == "assembly_bom" \
                            else "assembly" if child_assembly else "part"
                        effective_checkpoint = "Total landed" if child_scope == "kit" and \
                            child_checkpoint == "PO value" else child_checkpoint
                        try:
                            child = evaluate_cost_product(con, child_key, child_scope, destination,
                                                          (*stack, code), cache)
                        except ValueError as exc:
                            missing.append(str(exc))
                            continue
                        amount = child.get("checkpoints", {}).get(effective_checkpoint)
                        if amount is None or child.get("unpriced"):
                            missing.append(f"{child_key}: {child.get('missing_reason') or 'missing checkpoint ' + effective_checkpoint}")
                        else:
                            running += qty * amount
                    if scope == "kit":
                        checkpoints["Kit contents"] = running
            elif kind == "paint":
                paint_cny = ((number(product.get("paint_hours"), 0) or 0) *
                             (number(product.get("paint_rate_cny"), 0) or 0) +
                             (number(product.get("paint_material_cny"), 0) or 0) +
                             (number(product.get("paint_tools_cny"), 0) or 0))
                if running_currency == "CNY":
                    running += paint_cny
                else:
                    cny_rate = fx.get("CNY")
                    running_rate = 1 if running_currency == "USD" else fx.get(running_currency)
                    if paint_cny and not cny_rate:
                        missing.append("no FX rate for CNY")
                    elif paint_cny and not running_rate:
                        missing.append(f"no FX rate for {running_currency}")
                    else:
                        conversion = cny_rate / running_rate if cny_rate and running_rate else 0
                        running += paint_cny * (1 + setting_value("internal_markup_pct") / 100) * conversion
            elif kind == "kit_labour":
                rate = fx.get("CNY")
                amount = number(product.get("labour_cny"), 0) or 0
                if amount and not rate:
                    missing.append("no FX rate for CNY")
                else:
                    running += amount * (rate or 0)
            elif kind == "fixed":
                currency = clean(params.get("currency") or "USD").upper()
                rate = fx.get(currency)
                amount = number(params.get("amount"), 0) or 0
                if not rate:
                    missing.append(f"no FX rate for {currency}")
                else:
                    running += amount * rate
            elif kind == "multiply":
                name = clean(params.get("checkpoint") or item.get("label"))
                checkpoints[name] = running * setting_value(params.get("setting", "rrp_markup"))
            else:
                missing.append(f"unsupported cost block: {kind or '(unknown)'}")
        native_contribution = running - before if kind != "multiply" else 0.0
        if kind == "exw":
            native_contribution = running
        contribution_rate = 1.0 if running_currency == "USD" else fx.get(running_currency, 0.0)
        contribution = native_contribution * contribution_rate
        if kind == "fx" or override_info:
            contribution = 0.0
        results.append({**item, "contribution": contribution, "native_contribution": native_contribution,
                        "contribution_currency": running_currency, "currency_before": before_currency,
                        "currency_after": running_currency, "value_after": running,
                        "fx_multiplier": fx_multiplier, "override": override_info})

    europe_rates_unset = destination == "EU" and not con.execute(
        "SELECT 1 FROM destination_overrides WHERE destination='EU' LIMIT 1").fetchone()
    if scope in ("part", "assembly") and not has_exw and not local_supply:
        missing.append("no EXW CNY cost" if origin == "CN" else "no origin cost")
    if europe_rates_unset and not local_supply:
        missing.append("Europe rates not set")
    total_usd = checkpoints.get("Total landed")
    calculated_total_usd = next((block["override"]["calculated_value"] for block in results
                                 if (block.get("override") or {}).get("checkpoint") == "Total landed"),
                                total_usd)
    if total_usd is None:
        missing.append("flow has no Total landed checkpoint")
    missing_reason = "; ".join(dict.fromkeys(missing))
    unpriced = bool(missing_reason)
    usd_per_aud = fx.get("AUD")
    landed_aud = total_usd / usd_per_aud if total_usd is not None and usd_per_aud else None
    sheet_web_rrp = number(product.get("web_rrp_aud"))
    catalogue_rrp = number(product.get("catalogue_rrp_aud"))
    web_rrp = catalogue_rrp if catalogue_rrp is not None else sheet_web_rrp
    settings_target = setting_value("target_margin_pct")

    assembly_reference_aud = None
    margin_cost_aud = landed_aud
    if scope == "assembly" and au_reference_landed is not None:
        assembly_rate = setting_value("assembly_aud_rate")
        assembly_reference_aud = float(au_reference_landed) / assembly_rate \
            if assembly_rate else None
        margin_cost_aud = total_usd / assembly_rate if total_usd is not None and assembly_rate else None
    elif scope == "kit" and au_reference_landed is not None:
        usd_per_aud = fx.get("AUD")
        assembly_reference_aud = float(au_reference_landed) / usd_per_aud \
            if usd_per_aud else None
        margin_cost_aud = assembly_reference_aud
    reference_margin_active = (
        scope == "assembly" and au_reference_landed is not None and
        not override_choices.get("Total landed", False)
    ) or (scope == "kit" and au_reference_landed is not None)
    if unpriced:
        landed_aud = None
        if not reference_margin_active:
            margin_cost_aud = None
    if europe_rates_unset and not local_supply:
        total_usd = landed_aud = margin_cost_aud = None

    def sell_price(price, cost_aud=None):
        cost_aud = landed_aud if cost_aud is None else cost_aud
        if price is None or cost_aud is None:
            return {"price_aud": price, "margin_pct": None, "below_target": False}
        margin = (1 - cost_aud / price) * 100 if price else None
        return {"price_aud": price, "margin_pct": margin,
                "below_target": margin is not None and margin < settings_target}

    web = sell_price(web_rrp, margin_cost_aud)
    sheet_web = sell_price(sheet_web_rrp, margin_cost_aud)
    tier1 = sell_price(web_rrp * (1 - setting_value("tier1_discount_pct") / 100)
                       if web_rrp is not None else None, margin_cost_aud)
    tier2 = sell_price(web_rrp * (1 - setting_value("tier2_discount_pct") / 100)
                       if web_rrp is not None else None, margin_cost_aud)
    rrp_usd = checkpoints.get("RRP")
    web_rrp_usd = web_rrp * fx["AUD"] if web_rrp is not None and fx.get("AUD") else None
    sheet_web_rrp_usd = sheet_web_rrp * fx["AUD"] if sheet_web_rrp is not None and fx.get("AUD") else None
    landed_checkpoint = checkpoints.get("Landed")
    profit_usd = (sheet_web_rrp_usd or 0) - landed_checkpoint if landed_checkpoint is not None else None
    if local_supply:
        missing.clear()
        total_usd = landed_aud = rrp_usd = profit_usd = None
        web = sell_price(web_rrp, None)
        sheet_web = sell_price(sheet_web_rrp, None)
        tier1 = sell_price(web_rrp * (1 - setting_value("tier1_discount_pct") / 100)
                           if web_rrp is not None else None, None)
        tier2 = sell_price(web_rrp * (1 - setting_value("tier2_discount_pct") / 100)
                           if web_rrp is not None else None, None)
        unpriced = False
        missing_reason = ""
    au_sheet_overrides_ignored = destination != "AU" and (
        bool(product.get("duty_exempt")) or
        any(number(product.get(field)) is not None for field in (
            "po_value_usd_override", "landed_checkpoint_usd_override", "landed_usd_override",
            "freight_usd_override")) or
        (scope in ("assembly", "assembly_bom", "kit") and product.get("reference_landed_usd") is not None)
    )
    result = {"code": code, "scope": scope, "destination": destination, "product": product,
              "blocks": results, "checkpoints": checkpoints, "po_value_usd": checkpoints.get("PO value"),
              "landed_usd": total_usd, "landed_aud": landed_aud, "rrp_usd": rrp_usd,
              "rrp_aud": rrp_usd / usd_per_aud if rrp_usd is not None and usd_per_aud else None,
              "web_rrp_aud": web_rrp, "sheet_web_rrp_aud": sheet_web_rrp,
              "catalogue_rrp_aud": catalogue_rrp, "catalogue_price_differs":
              catalogue_rrp is not None and sheet_web_rrp is not None and abs(catalogue_rrp - sheet_web_rrp) > 0.01,
              "web": web, "sheet_web": sheet_web, "tier1": tier1, "tier2": tier2,
              "web_rrp_usd": web_rrp_usd, "sheet_web_rrp_usd": sheet_web_rrp_usd,
              "profit_usd": profit_usd, "sheet_profit_usd": profit_usd,
              "sheet_margin_pct": sheet_web.get("margin_pct"),
              "assembly_reference_aud": assembly_reference_aud,
              "kit_reference_landed_usd": au_reference_landed if scope == "kit" else None,
              "kit_contents_landed_usd": checkpoints.get("Kit contents") if scope == "kit" else None,
              "kit_labour_delta_usd": (total_usd - checkpoints.get("Kit contents"))
              if scope == "kit" and total_usd is not None and checkpoints.get("Kit contents") is not None else None,
              "target_margin_pct": settings_target, "unpriced": unpriced, "local_supply": local_supply,
              "au_sheet_overrides_ignored": bool(au_sheet_overrides_ignored),
              "origin": origin, "origin_currency": origin_currency, "duty_pct": duty_pct,
              "duty_source": duty_source, "europe_rates_unset": bool(europe_rates_unset),
              "missing_reason": missing_reason, "missing": list(dict.fromkeys(missing)),
              "reference_landed_usd": au_reference_landed,
              "fallback_from_bom": False, "calculated_scope": scope}
    reference = result["reference_landed_usd"]
    if reference not in (None, 0) and total_usd is not None:
        result["calculated_landed_usd"] = calculated_total_usd
        result["gap_usd"] = calculated_total_usd - reference
        result["gap_pct"] = (calculated_total_usd / reference - 1) * 100
    cache[cache_key] = result
    return result


def _headers(row) -> dict[str, int]:
    return {re.sub(r"\s+", " ", clean(value).lower()): i for i, value in enumerate(row) if clean(value)}


def _col(headers: dict[str, int], *names: str) -> int | None:
    for name in names:
        if name.lower() in headers:
            return headers[name.lower()]
    return None


def _value(row, headers: dict[str, int], *names: str):
    idx = _col(headers, *names)
    value = row[idx] if idx is not None and idx < len(row) else None
    if isinstance(value, str) and len(value) > 1 and value[0] == "'" and \
            value[1] in ("=", "+", "-", "@", "\t", "\r"):
        return value[1:]
    return value


def read_workbook(path: str | Path) -> list[tuple[str, list[list]]]:
    path = Path(path)
    if path.suffix.lower() == ".csv":
        with path.open(newline="", encoding="utf-8-sig", errors="replace") as source:
            return [(path.stem, [list(row) for row in csv.reader(source)])]
    workbook = openpyxl.load_workbook(path, data_only=True, read_only=True)
    try:
        return [(sheet.title, [list(row) for row in sheet.iter_rows(values_only=True)]) for sheet in workbook.worksheets]
    finally:
        workbook.close()


def _sheet_data(rows: list[list], required: tuple[str, ...], scan: int = 1):
    for idx, row in enumerate(rows[:scan]):
        heads = _headers(row)
        if all(name.lower() in heads for name in required):
            return idx, heads
    return None, {}


def parse_import(path: str | Path, mode: str = "workbook", assembly_code: str = "") -> dict:
    parsed = {"assemblies": {}, "bom": {}, "parts": [], "flags": [], "prices": []}
    sheets = read_workbook(path)
    if mode == "cad":
        candidates = [(name, rows) for name, rows in sheets]
    else:
        candidates = sheets
    for sheet_name, rows in candidates:
        low = sheet_name.strip().lower()
        if not rows:
            continue
        if mode == "cad":
            header_i, h = _sheet_data(rows, ("item", "qty"), 15)
            if header_i is None:
                continue
            for row in rows[header_i + 1:]:
                item = clean(_value(row, h, "item"))
                pn = clean(_value(row, h, "part number"))
                desc = clean(_value(row, h, "description"))
                if not any((item, pn, desc)):
                    continue
                key = part_key(pn, desc)
                parsed["bom"].setdefault(assembly_code.upper(), []).append({
                    "assembly_code": assembly_code.upper(), "item": item, "qty": number(_value(row, h, "qty"), 0),
                    "part_number_raw": pn, "part_key": key, "description": desc,
                    "material": clean(_value(row, h, "material")), "section": "BUILD", "notes": ""})
            continue
        if low == "assemblies":
            i, h = _sheet_data(rows, ("code",))
            if i is None:
                continue
            for row in rows[i + 1:]:
                code = clean(_value(row, h, "code")).upper()
                if code:
                    parsed["assemblies"][code] = {
                        "code": code, "name": clean(_value(row, h, "name")), "type": clean(_value(row, h, "type")).upper() or "ASSEMBLY",
                        "revision": clean(_value(row, h, "revision")), "drawing_ref": clean(_value(row, h, "drawing ref")),
                        "notes": clean(_value(row, h, "notes"))}
        elif low == "bom":
            i, h = _sheet_data(rows, ("assembly code", "qty"))
            if i is None:
                continue
            for row in rows[i + 1:]:
                code = clean(_value(row, h, "assembly code")).upper()
                if not code:
                    continue
                pn = clean(_value(row, h, "part number"))
                desc = clean(_value(row, h, "description"))
                parsed["bom"].setdefault(code, []).append({
                    "assembly_code": code, "item": clean(_value(row, h, "item")),
                    "qty": number(_value(row, h, "qty"), 0), "part_number_raw": pn,
                    "part_key": part_key(pn, desc), "description": desc,
                    "material": clean(_value(row, h, "material")),
                    "section": clean(_value(row, h, "section")) or "BUILD",
                    "notes": clean(_value(row, h, "notes"))})
        elif low == "parts":
            i, h = _sheet_data(rows, ("part number",))
            if i is None:
                continue
            for row in rows[i + 1:]:
                pn = clean(_value(row, h, "part number"))
                desc = clean(_value(row, h, "description"))
                if not pn and not desc:
                    continue
                entry = {"part_number": pn, "key": part_key(pn, desc),
                         "g_number": clean(_value(row, h, "g-number")),
                         "description": desc, "material": clean(_value(row, h, "material")),
                         "classification": clean(_value(row, h, "classification")),
                         "supplier_type": clean(_value(row, h, "supplier type")),
                         "supplier": clean(_value(row, h, "supplier")),
                         "suggested_code": clean(_value(row, h, "suggested code")),
                         "hs_code": clean(_value(row, h, "hs code")),
                         "weight_kg": number(_value(row, h, "weight kg")),
                         "notes": clean(_value(row, h, "notes"))}
                parsed["parts"].append(entry)
                price = number(_value(row, h, "unit cost"))
                if price is not None:
                    raw_date = _value(row, h, "cost date")
                    parsed["prices"].append({"part_key": entry["key"], "unit_cost": price,
                                             "currency": clean(_value(row, h, "currency")).upper() or "AUD",
                                             "supplier": entry["supplier"], "moq": None,
                                             "date": parse_date(raw_date), "quote_date_raw": clean(raw_date),
                                             "source": "Workbook", "note": ""})
        elif low == "flags":
            i, h = _sheet_data(rows, ("assembly code", "item", "issue"))
            if i is not None:
                for row in rows[i + 1:]:
                    code, issue = clean(_value(row, h, "assembly code")).upper(), clean(_value(row, h, "issue"))
                    if code and issue:
                        parsed["flags"].append({"assembly_code": code, "item": clean(_value(row, h, "item")), "issue": issue})
    return parsed


def _register_header_map(row) -> dict[str, int]:
    return {re.sub(r"\s+", " ", clean(value)).strip().lower(): index
            for index, value in enumerate(row) if value not in (None, "")}


def _register_header_indices(row) -> dict[str, int] | None:
    headers = _register_header_map(row)
    g_number = headers.get("partsbender part number")
    pb_number = next((index for name, index in headers.items()
                      if name.startswith("partsbender 3d drawing")), None)
    if g_number is not None and pb_number is not None:
        description = next((index for name, index in headers.items()
                            if name.startswith("partsbender description")), None)
        return {"g_number": g_number, "part_number": pb_number,
                "description": description, "classification": headers.get("classification"),
                "format": "part_register"}
    if all(name in headers for name in ("part number", "drawing number", "2d drawing revision")):
        return {"g_number": headers["part number"], "part_number": headers["drawing number"],
                "description": headers.get("description"), "classification": headers.get("classification"),
                "format": "drawing_register"}
    return None


REGISTER_NON_PB_VALUES = {"HARDWARE", "PB TBA", "TBA", "TBC", "N/A", "NONE", "-"}


def _not_a_real_pb(value) -> bool:
    candidate = clean(value)
    return not candidate or candidate.upper() in REGISTER_NON_PB_VALUES or \
        re.fullmatch(r"[-_\s]+", candidate) is not None


def _register_real_pb(value, g_number: str) -> str:
    candidate = clean(value)
    if _not_a_real_pb(candidate) or candidate.upper() == g_number.upper():
        return ""
    return candidate


def parse_register_workbook(path: str | Path) -> dict:
    workbook = openpyxl.load_workbook(path, data_only=True, read_only=True)
    try:
        selected = None
        for sheet in workbook.worksheets:
            header = next(sheet.iter_rows(min_row=1, max_row=1, values_only=True), ())
            indices = _register_header_indices(header)
            if indices:
                selected = (sheet, indices)
                break
        if selected is None:
            raise ValueError("Register workbook has no PartsBender Part Number / PartsBender 3D Drawing header.")
        sheet, indices = selected

        def value(row, index):
            return row[index] if index is not None and index < len(row) else None

        grouped: dict[str, list[dict]] = {}
        for row_number, row in enumerate(sheet.iter_rows(min_row=2, values_only=True), 2):
            g_number = clean(value(row, indices["g_number"])).upper()
            if not g_number:
                continue
            drawing = clean(value(row, indices["part_number"]))
            grouped.setdefault(g_number, []).append({
                "g_number": g_number, "part_number": _register_real_pb(drawing, g_number),
                "description": clean(value(row, indices["description"])),
                "classification": clean(value(row, indices["classification"])),
                "source_row": row_number,
            })

        parts, pb_to_g = [], defaultdict(set)
        for g_number, rows in grouped.items():
            real_pbs, seen_pbs = [], set()
            for row in rows:
                pb_number = row["part_number"]
                if pb_number and pb_number.upper() not in seen_pbs:
                    real_pbs.append(pb_number)
                    seen_pbs.add(pb_number.upper())
            for pb_number in real_pbs:
                pb_to_g[pb_number.upper()].add(g_number)
            chosen_pb = real_pbs[0] if real_pbs else ""
            parts.append({
                "g_number": g_number, "part_number": chosen_pb,
                "description": next((row["description"] for row in rows if row["description"]), ""),
                "classification": next((row["classification"] for row in rows if row["classification"]), ""),
                "source_rows": [row["source_row"] for row in rows],
                "real_pbs": real_pbs,
            })
        return {"parts": parts, "pb_to_g": {pb: sorted(g_numbers) for pb, g_numbers in pb_to_g.items()},
                "format": indices["format"]}
    finally:
        workbook.close()


def _register_part_by_g(con: sqlite3.Connection, g_number: str):
    return con.execute("""SELECT * FROM parts WHERE upper(g_number)=? OR upper(key)=?
        ORDER BY CASE WHEN upper(key)=? THEN 0 WHEN upper(g_number)=? THEN 1 ELSE 2 END,key LIMIT 1""",
                       (g_number, g_number, g_number, g_number)).fetchone()


def _register_assembly_by_g(con: sqlite3.Connection, g_number: str):
    return con.execute("SELECT * FROM assemblies WHERE upper(trim(code))=? ORDER BY code LIMIT 1",
                       (clean(g_number).upper(),)).fetchone()


def _register_part_by_pb(con: sqlite3.Connection, pb_number: str):
    return con.execute("""SELECT * FROM parts WHERE COALESCE(trim(g_number),'')=''
        AND (upper(key)=? OR upper(part_number)=?)
        ORDER BY CASE WHEN upper(key)=? THEN 0 ELSE 1 END,key LIMIT 1""",
                       (pb_number, pb_number, pb_number)).fetchone()


def _register_plan(con: sqlite3.Connection, parsed: dict) -> dict:
    plan = {"new_parts": [], "new_assemblies": [], "updates": [], "g_filled": [],
            "pb_filled": [], "drawing_refs_filled": [], "assembly_updates": [],
            "flags": [], "rows": []}
    flag_keys = set()

    def add_flag(part_key_value: str, issue: str, source_rows: list[int], g_number: str):
        item = clean(part_key_value) or g_number
        signature = (item.upper(), issue)
        exists = con.execute("""SELECT 1 FROM flags WHERE assembly_code='' AND upper(item)=upper(?)
            AND issue=? LIMIT 1""", (item, issue)).fetchone()
        if signature in flag_keys or exists:
            return
        flag_keys.add(signature)
        plan["flags"].append({"assembly_code": "", "item": item, "issue": issue,
                              "g_number": g_number, "source_rows": source_rows})

    for part in parsed["parts"]:
        g_number = part["g_number"]
        pb_number = part["part_number"]
        target_key = g_number
        action = "unchanged"
        changes = {}
        existing_assembly = _register_assembly_by_g(con, g_number)
        existing = _register_part_by_g(con, g_number)
        drawing_assembly_missing = parsed.get("format") == "drawing_register" and \
            g_number.startswith("ASM-") and not existing_assembly and not existing
        if drawing_assembly_missing:
            add_flag(g_number, "Drawing register assembly not in app", part["source_rows"], g_number)
        if existing and not existing_assembly and g_number.startswith(("KIT-", "ASM-")):
            add_flag(existing["key"], "register kit exists as part", part["source_rows"], g_number)
        if existing_assembly:
            target_key = existing_assembly["code"]
            app_drawing_ref = clean(existing_assembly["drawing_ref"])
            if pb_number and not app_drawing_ref:
                changes["drawing_ref"] = pb_number
                plan["assembly_updates"].append({"code": target_key, "drawing_ref": pb_number})
                plan["drawing_refs_filled"].append({"g_number": g_number, "assembly_code": target_key,
                                                    "old": app_drawing_ref, "new": pb_number,
                                                    "source_rows": part["source_rows"]})
                action = "drawing_ref_filled"
            elif pb_number and app_drawing_ref.upper() != pb_number.upper():
                add_flag(target_key, f"Register drawing ref {pb_number} differs from app drawing ref {app_drawing_ref}",
                         part["source_rows"], g_number)
                action = "drawing_ref_conflict"
        elif existing:
            target_key = existing["key"]
            app_pb = clean(existing["part_number"])
            own_g = clean(existing["g_number"])
            if not own_g:
                changes["g_number"] = g_number
                plan["g_filled"].append({"g_number": g_number, "part_key": target_key,
                                         "old": "", "new": g_number,
                                         "source_rows": part["source_rows"]})
                own_g = g_number
            if pb_number:
                if not app_pb or app_pb.upper() == own_g.upper():
                    if app_pb.upper() != pb_number.upper():
                        changes["part_number"] = pb_number
                        plan["pb_filled"].append({"g_number": g_number, "part_key": target_key,
                                                  "old": app_pb, "new": pb_number,
                                                  "source_rows": part["source_rows"]})
                elif app_pb.upper() != pb_number.upper():
                    add_flag(target_key, f"Register PB {pb_number} differs from app PB {app_pb}",
                             part["source_rows"], g_number)
            for field in ("description", "classification"):
                incoming = clean(part.get(field))
                if incoming and not clean(existing[field]):
                    changes[field] = incoming
            if changes:
                plan["updates"].append({"key": target_key, "fields": changes})
                action = "updated"
        else:
            existing_pb = _register_part_by_pb(con, pb_number) if pb_number else None
            if existing_pb:
                target_key = existing_pb["key"]
                mapped_gs = parsed["pb_to_g"].get(pb_number.upper(), [])
                if g_number.startswith(("KIT-", "ASM-")):
                    action = "assembly_not_in_app" if drawing_assembly_missing else "new_kit_or_assembly"
                elif len(mapped_gs) == 1:
                    changes = {"g_number": g_number}
                    plan["updates"].append({"key": target_key, "fields": changes})
                    plan["g_filled"].append({"g_number": g_number, "part_key": target_key,
                                             "old": clean(existing_pb["g_number"]), "new": g_number,
                                             "source_rows": part["source_rows"]})
                    action = "g_filled"
                else:
                    mapped = ", ".join(mapped_gs)
                    add_flag(target_key, f"Register PB {pb_number} maps to multiple G-numbers in the register: {mapped}.",
                             part["source_rows"], g_number)
                    action = "ambiguous_pb"
            elif drawing_assembly_missing:
                action = "assembly_not_in_app"
            elif g_number.startswith(("KIT-", "ASM-")):
                action = "new_kit_or_assembly"
            else:
                plan["new_parts"].append({
                    "key": g_number, "part_number": pb_number, "g_number": g_number,
                    "description": part["description"], "classification": part["classification"],
                    "source_rows": part["source_rows"],
                })
                action = "new_part"

        for other_pb in part["real_pbs"][1:]:
            add_flag(target_key, f"Register PB {other_pb} differs from duplicate G {g_number} PB {pb_number}; "
                     f"using Register PB {pb_number}.", part["source_rows"], g_number)
        if action not in ("ambiguous_pb", "assembly_not_in_app") and not drawing_assembly_missing and \
                not existing_assembly and not existing and action in ("new_part", "new_kit_or_assembly") and \
                g_number.startswith(("KIT-", "ASM-")):
            assembly_type = "KIT" if g_number.startswith("KIT-") else "ASSEMBLY"
            plan["new_assemblies"].append({
                "code": g_number, "name": part["description"] or g_number,
                "type": assembly_type, "drawing_ref": pb_number,
                "source_rows": part["source_rows"],
            })
        plan["rows"].append({"g_number": g_number, "part_key": target_key, "action": action,
                             "changes": changes, "source_rows": part["source_rows"]})

    plan["counts"] = {
        "new_parts": len(plan["new_parts"]),
        "new_kits_assemblies": len(plan["new_assemblies"]),
        "g_filled": len(plan["g_filled"]),
        "pb_filled": len(plan["pb_filled"]),
        "drawing_refs_filled": len(plan["drawing_refs_filled"]),
        "flags": len(plan["flags"]),
    }
    return plan


def _cost_header_map(row) -> dict[str, int]:
    return {re.sub(r"\s+", " ", clean(value)).strip().lower(): idx
            for idx, value in enumerate(row) if value not in (None, "")}


def _cost_header_index(headers: dict[str, int], includes: tuple[str, ...], excludes: tuple[str, ...] = ()) -> int | None:
    return next((index for name, index in headers.items()
                 if all(term in name for term in includes) and not any(term in name for term in excludes)), None)


def _cost_sheet_header(sheet, required: tuple[str, ...], max_rows: int = 20):
    for row_index, row in enumerate(sheet.iter_rows(
            min_row=1, max_row=min(sheet.max_row, max_rows), values_only=True), 1):
        headers = _cost_header_map(row)
        joined = " ".join(headers)
        if all(term in headers if term == "part number" else term in joined for term in required):
            return row_index, headers
    return None, {}


def _cost_part_key(part_number: str, drawing_number: str, description: str,
                   existing_by_g: dict[str, str], existing_by_pb: dict[str, str]) -> str:
    g_number = clean(part_number).upper()
    if g_number:
        return existing_by_g.get(g_number, g_number)
    pb_number = clean(drawing_number).upper()
    return existing_by_pb.get(pb_number) or part_key(pb_number, description)


def _cost_real_pb(drawing_number: str, g_number: str) -> str:
    pb_number = clean(drawing_number).upper()
    g_number = clean(g_number).upper()
    if _not_a_real_pb(pb_number) or pb_number == g_number:
        return ""
    if g_number == "G20C26-0001-SS1" and pb_number == "B-720-8MGT-15-G":
        return ""
    return pb_number


def _cost_import_flags(con: sqlite3.Connection, shared_pbs: dict[str, list[str]],
                       duplicate_rows: dict[str, list[int]], parts: list[dict],
                       extra_records: list[dict] | None = None) -> list[dict]:
    by_g = {part["g_number"]: part["key"] for part in parts if part.get("g_number")}
    records = list(extra_records or [])

    def add(item: str, issue: str, part_key_value: str = "", part_number: str = ""):
        rows = con.execute("""SELECT DISTINCT assembly_code FROM bom_lines
                              WHERE (?<>'' AND part_key=?) OR (?<>'' AND upper(part_number_raw)=?)
                              ORDER BY assembly_code""",
                           (part_key_value, part_key_value, part_number, part_number)).fetchall()
        codes = [row["assembly_code"] for row in rows] or [""]
        records.extend({"assembly_code": code, "item": item, "issue": issue} for code in codes)

    for g_number, rows in duplicate_rows.items():
        key = by_g.get(g_number, g_number)
        winner = next((part.get("source_row") for part in parts if part.get("g_number") == g_number), rows[-1])
        for row_number in rows:
            issue = (f"duplicate row in cost sheet at row {row_number}; "
                     f"using row {winner} with lower EXW CNY ({', '.join(map(str, rows))})")
            add(f"{g_number} row {row_number}", issue, part_key_value=key)

    for pb_number, g_numbers in shared_pbs.items():
        existing = con.execute("""SELECT key,g_number FROM parts
                                  WHERE upper(key)=? OR upper(part_number)=?
                                  ORDER BY CASE WHEN upper(key)=? THEN 0 ELSE 1 END LIMIT 1""",
                               (pb_number, pb_number, pb_number)).fetchone()
        existing_g = clean(existing["g_number"]).upper() if existing else ""
        if existing_g not in g_numbers:
            existing_g = g_numbers[0]
        existing_key = existing["key"] if existing else by_g.get(existing_g, existing_g)
        issue = (f"{pb_number} shared by {', '.join(g_numbers)} — BOM lines on {pb_number} "
                 f"use {existing_g} of existing part; confirm")
        add(pb_number, issue, part_key_value=existing_key, part_number=pb_number)

    for row in con.execute("""SELECT DISTINCT p.key,b.assembly_code FROM parts p JOIN bom_lines b
                              ON b.part_key=p.key
                              WHERE upper(p.key) LIKE 'ASM-%' OR upper(p.key) LIKE 'KIT-%'
                              ORDER BY p.key,b.assembly_code"""):
        records.append({"assembly_code": row["assembly_code"], "item": row["key"],
                        "issue": f"Assembly row: {row['key']} is retained because BOM lines use it; "
                                 "verify the subassembly reference."})

    unique = {}
    for record in records:
        unique[(record["assembly_code"], record["item"], record["issue"])] = record
    return list(unique.values())


def parse_cost_workbook(path: str | Path, con: sqlite3.Connection) -> dict:
    formula_wb = openpyxl.load_workbook(path, data_only=False, read_only=True)
    values_wb = openpyxl.load_workbook(path, data_only=True, read_only=True)
    comments_wb = openpyxl.load_workbook(path, data_only=False)
    parsed = {"parts": [], "kits": [], "assemblies": [], "kit_components": {}, "flags": [],
              "master_row_count": 0}
    try:
        if "Master" not in formula_wb.sheetnames:
            raise ValueError("Cost workbook has no Master sheet.")
        comments_sheet = comments_wb["Master"]
        comments = {row: clean(comments_sheet.cell(row, 31).comment.text)
                    for row in range(1, comments_sheet.max_row + 1)
                    if comments_sheet.cell(row, 31).comment}
        formula_sheet, values_sheet = formula_wb["Master"], values_wb["Master"]
        header_row, headers = _cost_sheet_header(formula_sheet, ("part number",), 20)
        if header_row is None:
            raise ValueError("Master sheet has no Part Number / Drawing Number header.")

        def col(*terms, exclude=()):
            return _cost_header_index(headers, tuple(term.lower() for term in terms),
                                      tuple(term.lower() for term in exclude))

        part_col = col("part number")
        drawing_col = col("drawing number")
        desc_col = col("description")
        hs_col = col("hs code")
        weight_col = col("weight", "kg")
        classification_col = col("classification", exclude=("description",))
        tool_col = col("tool cost", "cny")
        tool_usd_col = _cost_header_index(headers, ("tool", "usd"))
        tool_unit_col = headers.get("armortise per moq usd") or headers.get("amortise per moq usd")
        moq_col = headers.get("moq")
        markup_cny_col = headers.get("45% mark up")
        exw_col = col("exw china", "cny") or col("exw", "cny")
        exw_usd_col = headers.get("cost/unit exw china usd") or headers.get("cost unit exw china usd")
        labour_col = col("labour china", "hours")
        packaging_col = col("packaging", "usd")
        po_col = col("pb po", "value", "usd")
        landed_col = col("landed cost/unit", "usd", exclude=("total",))
        total_landed_col = col("total landed cost/unit", "usd")
        local_landed_col = landed_col if landed_col is not None else total_landed_col
        freight_usd_col = _cost_header_index(headers, ("freight", "usd"))
        web_col = col("rrp web", "aud")
        cost_notes_col = _cost_header_index(headers, ("comments",))
        local_supply_columns_present = exw_col is not None and local_landed_col is not None

        def value(row, index):
            return row[index] if index is not None and index < len(row) else None

        formula_rows = list(formula_sheet.iter_rows(values_only=True))
        cached_rows = list(values_sheet.iter_rows(values_only=True))
        existing_by_g, existing_by_pb = {}, {}
        existing_parts = con.execute("SELECT key,part_number,g_number,description FROM parts ORDER BY key").fetchall()
        for existing in existing_parts:
            key = clean(existing["key"]).upper()
            g_number = clean(existing["g_number"]).upper()
            pb_number = clean(existing["part_number"]).upper()
            if key == g_number:
                existing_by_g[g_number] = existing["key"]
            elif g_number:
                existing_by_g.setdefault(g_number, existing["key"])
            if pb_number:
                existing_by_pb.setdefault(pb_number, existing["key"])
            existing_by_pb.setdefault(key, existing["key"])

        existing_part_by_key = {clean(row["key"]): dict(row) for row in existing_parts}
        existing_assembly_names = {row["code"]: clean(row["name"]) for row in
                                   con.execute("SELECT code,name FROM assemblies")}
        parts_by_key, pb_to_g, duplicate_rows, assemblies_by_code = {}, {}, {}, {}
        real_pbs_by_key: dict[str, list[str]] = {}
        local_supply_kits, import_info_flags = set(), []
        sheet_error_flags = []
        assembly_description_sources: dict[str, set[str]] = {}
        for row_index in range(header_row + 1, len(formula_rows) + 1):
            formula_row = formula_rows[row_index - 1]
            cached_row = cached_rows[row_index - 1] if row_index <= len(cached_rows) else ()
            part_number = clean(value(cached_row, part_col)).upper()
            drawing_number = clean(value(cached_row, drawing_col)).upper()
            if not part_number and not drawing_number:
                continue
            description = clean(value(cached_row, desc_col))
            cost_note = clean(value(cached_row, cost_notes_col))
            comment = comments.get(row_index, "")
            local_supply_comment = "sourced in australia" in f"{cost_note} {comment}".lower()
            local_supply = (local_supply_columns_present and
                            value(cached_row, local_landed_col) in (None, "") and
                            any(value(cached_row, column) not in (None, "")
                                for column in (exw_usd_col, exw_col) if column is not None)) or \
                local_supply_comment
            if part_number.startswith("KIT-"):
                if local_supply:
                    local_supply_kits.add(part_number)
                continue
            if not part_number.startswith("ASM-"):
                parsed["master_row_count"] += 1
            po_formula = value(formula_row, po_col)
            landed_formula = value(formula_row, landed_col)
            total_formula = value(formula_row, total_landed_col)
            tool_usd_formula = value(formula_row, tool_usd_col)
            tool_unit_formula = value(formula_row, tool_unit_col)
            markup_formula = value(formula_row, markup_cny_col)
            exw_usd_formula = value(formula_row, exw_usd_col)
            freight_formula = value(formula_row, freight_usd_col)
            formula_text = clean(total_formula).upper()
            cached_exw_usd = number(value(cached_row, exw_usd_col))
            expected_exw_usd = None
            exw_cny = number(value(cached_row, exw_col))
            markup_cny = number(value(cached_row, markup_cny_col))
            if exw_cny is not None and markup_cny is not None:
                expected_exw_usd = (exw_cny + markup_cny) * COST_FX_DEFAULTS["CNY"]
            record = {
                "part_number": _cost_real_pb(drawing_number, part_number),
                "g_number": part_number,
                "description": description, "classification": clean(value(cached_row, classification_col)),
                "hs_code": clean(value(cached_row, hs_col)),
                "weight_kg": number(value(cached_row, weight_col)),
                "exw_cny": number(value(cached_row, exw_col)), "tool_cny": number(value(cached_row, tool_col)),
                "tool_usd_override": number(value(cached_row, tool_usd_col))
                if not (isinstance(tool_usd_formula, str) and tool_usd_formula.startswith("=")) else None,
                "tool_unit_usd_override": number(value(cached_row, tool_unit_col))
                if not (isinstance(tool_unit_formula, str) and tool_unit_formula.startswith("=")) else None,
                "markup_cny_override": number(value(cached_row, markup_cny_col))
                if not (isinstance(markup_formula, str) and markup_formula.startswith("=")) else None,
                "exw_usd_override": number(value(cached_row, exw_usd_col))
                if not (isinstance(exw_usd_formula, str) and exw_usd_formula.startswith("=")) else None,
                "freight_usd_override": number(value(cached_row, freight_usd_col))
                if not (isinstance(freight_formula, str) and freight_formula.startswith("=")) else None,
                "moq": number(value(cached_row, moq_col)), "labour_hours": number(value(cached_row, labour_col)),
                "packaging_usd": number(value(cached_row, packaging_col)),
                "po_value_usd_override": number(value(cached_row, po_col))
                if not (isinstance(po_formula, str) and po_formula.startswith("=")) else None,
                "landed_checkpoint_usd_override": number(value(cached_row, landed_col))
                if not (isinstance(landed_formula, str) and landed_formula.startswith("=")) else None,
                "landed_usd_override": number(value(cached_row, total_landed_col))
                if not (isinstance(total_formula, str) and total_formula.startswith("=")) else None,
                "duty_exempt": int(bool(formula_text.startswith("=") and "DUTY" not in formula_text)),
                "web_rrp_aud": number(value(cached_row, web_col)),
                "cost_notes": "\n".join(value for value in (cost_note, comment) if value),
                "local_supply": int(local_supply),
            }
            record["_provided_fields"] = {
                field for field, index in {
                    "part_number": drawing_col,
                    "g_number": part_col,
                    "description": desc_col,
                    "classification": classification_col,
                    "hs_code": hs_col,
                    "weight_kg": weight_col,
                    "exw_cny": exw_col,
                    "tool_cny": tool_col,
                    "tool_usd_override": tool_usd_col,
                    "tool_unit_usd_override": tool_unit_col,
                    "markup_cny_override": markup_cny_col,
                    "exw_usd_override": exw_usd_col,
                    "freight_usd_override": freight_usd_col,
                    "moq": moq_col,
                    "labour_hours": labour_col,
                    "packaging_usd": packaging_col,
                    "po_value_usd_override": po_col,
                    "landed_checkpoint_usd_override": landed_col,
                    "landed_usd_override": total_landed_col,
                    "duty_exempt": total_landed_col,
                    "web_rrp_aud": web_col,
                    "cost_notes": cost_notes_col,
                }.items() if index is not None
            }
            if local_supply_columns_present or local_supply_comment:
                record["_provided_fields"].add("local_supply")
            if cost_notes_col is None and not comment:
                record["_provided_fields"].discard("cost_notes")
            if part_number == "G20C26-0001-SS1" and drawing_number == "B-720-8MGT-15-G":
                import_info_flags.append({"assembly_code": "", "item": part_number,
                    "issue": "Info: Drawing number B-720-8MGT-15-G belongs to the belt part; it was removed from G20C26-0001-SS1."})
            cached_landed = value(cached_row, landed_col)
            cached_total = number(value(cached_row, total_landed_col))
            web_rrp = number(value(cached_row, web_col))
            if not record["local_supply"] and not part_number.startswith(("ASM-", "KIT-")) and cached_landed in (None, "") and \
                    cached_total == 0 and web_rrp:
                sheet_error_flags.append({"assembly_code": "", "item": part_number,
                    "issue": "Sheet error: landed V is blank while total landed Y is 0; app calculates the cost from inputs."})
            if not part_number.startswith(("ASM-", "KIT-")) and \
                    isinstance(exw_usd_formula, str) and exw_usd_formula.startswith("=") and \
                    cached_exw_usd is not None and expected_exw_usd is not None and \
                    not math.isclose(cached_exw_usd, expected_exw_usd, rel_tol=0, abs_tol=1e-6):
                sheet_error_flags.append({"assembly_code": "", "item": part_number,
                    "issue": (f"Sheet error: stale O cache {cached_exw_usd:.6g}; "
                              f"formula inputs calculate {expected_exw_usd:.6g}. App uses formula inputs.")})
            if part_number.startswith("ASM-"):
                if description:
                    assembly_description_sources.setdefault(part_number, set()).add(description)
                assembly_provided_fields = record["_provided_fields"] & {
                    "hs_code", "weight_kg", "exw_cny", "labour_hours", "po_value_usd_override",
                    "landed_checkpoint_usd_override", "duty_exempt", "web_rrp_aud", "local_supply"
                }
                if desc_col is not None:
                    assembly_provided_fields.add("name")
                if drawing_col is not None:
                    assembly_provided_fields.add("drawing_ref")
                assemblies_by_code[part_number] = {
                    "code": part_number, "name": description or part_number,
                    "drawing_ref": drawing_number, "hs_code": record["hs_code"],
                    "weight_kg": record["weight_kg"], "exw_cny": record["exw_cny"],
                    "labour_hours": record["labour_hours"],
                    "po_value_usd_override": record["po_value_usd_override"],
                    "landed_checkpoint_usd_override": record["landed_checkpoint_usd_override"],
                    "duty_exempt": int(bool(record["duty_exempt"]) and "VLOOKUP" not in formula_text),
                    "web_rrp_aud": record["web_rrp_aud"], "local_supply": 0,
                    "_provided_fields": assembly_provided_fields,
                }
                continue
            key = _cost_part_key(part_number, drawing_number, description, existing_by_g, existing_by_pb)
            record.update({"key": key, "source_row": row_index})
            real_pb = _cost_real_pb(drawing_number, part_number)
            if real_pb:
                real_pbs_by_key.setdefault(key, []).append(real_pb)
            previous = parts_by_key.get(key)
            previous_exw, current_exw = number(previous.get("exw_cny")) if previous else None, number(record["exw_cny"])
            if previous is None or (current_exw is not None and
                                    (previous_exw is None or current_exw <= previous_exw)):
                parts_by_key[key] = record
            if part_number:
                duplicate_rows.setdefault(part_number, []).append(row_index)
                real_pb = _cost_real_pb(drawing_number, part_number)
                if real_pb:
                    pb_to_g.setdefault(real_pb, set()).add(part_number)

        parsed["parts"] = list(parts_by_key.values())
        for part in parsed["parts"]:
            if not part.get("part_number"):
                real_pbs = real_pbs_by_key.get(part["key"], [])
                if real_pbs:
                    part["part_number"] = real_pbs[0]
        duplicates = {g_number: rows for g_number, rows in duplicate_rows.items() if len(rows) > 1}
        shared_pbs = {pb: sorted(g_numbers) for pb, g_numbers in pb_to_g.items() if len(g_numbers) > 1}
        for part in parsed["parts"]:
            pb_number = clean(part.get("part_number")).upper()
            g_number = clean(part.get("g_number")).upper()
            if not pb_number or not g_number:
                continue
            g_numbers = set(shared_pbs.get(pb_number, []))
            g_numbers.add(g_number)
            existing = con.execute("""SELECT key,g_number FROM parts WHERE upper(part_number)=?
                                      AND upper(key)<>?""",
                                   (pb_number, clean(part["key"]).upper())).fetchall()
            for row in existing:
                existing_g = clean(row["g_number"] or row["key"]).upper()
                if existing_g:
                    g_numbers.add(existing_g)
            if len(g_numbers) > 1:
                shared_pbs[pb_number] = sorted(g_numbers)

        if "Kits_Sell" in formula_wb.sheetnames:
            sheet, value_sheet = formula_wb["Kits_Sell"], values_wb["Kits_Sell"]
            row_no, heads = _cost_sheet_header(sheet, ("part number", "labour", "rrp"), 20)
            if row_no:
                part_idx = _cost_header_index(heads, ("part number",))
                qty_idx = next((index for name, index in heads.items()
                                if "qty" in name or "quantity" in name), None)
                name_idx = _cost_header_index(heads, ("description",))
                labor_idx = _cost_header_index(heads, ("labour", "packaging", "cny"))
                web_idx = _cost_header_index(heads, ("rrp", "aud"), ("landed", "retained", "tier"))
                landed_usd_idx = _cost_header_index(heads, ("total landed", "cost", "usd"))
                landed_aud_idx = _cost_header_index(heads, ("landed total", "cost", "kit", "aud"))
                active_kit = None
                for row_index, row in enumerate(value_sheet.iter_rows(values_only=True), 1):
                    if row_index <= row_no:
                        continue
                    code = clean(value(row, part_idx)).upper()
                    if code.startswith("KIT-"):
                        active_kit = code
                        landed_usd = number(value(row, landed_usd_idx))
                        landed_aud = number(value(row, landed_aud_idx))
                        provided_fields = set()
                        if name_idx is not None:
                            provided_fields.add("name")
                        if labor_idx is not None:
                            provided_fields.add("labour_cny")
                        if landed_usd_idx is not None or landed_aud_idx is not None:
                            provided_fields.add("reference_landed_usd")
                        if web_idx is not None:
                            provided_fields.add("web_rrp_aud")
                        if local_supply_columns_present or code in local_supply_kits:
                            provided_fields.add("local_supply")
                        parsed["kits"].append({"code": code, "name": clean(value(row, name_idx)) or code,
                                               "labour_cny": number(value(row, labor_idx)),
                                               "reference_landed_usd": landed_usd if landed_usd is not None else
                                               landed_aud * COST_FX_DEFAULTS["AUD"] if landed_aud is not None else None,
                                               "web_rrp_aud": number(value(row, web_idx)),
                                               "_provided_fields": provided_fields})
                        if landed_usd == 0 and number(value(row, web_idx)):
                            sheet_error_flags.append({"assembly_code": code, "item": code,
                                "issue": "Sheet error: Kits_Sell K is 0 while web RRP is set; check blank Master V. App calculates from the kit BOM."})
                        parsed["kit_components"].setdefault(code, [])
                        continue
                    component = clean(value(row, part_idx)).upper()
                    qty = number(value(row, qty_idx))
                    if active_kit and component and qty is not None:
                        parsed["kit_components"][active_kit].append({"part_number": component, "qty": qty})

        if "Assembly_Sell" in formula_wb.sheetnames:
            sheet, value_sheet = formula_wb["Assembly_Sell"], values_wb["Assembly_Sell"]
            row_no, heads = _cost_sheet_header(sheet, ("part number", "description", "landed"), 20)
            if row_no:
                part_idx = _cost_header_index(heads, ("part number",))
                draw_idx = _cost_header_index(heads, ("drawing number",))
                name_idx = _cost_header_index(heads, ("description",), ("classification",))
                hs_idx = _cost_header_index(heads, ("hs code",))
                weight_idx = _cost_header_index(heads, ("weight", "kg"))
                landed_idx = _cost_header_index(heads, ("total landed cost/unit", "usd"))
                web_idx = _cost_header_index(heads, ("rrp web", "aud"))
                for row_index, row in enumerate(value_sheet.iter_rows(values_only=True), 1):
                    if row_index <= row_no:
                        continue
                    code = clean(value(row, part_idx)).upper()
                    if not code or code.startswith("KIT-"):
                        continue
                    sheet_name = clean(value(row, name_idx))
                    if sheet_name:
                        assembly_description_sources.setdefault(code, set()).add(sheet_name)
                    assembly = assemblies_by_code.setdefault(code, {"code": code, "name": code})
                    assembly.update({
                        "name": sheet_name or assembly.get("name") or code,
                        "drawing_ref": clean(value(row, draw_idx)) or assembly.get("drawing_ref", ""),
                        "hs_code": clean(value(row, hs_idx)) or assembly.get("hs_code", ""),
                        "weight_kg": assembly.get("weight_kg") if assembly.get("weight_kg") is not None
                        else number(value(row, weight_idx)),
                        "reference_landed_usd": number(value(row, landed_idx)),
                        "web_rrp_aud": number(value(row, web_idx)),
                    })
                    assembly.setdefault("_provided_fields", set())
                    for field, index in (("name", name_idx), ("drawing_ref", draw_idx), ("hs_code", hs_idx),
                                         ("weight_kg", weight_idx), ("reference_landed_usd", landed_idx),
                                         ("web_rrp_aud", web_idx)):
                        if index is not None:
                            assembly["_provided_fields"].add(field)
        known_kits = {kit["code"] for kit in parsed["kits"]}
        for code in sorted(local_supply_kits - known_kits):
            existing = con.execute("SELECT name FROM assemblies WHERE code=?", (code,)).fetchone()
            parsed["kits"].append({"code": code, "name": existing["name"] if existing else code,
                                   "local_supply": 1, "local_supply_only": True,
                                   "_provided_fields": {"local_supply"}})
        for kit in parsed["kits"]:
            if "local_supply" in kit.get("_provided_fields", set()):
                kit["local_supply"] = int(kit["code"] in local_supply_kits)
        description_flags = list(import_info_flags)
        for part in parsed["parts"]:
            existing = existing_part_by_key.get(part["key"])
            incoming_description = clean(part.get("description"))
            existing_description = clean(existing.get("description")) if existing else ""
            if existing_description and incoming_description and \
                    normalize_description(existing_description) != normalize_description(incoming_description):
                part["description"] = existing_description
                issue = (f'Description conflict: existing "{existing_description}" vs cost sheet '
                         f'"{incoming_description}". Kept existing description.')
                usages = [row["assembly_code"] for row in con.execute(
                    "SELECT DISTINCT assembly_code FROM bom_lines WHERE part_key=? ORDER BY assembly_code",
                    (part["key"],))]
                for usage in usages or [""]:
                    description_flags.append({"assembly_code": usage, "item": part.get("g_number") or part["key"],
                                              "issue": issue})
        parsed_assemblies = []
        for item in assemblies_by_code.values():
            existing_name = existing_assembly_names.get(item["code"], "")
            candidates = sorted(assembly_description_sources.get(item["code"], set()))
            if existing_name:
                for incoming_name in candidates:
                    if incoming_name and normalize_description(existing_name) != normalize_description(incoming_name):
                        description_flags.append({
                            "assembly_code": item["code"], "item": item["code"],
                            "issue": (f'Description conflict: existing "{existing_name}" vs cost sheet '
                                      f'"{incoming_name}". Kept existing description.')})
                item["name"] = existing_name
            parsed_assemblies.append(item)
        parsed["assemblies"] = parsed_assemblies
        for kit_code, components in parsed["kit_components"].items():
            sheet_totals: dict[str, float] = {}
            for component in components:
                part_number = clean(component["part_number"]).upper()
                found = con.execute("""SELECT key,g_number,part_number FROM parts WHERE
                    upper(key)=? OR upper(g_number)=? OR upper(part_number)=?
                    ORDER BY CASE WHEN upper(g_number)=? THEN 0 WHEN upper(key)=? THEN 1 ELSE 2 END LIMIT 1""",
                    (part_number, part_number, part_number, part_number, part_number)).fetchone()
                identity = clean(found["g_number"] or found["part_number"] or found["key"]).upper() \
                    if found else part_number
                sheet_totals[identity] = sheet_totals.get(identity, 0) + float(component["qty"])
            app_totals: dict[str, float] = {}
            for line in con.execute("""SELECT b.part_key,b.part_number_raw,b.qty,p.g_number,p.part_number
                FROM bom_lines b LEFT JOIN parts p ON p.key=b.part_key WHERE b.assembly_code=?""", (kit_code,)):
                identity = clean(line["g_number"] or line["part_number"] or line["part_number_raw"] or
                                 line["part_key"]).upper()
                if identity:
                    app_totals[identity] = app_totals.get(identity, 0) + float(line["qty"] or 0)
            for identity in sorted(sheet_totals.keys() | app_totals.keys()):
                if identity not in app_totals:
                    issue = f"Kit quantity difference: {identity} qty {sheet_totals[identity]:g} is missing from app BOM."
                elif identity not in sheet_totals:
                    issue = f"Kit quantity difference: {identity} qty {app_totals[identity]:g} is extra in app BOM."
                elif not math.isclose(sheet_totals[identity], app_totals[identity], abs_tol=1e-9):
                    issue = (f"Kit quantity difference: {identity} qty sheet {sheet_totals[identity]:g} "
                             f"vs app {app_totals[identity]:g}.")
                else:
                    continue
                description_flags.append({"assembly_code": kit_code, "item": identity, "issue": issue})
        parsed["flags"] = _cost_import_flags(
            con, shared_pbs, duplicates, parsed["parts"], [*description_flags, *sheet_error_flags])
    finally:
        formula_wb.close()
        values_wb.close()
        comments_wb.close()
    return parsed


def _cost_change(existing: dict | None, incoming: dict, fields: tuple[str, ...]) -> list[str]:
    provided_fields = incoming.get("_provided_fields")
    if not existing:
        return [field for field in fields if field in incoming and
                (provided_fields is None or field in provided_fields)]
    changed = []
    for field in fields:
        if field not in incoming or provided_fields is not None and field not in provided_fields:
            continue
        old, new = existing.get(field), incoming.get(field)
        if isinstance(old, (float, int)) or isinstance(new, (float, int)):
            old_num, new_num = number(old), number(new)
            equal = old_num == new_num or (old_num is not None and new_num is not None and
                                           math.isclose(old_num, new_num, rel_tol=0, abs_tol=1e-9))
        else:
            equal = clean(old) == clean(new)
        if not equal:
            changed.append(field)
    return changed


def preview_cost_workbook(path: str | Path, con: sqlite3.Connection) -> dict:
    parsed = parse_cost_workbook(path, con)
    part_fields = ("part_number", "g_number", "description", "classification", "hs_code", "weight_kg",
                   "exw_cny", "tool_cny", "tool_usd_override", "tool_unit_usd_override",
                   "markup_cny_override", "exw_usd_override", "freight_usd_override", "moq", "labour_hours",
                   "packaging_usd", "po_value_usd_override", "landed_checkpoint_usd_override",
                   "landed_usd_override", "duty_exempt", "web_rrp_aud", "cost_notes", "local_supply")
    assembly_fields = ("name", "drawing_ref", "hs_code", "weight_kg", "reference_landed_usd", "web_rrp_aud",
                       "exw_cny", "labour_hours", "po_value_usd_override", "landed_checkpoint_usd_override",
                       "local_supply")
    kit_fields = ("name", "labour_cny", "reference_landed_usd", "web_rrp_aud", "local_supply")
    changes = {"parts": [], "assemblies": [], "kits": [], "flags": []}
    existing_parts = {row["key"]: dict(row) for row in con.execute("SELECT * FROM parts")}
    for part in parsed["parts"]:
        row = existing_parts.get(part["key"])
        diff = _cost_change(row, part, part_fields)
        if diff:
            changes["parts"].append({"key": part["key"], "fields": diff, "added": row is None})
    for group in ("assemblies", "kits"):
        for item in parsed[group]:
            code = item["code"]
            row = con.execute("SELECT * FROM assemblies WHERE code=?", (code,)).fetchone()
            diff = _cost_change(dict(row) if row else None, item, assembly_fields if group == "assemblies" else kit_fields)
            if diff or (row and group == "kits" and clean(row["type"]).upper() != "KIT"):
                changes[group].append({"code": code, "fields": diff, "added": row is None})
    for flag in parsed["flags"]:
        exists = con.execute("""SELECT 1 FROM flags WHERE assembly_code=? AND item=? AND issue=? LIMIT 1""",
                             (flag["assembly_code"], flag["item"], flag["issue"])).fetchone()
        if not exists:
            changes["flags"].append(flag)
    preview_id = uuid.uuid4().hex
    counts = {"parts": len(changes["parts"]), "assemblies": len(changes["assemblies"]),
              "kits": len(changes["kits"]), "flags": len(changes["flags"]),
              "master_rows": parsed["master_row_count"],
              "changed": sum(len(value) for value in changes.values())}
    PREVIEWS[preview_id] = {"path": str(path), "parsed": parsed, "mode": "cost_workbook",
                            "counts": counts, "changes": changes}
    return {"preview_id": preview_id, "mode": "cost_workbook", "filename": Path(path).name,
            "counts": counts, "changes": changes}


def commit_cost_workbook(preview_id: str, con: sqlite3.Connection) -> dict:
    pending = PREVIEWS.get(preview_id)
    if not pending or pending.get("mode") != "cost_workbook":
        raise ValueError("Cost workbook preview has expired; upload the file again.")
    parsed = pending["parsed"]
    if Path(pending["path"]).is_file() and not Path(pending["path"]).name.startswith(".preview_"):
        RAW.mkdir(parents=True, exist_ok=True)
        shutil.copy2(pending["path"], RAW / f"{datetime.now():%Y%m%d-%H%M%S}_{Path(pending['path']).name}")
    part_fields = ("part_number", "g_number", "description", "classification", "hs_code", "weight_kg",
                   "exw_cny", "tool_cny", "tool_usd_override", "tool_unit_usd_override",
                   "markup_cny_override", "exw_usd_override", "freight_usd_override", "moq", "labour_hours",
                   "packaging_usd", "po_value_usd_override", "landed_checkpoint_usd_override",
                   "landed_usd_override", "duty_exempt", "web_rrp_aud", "cost_notes", "local_supply")
    con.execute("SAVEPOINT cost_workbook_import")
    try:
        for part in parsed["parts"]:
            if not part["key"]:
                continue
            cols = ("key",) + part_fields + ("updated",)
            values = [part["key"], *(part[field] for field in part_fields), now()]
            provided_fields = part.get("_provided_fields", set(part_fields))
            identity_updates = {
                "part_number": """part_number=CASE
                    WHEN NULLIF(trim(excluded.part_number),'') IS NOT NULL THEN excluded.part_number
                    WHEN upper(excluded.g_number)='G20C26-0001-SS1'
                        AND upper(trim(parts.part_number))='B-720-8MGT-15-G' THEN ''
                    ELSE parts.part_number END""",
                "g_number": "g_number=COALESCE(NULLIF(excluded.g_number,''),parts.g_number)",
                "description": "description=COALESCE(NULLIF(excluded.description,''),parts.description)",
                "classification": "classification=COALESCE(NULLIF(excluded.classification,''),parts.classification)",
                "hs_code": "hs_code=COALESCE(NULLIF(excluded.hs_code,''),parts.hs_code)",
            }
            updates = [identity_updates[field] for field in identity_updates if field in provided_fields]
            updates.extend(f"{field}=excluded.{field}" for field in part_fields
                           if field not in identity_updates and field in provided_fields)
            updates.append("updated=excluded.updated")
            con.execute(f"""INSERT INTO parts({','.join(cols)}) VALUES({','.join('?' for _ in cols)})
                ON CONFLICT(key) DO UPDATE SET {','.join(updates)}""",
                        values)
        for item in parsed["assemblies"]:
            provided_fields = item.get("_provided_fields", set(item))
            fields = tuple(field for field in (
                "name", "drawing_ref", "hs_code", "weight_kg", "reference_landed_usd", "web_rrp_aud",
                "exw_cny", "labour_hours", "po_value_usd_override", "landed_checkpoint_usd_override",
                "duty_exempt", "local_supply")
                           if field in item and field in provided_fields)
            cols = ("code", "type") + fields
            values = [item["code"], "ASSEMBLY", *(item[field] for field in fields)]
            updates = ",".join(f"{field}=excluded.{field}" for field in fields)
            update_clause = "type='ASSEMBLY'" + (f",{updates}" if updates else "")
            con.execute(f"""INSERT INTO assemblies({','.join(cols)}) VALUES({','.join('?' for _ in cols)})
                ON CONFLICT(code) DO UPDATE SET {update_clause}""", values)
        for item in parsed["kits"]:
            if item.get("local_supply_only"):
                con.execute("""INSERT INTO assemblies(code,type,name,local_supply) VALUES(?,'KIT',?,1)
                    ON CONFLICT(code) DO UPDATE SET local_supply=1""", (item["code"], item["name"]))
                continue
            provided_fields = item.get("_provided_fields", set(item))
            fields = tuple(field for field in
                           ("name", "labour_cny", "reference_landed_usd", "web_rrp_aud", "local_supply")
                           if field in item and field in provided_fields)
            columns = ("code", "type", *fields)
            values = (item["code"], "KIT", *(item[field] for field in fields))
            updates = ["type='KIT'"]
            updates.extend("name=COALESCE(NULLIF(excluded.name,''),assemblies.name)" if field == "name"
                           else f"{field}=excluded.{field}" for field in fields)
            con.execute(f"""INSERT INTO assemblies({','.join(columns)}) VALUES({','.join('?' for _ in columns)})
                ON CONFLICT(code) DO UPDATE SET {','.join(updates)}""", values)

        obsolete = [row["key"] for row in con.execute("""SELECT p.key FROM parts p
            WHERE (upper(p.key) LIKE 'ASM-%' OR upper(p.key) LIKE 'KIT-%')
            AND NOT EXISTS (SELECT 1 FROM bom_lines b WHERE b.part_key=p.key)""")]
        if obsolete:
            con.executemany("DELETE FROM part_costs WHERE part_key=?", [(key,) for key in obsolete])
            con.executemany("DELETE FROM parts WHERE key=?", [(key,) for key in obsolete])
        for flag in parsed["flags"]:
            con.execute("""INSERT INTO flags(assembly_code,item,issue)
                SELECT ?,?,? WHERE NOT EXISTS (
                    SELECT 1 FROM flags WHERE assembly_code=? AND item=? AND issue=?)""",
                        (flag["assembly_code"], flag["item"], flag["issue"],
                         flag["assembly_code"], flag["item"], flag["issue"]))
        con.execute("RELEASE SAVEPOINT cost_workbook_import")
        con.commit()
    except Exception:
        con.execute("ROLLBACK TO SAVEPOINT cost_workbook_import")
        con.execute("RELEASE SAVEPOINT cost_workbook_import")
        raise
    PREVIEWS.pop(preview_id, None)
    return {"ok": True, "counts": pending["counts"]}


def fusion_compare(con: sqlite3.Connection, code: str, filename: str, content: bytes) -> list[dict]:
    if Path(filename).suffix.lower() == ".csv":
        text = content.decode("utf-8-sig", errors="replace")
        sheets = [(Path(filename).stem, [list(row) for row in csv.reader(io.StringIO(text))])]
    else:
        workbook = openpyxl.load_workbook(io.BytesIO(content), data_only=True, read_only=True)
        try:
            sheets = [(sheet.title, [list(row) for row in sheet.iter_rows(values_only=True)])
                      for sheet in workbook.worksheets]
        finally:
            workbook.close()
    source = []
    for _, rows in sheets:
        header_i, headers = _sheet_data(rows, ("item",), 15)
        if header_i is None or _col(headers, "qty", "quantity") is None:
            continue
        for row in rows[header_i + 1:]:
            record = {"item": clean(_value(row, headers, "item")),
                      "qty": number(_value(row, headers, "qty", "quantity"), 0),
                      "part_number": clean(_value(row, headers, "part number")),
                      "description": clean(_value(row, headers, "description", "part name")),
                      "material": clean(_value(row, headers, "material"))}
            if any((record["item"], record["part_number"], record["description"])):
                source.append(record)
    if not source:
        raise ValueError("No Fusion parts list found; headers need Item and Qty or Quantity.")
    master = dict_rows(con.execute("""SELECT item,qty,part_number_raw AS part_number,description,material
                                     FROM bom_lines WHERE assembly_code=? ORDER BY sort,id""", (code.upper(),)))

    def keyed(rows):
        seen, result = {}, {}
        for index, row in enumerate(rows):
            item = clean(row.get("item")) or f"(blank {index + 1})"
            seen[item] = seen.get(item, 0) + 1
            result[(item, seen[item])] = row
        return result

    master_by, source_by = keyed(master), keyed(source)
    differences = []
    for key in sorted(source_by.keys() - master_by.keys()):
        differences.append({"type": "added", "item": key[0], "master": None,
                            "fusion": source_by[key], "label": "Fusion is out of date here"})
    for key in sorted(master_by.keys() - source_by.keys()):
        differences.append({"type": "removed", "item": key[0], "master": master_by[key],
                            "fusion": None, "label": "Fusion is out of date here"})
    for key in sorted(master_by.keys() & source_by.keys()):
        master_line, fusion_line = master_by[key], source_by[key]
        if number(master_line.get("qty"), 0) != number(fusion_line.get("qty"), 0):
            differences.append({"type": "quantity", "item": key[0], "master": master_line.get("qty"),
                                "fusion": fusion_line.get("qty"), "label": "Fusion is out of date here"})
        if normalize_description(master_line.get("description") or "") != \
                normalize_description(fusion_line.get("description") or ""):
            differences.append({"type": "description", "item": key[0],
                                "master": master_line.get("description"),
                                "fusion": fusion_line.get("description"), "label": "Fusion is out of date here"})
        if clean(master_line.get("part_number")).upper() != clean(fusion_line.get("part_number")).upper():
            differences.append({"type": "part_number", "item": key[0],
                                "master": master_line.get("part_number"),
                                "fusion": fusion_line.get("part_number"), "label": "Fusion is out of date here"})
        if normalize_description(master_line.get("material") or "") != \
                normalize_description(fusion_line.get("material") or ""):
            differences.append({"type": "material", "item": key[0],
                                "master": master_line.get("material"),
                                "fusion": fusion_line.get("material"), "label": "Fusion is out of date here"})
    return differences


def _existing_bom(con: sqlite3.Connection, code: str) -> list[dict]:
    return dict_rows(con.execute("SELECT item,qty,part_key,part_number_raw,description,material,section,notes "
                                 "FROM bom_lines WHERE assembly_code=? ORDER BY sort,id", (code,)))


def _line_match(line: dict) -> str:
    return clean(line.get("item")) or clean(line.get("part_key"))


def preview_import(path: str | Path, con: sqlite3.Connection, mode: str = "workbook",
                   assembly_code: str = "") -> dict:
    parsed = parse_import(path, mode, assembly_code)
    imported_assembly_codes = set(parsed["assemblies"]) | set(parsed["bom"])
    original_part_keys = {}
    for code, lines in parsed["bom"].items():
        original_part_keys[code] = []
        for line in lines:
            original_part_keys[code].append(line["part_key"])
            line["part_key"] = _resolve_import_part_key(
                con, line, line["part_key"], imported_assembly_codes)
    parsed["prices"] = [price for price in parsed["prices"] if not price_exists(con, price)]
    parsed["flags"] = [flag for flag in parsed["flags"] if not con.execute(
        "SELECT 1 FROM flags WHERE assembly_code=? AND item=? AND issue=?",
        (flag["assembly_code"], flag["item"], flag["issue"])).fetchone()]
    diffs = []
    for code in sorted(set(parsed["assemblies"]) | set(parsed["bom"])):
        current = con.execute("SELECT * FROM assemblies WHERE code=?", (code,)).fetchone()
        incoming = parsed["assemblies"].get(code, {"code": code, "name": code, "type": "ASSEMBLY", "revision": ""})
        old_lines = _existing_bom(con, code)
        new_lines = parsed["bom"].get(code, old_lines if mode == "workbook" and code not in parsed["bom"] else [])
        old_by = {_line_match(x): x for x in old_lines}
        new_by = {_line_match(x): x for x in new_lines}
        added = [new_by[k] for k in new_by.keys() - old_by.keys()]
        removed = [old_by[k] for k in old_by.keys() - new_by.keys()]
        changed = []
        for key in new_by.keys() & old_by.keys():
            old, new = old_by[key], new_by[key]
            changes = {}
            if float(old.get("qty") or 0) != float(new.get("qty") or 0):
                changes["qty"] = [old.get("qty"), new.get("qty")]
            if old.get("description") != new.get("description"):
                changes["description"] = [old.get("description"), new.get("description")]
            if old.get("part_key") != new.get("part_key"):
                changes["part_key"] = [old.get("part_key"), new.get("part_key")]
            if changes:
                changed.append({"key": key, "changes": changes})
        diffs.append({"code": code, "name": incoming.get("name") or code, "new_assembly": current is None,
                      "added": added, "removed": removed, "changed": changed,
                      "checked": True, "line_count": len(new_lines)})
    existing_parts = {r["key"]: dict(r) for r in con.execute("SELECT * FROM parts")}
    part_diffs = []
    incoming_parts = {part["key"]: part for part in parsed["parts"]}
    for lines in parsed["bom"].values():
        for line in lines:
            if clean(line["part_key"]).upper() in imported_assembly_codes:
                continue
            incoming_parts.setdefault(line["part_key"], {"key": line["part_key"],
                "part_number": line["part_number_raw"], "description": line["description"],
                "material": line["material"]})
    for part in incoming_parts.values():
        current = existing_parts.get(part["key"])
        changed_fields = {k: [current.get(k), v] for k, v in part.items()
                          if current and k in current and v not in ("", None) and current.get(k) != v}
        if not current or changed_fields:
            part_diffs.append({"key": part["key"], "new": current is None, "changed": changed_fields})
    new_prices, seen_prices = 0, set()
    for price in parsed["prices"]:
        signature = (price["part_key"], price["unit_cost"], clean(price.get("currency")).upper() or "AUD",
                     clean(price.get("supplier")), price.get("moq"),
                     parse_date(price.get("quote_date_raw", price.get("date"))),
                     clean(price.get("source")), clean(price.get("note")))
        if signature not in seen_prices and not price_exists(con, price):
            new_prices += 1
        seen_prices.add(signature)
    preview_id = uuid.uuid4().hex
    result = {"preview_id": preview_id, "mode": mode, "filename": Path(path).name, "assemblies": diffs,
              "parts": part_diffs, "new_prices": new_prices, "flags": parsed["flags"],
              "counts": {"assemblies": len(diffs), "parts": len(part_diffs), "prices": new_prices,
                         "lines": sum(len(item["added"]) + len(item["removed"]) + len(item["changed"])
                                      for item in diffs),
                         "flags": len(parsed["flags"])}}
    PREVIEWS[preview_id] = {"path": str(path), "parsed": parsed, "result": result, "mode": mode,
                            "original_part_keys": original_part_keys}
    return result


def preview_register_workbook(path: str | Path, con: sqlite3.Connection) -> dict:
    parsed = parse_register_workbook(path)
    plan = _register_plan(con, parsed)
    preview_id = uuid.uuid4().hex
    result = {"preview_id": preview_id, "mode": "part_register", "filename": Path(path).name,
              "counts": plan["counts"], "new_parts": plan["new_parts"],
              "new_kits_assemblies": plan["new_assemblies"], "g_filled": plan["g_filled"],
              "pb_filled": plan["pb_filled"], "drawing_refs_filled": plan["drawing_refs_filled"],
              "flags": plan["flags"], "rows": plan["rows"]}
    PREVIEWS[preview_id] = {"path": str(path), "parsed": parsed, "plan": plan,
                            "result": result, "mode": "part_register"}
    return result


def upsert_part(con: sqlite3.Connection, part: dict) -> None:
    con.execute("""INSERT INTO parts(key,part_number,g_number,description,material,classification,supplier,
                 supplier_type,hs_code,weight_kg,suggested_code,notes,updated)
                 VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)
                 ON CONFLICT(key) DO UPDATE SET
                 part_number=COALESCE(NULLIF(excluded.part_number,''),parts.part_number),
                 g_number=COALESCE(NULLIF(excluded.g_number,''),parts.g_number),
                 description=COALESCE(NULLIF(excluded.description,''),parts.description),
                 material=COALESCE(NULLIF(excluded.material,''),parts.material),
                 classification=COALESCE(NULLIF(excluded.classification,''),parts.classification),
                 supplier=COALESCE(NULLIF(excluded.supplier,''),parts.supplier),
                 supplier_type=COALESCE(NULLIF(excluded.supplier_type,''),parts.supplier_type),
                 hs_code=COALESCE(NULLIF(excluded.hs_code,''),parts.hs_code),
                 weight_kg=COALESCE(excluded.weight_kg,parts.weight_kg),
                 suggested_code=COALESCE(NULLIF(excluded.suggested_code,''),parts.suggested_code),
                 notes=COALESCE(NULLIF(excluded.notes,''),parts.notes),updated=excluded.updated""",
                tuple(part.get(k) for k in ("key", "part_number", "g_number", "description", "material",
                                            "classification", "supplier", "supplier_type", "hs_code",
                                            "weight_kg", "suggested_code", "notes")) + (now(),))


def _resolve_import_part_key(con: sqlite3.Connection, line: dict, key: str,
                             imported_assembly_codes=()) -> str:
    key = clean(key)
    assembly_codes = {clean(code).upper(): clean(code) for code in imported_assembly_codes if clean(code)}
    if key and key.upper() in assembly_codes:
        return assembly_codes[key.upper()]
    if not key or con.execute("SELECT 1 FROM assemblies WHERE upper(trim(code))=?",
                              (key.upper(),)).fetchone():
        return key
    existing = con.execute("SELECT key FROM parts WHERE upper(trim(key))=?",
                           (key.upper(),)).fetchone()
    if existing:
        return existing["key"]
    raw_pb = clean(line.get("part_number_raw"))
    if raw_pb and not _not_a_real_pb(raw_pb):
        matches = con.execute("SELECT key FROM parts WHERE upper(trim(part_number))=? ORDER BY key",
                              (raw_pb.upper(),)).fetchall()
        if len(matches) == 1:
            return matches[0]["key"]
    return key


def upsert_bom_part(con: sqlite3.Connection, assembly_code: str, line: dict, key: str) -> str:
    key = _resolve_import_part_key(con, line, key)
    if not key or con.execute("SELECT 1 FROM assemblies WHERE upper(trim(code))=?",
                              (key.upper(),)).fetchone():
        return key
    existing = con.execute("SELECT 1 FROM parts WHERE upper(trim(key))=?", (key.upper(),)).fetchone()
    if existing:
        return key
    upsert_part(con, {"key": key, "part_number": line.get("part_number_raw"), "g_number": "",
                      "description": clean(line.get("description")), "material": line.get("material"), "classification": "",
                      "supplier": "", "supplier_type": "", "hs_code": "", "weight_kg": None,
                      "suggested_code": "", "notes": ""})
    return key


def commit_import(preview_id: str, selected: list[str] | None, con: sqlite3.Connection) -> dict:
    pending = PREVIEWS.get(preview_id)
    if not pending:
        raise ValueError("Import preview has expired; upload the file again.")
    parsed, mode = pending["parsed"], pending["mode"]
    selected_set = {x.upper() for x in selected} if selected is not None else None
    codes = set(parsed["assemblies"]) | set(parsed["bom"]) | {f["assembly_code"] for f in parsed["flags"]}
    if selected_set is not None:
        codes &= selected_set
    selected_set = codes if selected_set is None else selected_set
    imported_assembly_codes = {clean(code).upper(): clean(code)
                               for code in set(parsed["assemblies"]) | set(parsed["bom"])}
    original_part_keys = pending.get("original_part_keys", {})
    raw_path = None
    source = Path(pending["path"])
    if source.exists() and not source.name.startswith(".preview_"):
        RAW.mkdir(parents=True, exist_ok=True)
        target = RAW / f"{datetime.now():%Y%m%d-%H%M%S}_{pending.get('filename', source.name)}"
        shutil.copy2(source, target)
        raw_path = str(target.relative_to(DATA))
    if selected_set or not codes:
        for part in parsed["parts"]:
            upsert_part(con, part)
    for code in codes:
        incoming = parsed["assemblies"].get(code)
        if incoming:
            old = con.execute("SELECT * FROM assemblies WHERE code=?", (code,)).fetchone()
            if old:
                con.execute("UPDATE assemblies SET name=?,type=?,revision=?,drawing_ref=?,notes=? WHERE code=?",
                            (incoming["name"], incoming["type"], incoming["revision"], incoming["drawing_ref"],
                             incoming["notes"], code))
            else:
                con.execute("INSERT INTO assemblies(code,name,type,revision,drawing_ref,notes) VALUES(?,?,?,?,?,?)",
                            tuple(incoming[k] for k in ("code", "name", "type", "revision", "drawing_ref", "notes")))
        elif not con.execute("SELECT 1 FROM assemblies WHERE code=?", (code,)).fetchone():
            con.execute("INSERT INTO assemblies(code,name,type) VALUES(?,?,'ASSEMBLY')", (code, code))
        if code in parsed["bom"]:
            for index, line in enumerate(parsed["bom"][code]):
                source_keys = original_part_keys.get(code, [])
                original_key = clean(source_keys[index]) if index < len(source_keys) else clean(line["part_key"])
                imported_code = imported_assembly_codes.get(original_key.upper())
                if imported_code:
                    line["part_key"] = imported_code
                    continue
                key = line["part_key"]
                if key and clean(key).upper() in imported_assembly_codes:
                    continue
                existing_assembly = con.execute(
                    "SELECT code FROM assemblies WHERE upper(trim(code))=?", (clean(key).upper(),)).fetchone()
                if existing_assembly:
                    line["part_key"] = existing_assembly["code"]
                    continue
                line["part_key"] = upsert_bom_part(con, code, line, key)
            con.execute("DELETE FROM bom_lines WHERE assembly_code=?", (code,))
            for i, line in enumerate(parsed["bom"][code]):
                con.execute("""INSERT INTO bom_lines(assembly_code,item,qty,part_key,part_number_raw,description,
                               material,section,notes,sort) VALUES(?,?,?,?,?,?,?,?,?,?)""",
                            (code, line["item"], line["qty"], line["part_key"], line["part_number_raw"],
                             line["description"], line["material"], line["section"], line["notes"], i))
        incoming_rev = (incoming or {}).get("revision") if mode == "workbook" else None
        if incoming_rev is not None:
            con.execute("UPDATE assemblies SET revision=? WHERE code=?", (incoming_rev, code))
        if code in selected_set:
            write_snapshot(con, code, incoming_rev, "Workbook import" if mode == "workbook" else "CAD parts list import")
    allowed = selected_set if selected_set is not None else set(codes)
    for price in parsed["prices"]:
        if not allowed or price.get("assembly_code") in allowed or price.get("part_key"):
            if con.execute("SELECT 1 FROM parts WHERE key=?", (price["part_key"],)).fetchone() and \
                    not price_exists(con, price):
                insert_part_cost(con, price["part_key"], price["unit_cost"], price["currency"],
                                 price.get("supplier", ""), price.get("moq"),
                                 price.get("quote_date_raw", price.get("date")), price.get("source", ""),
                                 price.get("note", ""))
    for flag in parsed["flags"]:
        if flag["assembly_code"] in allowed:
            con.execute("INSERT INTO flags(assembly_code,item,issue) VALUES(?,?,?)",
                        (flag["assembly_code"], flag["item"], flag["issue"]))
    con.commit()
    PREVIEWS.pop(preview_id, None)
    return {"ok": True, "assemblies": sorted(codes), "raw_path": raw_path}


def commit_register_workbook(preview_id: str, con: sqlite3.Connection) -> dict:
    pending = PREVIEWS.get(preview_id)
    if not pending or pending.get("mode") != "part_register":
        raise ValueError("Register workbook preview has expired; upload the file again.")
    plan = _register_plan(con, pending["parsed"])
    source = Path(pending["path"])
    raw_path = None
    if source.is_file():
        RAW.mkdir(parents=True, exist_ok=True)
        filename = Path(pending.get("filename") or source.name).name
        target = RAW / f"{datetime.now():%Y%m%d-%H%M%S}_{filename}"
        shutil.copy2(source, target)
        raw_path = str(target.relative_to(DATA))
    con.execute("SAVEPOINT part_register_import")
    try:
        for part in plan["new_parts"]:
            con.execute("""INSERT INTO parts(key,part_number,g_number,description,classification,updated)
                VALUES(?,?,?,?,?,?)""",
                        (part["key"], part["part_number"], part["g_number"], part["description"],
                         part["classification"], now()))
        for update in plan["updates"]:
            fields = update["fields"]
            con.execute(f"UPDATE parts SET {','.join(field+'=?' for field in fields)},updated=? WHERE key=?",
                        (*fields.values(), now(), update["key"]))
        for update in plan["assembly_updates"]:
            con.execute("UPDATE assemblies SET drawing_ref=? WHERE code=?",
                        (update["drawing_ref"], update["code"]))
        for assembly in plan["new_assemblies"]:
            con.execute("""INSERT OR IGNORE INTO assemblies(code,name,type,drawing_ref)
                VALUES(?,?,?,?)""",
                        (assembly["code"], assembly["name"], assembly["type"], assembly["drawing_ref"]))
        for flag in plan["flags"]:
            con.execute("""INSERT INTO flags(assembly_code,item,issue)
                SELECT ?,?,? WHERE NOT EXISTS (
                    SELECT 1 FROM flags WHERE assembly_code=? AND upper(item)=upper(?) AND issue=?)""",
                        (flag["assembly_code"], flag["item"], flag["issue"],
                         flag["assembly_code"], flag["item"], flag["issue"]))
        con.execute("RELEASE SAVEPOINT part_register_import")
        con.commit()
    except Exception:
        con.execute("ROLLBACK TO SAVEPOINT part_register_import")
        con.execute("RELEASE SAVEPOINT part_register_import")
        raise
    PREVIEWS.pop(preview_id, None)
    return {"ok": True, "counts": plan["counts"], "raw_path": raw_path}


def parse_price_file(path: str | Path) -> dict:
    records = []
    for _, rows in read_workbook(path):
        i, h = _sheet_data(rows, ("part number", "unit cost"), 15)
        if i is None:
            continue
        for row in rows[i + 1:]:
            pn, cost = clean(_value(row, h, "part number")), number(_value(row, h, "unit cost"))
            if not pn or cost is None:
                continue
            desc = ""
            raw_date = _value(row, h, "date")
            records.append({"part_number": pn, "part_key": part_key(pn, desc), "unit_cost": cost,
                            "currency": clean(_value(row, h, "currency")).upper() or "AUD",
                            "supplier": clean(_value(row, h, "supplier")),
                            "date": parse_date(raw_date), "quote_date_raw": clean(raw_date),
                            "moq": number(_value(row, h, "moq")),
                            "source": "Prices import", "note": ""})
    return {"prices": records}


def preview_prices(path: str | Path, con: sqlite3.Connection) -> dict:
    parsed = parse_price_file(path)
    preview_id = uuid.uuid4().hex
    matched = [p for p in parsed["prices"] if con.execute("SELECT 1 FROM parts WHERE key=?", (p["part_key"],)).fetchone()]
    result = {"preview_id": preview_id, "mode": "prices", "filename": Path(path).name,
              "matched": len(matched), "unmatched": len(parsed["prices"]) - len(matched), "prices": matched}
    PREVIEWS[preview_id] = {"path": str(path), "parsed": parsed, "result": result, "mode": "prices"}
    return result


def import_partsfinder(path: str | Path, con: sqlite3.Connection) -> dict:
    uri = f"file:{Path(path).resolve()}?mode=ro"
    source = sqlite3.connect(uri, uri=True)
    source.row_factory = sqlite3.Row
    try:
        tables = {row[0] for row in source.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if "prices" not in tables:
            raise ValueError("PartsFinder database has no prices table.")
        columns = {row[1] for row in source.execute("PRAGMA table_info(prices)")}
        if not {"key", "value"}.issubset(columns):
            raise ValueError("PartsFinder prices table does not contain key and value columns.")
        matches = []
        joins = "LEFT JOIN records r ON r.id=p.record_id" if "records" in tables else ""
        query = f"SELECT p.*,r.pb AS pb_number FROM prices p {joins} ORDER BY p.id" if joins else \
            "SELECT *,NULL AS pb_number FROM prices ORDER BY id"
        for row in source.execute(query):
            key = clean(row["pb_number"]).upper()
            if not key or not con.execute("SELECT 1 FROM parts WHERE key=?", (key,)).fetchone():
                continue
            quote_date = row["date"] if "date" in columns else ""
            matches.append({"part_key": key, "unit_cost": row["value"],
                            "currency": row["currency"] if "currency" in columns else "AUD",
                            "supplier": row["oem"] if "oem" in columns else "",
                            "moq": None, "date": parse_date(quote_date), "quote_date_raw": clean(quote_date),
                            "source": "PartsFinder", "note": row["label"] if "label" in columns else ""})
    finally:
        source.close()
    preview_id = uuid.uuid4().hex
    PREVIEWS[preview_id] = {"path": str(path), "parsed": {"prices": matches}, "mode": "prices"}
    return {"preview_id": preview_id, "matched": len(matches), "prices": matches}


def commit_prices(preview_id: str, con: sqlite3.Connection) -> dict:
    pending = PREVIEWS.get(preview_id)
    if not pending:
        raise ValueError("Price preview has expired; preview it again.")
    prices = pending["parsed"]["prices"]
    for price in prices:
        if con.execute("SELECT 1 FROM parts WHERE key=?", (price["part_key"],)).fetchone() and \
                not price_exists(con, price):
            insert_part_cost(con, price["part_key"], price["unit_cost"], price["currency"],
                             price.get("supplier", ""), price.get("moq"),
                             price.get("quote_date_raw", price.get("date")), price.get("source", ""),
                             price.get("note", ""))
    source = Path(pending["path"])
    if source.is_file() and not source.name.startswith(".preview_") and \
            source.suffix.lower() in (".xlsx", ".xlsm", ".csv"):
        RAW.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, RAW / f"{datetime.now():%Y%m%d-%H%M%S}_{pending.get('filename', source.name)}")
    con.commit()
    PREVIEWS.pop(preview_id, None)
    return {"ok": True, "imported": len(prices)}


def master_workbook_export(con: sqlite3.Connection) -> bytes:
    wb = openpyxl.Workbook()
    readme = wb.active
    readme.title = "README"
    for row in (
        ("PartsBender Master Data",),
        ("Edit the input columns and upload this workbook in DATA to preview changes before commit.",),
        ("Grey columns are calculated by the app and ignored on import.",),
        ("Parts and Assemblies hold costing inputs; BOM holds assembly lines; Flags are generated and ignored on import.",),
        ("Settings values include the Master sheet defaults and local costing controls.",),
    ):
        readme.append([safe_cell(value) for value in row])

    def add_sheet(name: str, headers: list[str], rows: list[list], calculated=()):
        sheet = wb.create_sheet(name)
        sheet.append([safe_cell(value) for value in headers])
        for row in rows:
            sheet.append([safe_cell(value) for value in row])
        sheet.freeze_panes = "A2"
        sheet.auto_filter.ref = sheet.dimensions
        for cell in sheet[1]:
            cell.font = Font(bold=True, color="FFFFFF")
            cell.fill = PatternFill("solid", fgColor="A6A6A6" if cell.value in calculated else "244B73")
            if cell.value in calculated:
                cell.comment = Comment("Calculated by the app — ignored on import.", "PartsBender")
        for col in sheet.columns:
            letter = get_column_letter(col[0].column)
            width = min(44, max(12, max((len(str(cell.value or "")) for cell in col[:150]), default=10) + 2))
            sheet.column_dimensions[letter].width = width
        return sheet

    global_settings = dict(COST_SETTINGS_DEFAULTS)
    global_settings.update({row["key"]: row["value"] for row in con.execute("SELECT key,value FROM cost_settings")})
    global_settings = {key: number(value, value) if key != "approver_initials" else clean(value)
                       for key, value in global_settings.items()}
    settings_rows = [[key, global_settings.get(key), key.replace("_", " ").capitalize()]
                     for key in sorted(COST_SETTINGS_DEFAULTS)]
    add_sheet("Settings", ["Key", "Value", "Description"], settings_rows)
    add_sheet("FX", ["Currency", "USD per 1 unit"],
              [[row["currency"], row["usd_per_unit"]] for row in
               con.execute("SELECT currency,usd_per_unit FROM fx_usd ORDER BY currency")])
    add_sheet("Destinations", ["Destination", "Key", "Value"],
              [[row["destination"], row["key"], row["value"]] for row in con.execute(
                  "SELECT destination,key,value FROM destination_overrides ORDER BY destination,key")])
    add_sheet("HS Duty", ["Destination", "HS Code", "Duty %"],
              [[row["destination"], row["hs_code"], row["duty_pct"]] for row in con.execute(
                  "SELECT destination,hs_code,duty_pct FROM hs_duty ORDER BY destination,hs_code")])
    add_sheet("Product Duty", ["Product Code", "Destination", "Duty %"],
              [[row["product_code"], row["destination"], row["duty_pct"]] for row in con.execute(
                  "SELECT product_code,destination,duty_pct FROM product_dest_duty "
                  "ORDER BY product_code,destination")])

    part_headers = [
        "Part Key", "Part Number", "G-Number", "Description", "Material", "Classification", "Supplier Type",
        "Supplier", "Suggested Code", "Unit Cost", "Currency", "Cost Date", "HS Code", "Weight kg", "Notes",
        "EXW CNY", "Tool CNY", "Tool USD override", "Tool per-unit override USD", "MOQ", "Labour hrs",
        "Markup override CNY", "EXW override USD", "Freight override USD", "Packaging USD", "Duty exempt (Y/N)",
        "Local supply (Y/N)",
        "Origin", "Origin Currency", "Origin Cost",
        "Sheet RRP AUD", "Catalogue RRP AUD", "PO override USD", "Landed checkpoint override USD", "Landed override USD",
        "Cost notes", "Image file", "PO value USD", "Total landed USD", "Landed AUD", "RRP USD",
        "Margin %", "Used in",
    ]
    part_calc = {"PO value USD", "Total landed USD", "Landed AUD", "RRP USD", "Margin %", "Used in"}
    part_rows = []
    for part in con.execute("SELECT * FROM parts ORDER BY key"):
        record = dict(part)
        cost = latest_cost(con, record["key"])
        try:
            result = evaluate_cost_product(con, record["key"], "part", "AU")
        except ValueError:
            result = {}
        image = con.execute("SELECT filename FROM images WHERE lower(code)=lower(?)", (record["key"],)).fetchone()
        used_in = con.execute("SELECT COUNT(DISTINCT assembly_code) FROM bom_lines WHERE part_key=?",
                              (record["key"],)).fetchone()[0]
        part_rows.append([
            record["key"], record.get("part_number"), record.get("g_number"), record.get("description"),
            record.get("material"), record.get("classification"), record.get("supplier_type"),
            record.get("supplier"), record.get("suggested_code"), cost["unit_cost"] if cost else None,
            cost["currency"] if cost else None, cost["date"] if cost else None, record.get("hs_code"),
            record.get("weight_kg"), record.get("notes"), record.get("exw_cny"), record.get("tool_cny"),
            record.get("tool_usd_override"), record.get("tool_unit_usd_override"), record.get("moq"),
            record.get("labour_hours"), record.get("markup_cny_override"), record.get("exw_usd_override"),
            record.get("freight_usd_override"), record.get("packaging_usd"),
            "Y" if record.get("duty_exempt") else "N", "Y" if record.get("local_supply") else "N",
            record.get("origin") or "CN", record.get("origin_currency") or "", record.get("origin_cost"),
            record.get("web_rrp_aud"), record.get("catalogue_rrp_aud"),
            record.get("po_value_usd_override"), record.get("landed_checkpoint_usd_override"),
            record.get("landed_usd_override"), record.get("cost_notes"), image["filename"] if image else None,
            result.get("po_value_usd"), "Local supply" if record.get("local_supply") else result.get("landed_usd"),
            result.get("landed_aud"),
            result.get("rrp_usd"), (result.get("web") or {}).get("margin_pct"), used_in,
        ])
    parts_sheet = add_sheet("Parts", part_headers, part_rows, part_calc)
    validation = DataValidation(type="list", formula1='"Y,N"', allow_blank=True)
    parts_sheet.add_data_validation(validation)
    if part_rows:
        validation.add(f"Z2:Z{len(part_rows) + 1}")
        validation.add(f"AA2:AA{len(part_rows) + 1}")

    assembly_headers = [
        "Code", "Name", "Type", "Revision", "Drawing Ref", "Notes", "HS Code", "Weight kg", "EXW CNY",
        "Labour hrs", "Labour+Packaging CNY", "Packaging USD", "Sheet RRP AUD", "Catalogue RRP AUD",
        "Your landed USD",
        "PO override USD", "Landed checkpoint override USD", "Local supply (Y/N)", "China price USD", "BOM roll-up USD",
        "Landed AUD", "Margin %", "Gap vs your figure %", "Duty exempt (Y/N)",
        "Origin", "Origin Currency", "Origin Cost", "Paint Hours", "Paint Rate CNY",
        "Paint Material CNY", "Paint Tools CNY",
    ]
    assembly_calc = {"China price USD", "BOM roll-up USD", "Landed AUD", "Margin %", "Gap vs your figure %"}
    assembly_rows = []
    for assembly in con.execute("SELECT * FROM assemblies ORDER BY code"):
        record = dict(assembly)
        scope = "kit" if clean(record.get("type")).upper() == "KIT" else "assembly"
        try:
            result = evaluate_cost_product(con, record["code"], scope, "AU")
        except ValueError:
            result = {}
        try:
            rollup = evaluate_cost_product(con, record["code"], "assembly_bom", "AU")
        except ValueError:
            rollup = {}
        assembly_rows.append([
            record["code"], record.get("name"), record.get("type"), record.get("revision"),
            record.get("drawing_ref"), record.get("notes"), record.get("hs_code"), record.get("weight_kg"),
            record.get("exw_cny"), record.get("labour_hours"), record.get("labour_cny"),
            record.get("packaging_usd"), record.get("web_rrp_aud"), record.get("catalogue_rrp_aud"),
            record.get("reference_landed_usd"),
            record.get("po_value_usd_override"), record.get("landed_checkpoint_usd_override"),
            "Y" if record.get("local_supply") else "N",
            result.get("po_value_usd"), rollup.get("landed_usd"), result.get("landed_aud"),
            (result.get("web") or {}).get("margin_pct"), result.get("gap_pct"),
            "Y" if record.get("duty_exempt") else "N",
            record.get("origin") or "CN", record.get("origin_currency") or "", record.get("origin_cost"),
            record.get("paint_hours") or 0, record.get("paint_rate_cny") or 0,
            record.get("paint_material_cny") or 0, record.get("paint_tools_cny") or 0,
        ])
    add_sheet("Assemblies", assembly_headers, assembly_rows, assembly_calc)

    bom_rows = []
    for row in con.execute("""SELECT b.assembly_code,b.item,b.qty,b.part_key,
            COALESCE(NULLIF(p.part_number,''),NULLIF(b.part_number_raw,''),b.part_key),b.part_number_raw,
            b.description,b.material,b.section,b.notes,b.sort FROM bom_lines b
            LEFT JOIN parts p ON p.key=b.part_key ORDER BY b.assembly_code,b.sort,b.id"""):
        bom_rows.append(list(row))
    add_sheet("BOM", ["Assembly Code", "Item", "Qty", "Part Key", "Part Number", "Part Number Raw",
                      "Description", "Material", "Section", "Notes", "Sort"], bom_rows)
    flag_rows = [[row["assembly_code"], row["item"], row["issue"]] for row in con.execute(
        "SELECT assembly_code,item,issue FROM flags WHERE resolved=0 ORDER BY assembly_code,id")]
    flag_rows.extend([[finding["code"], finding["item"], finding["message"]]
                      for finding in bom_check(con, show_accepted=False)])
    add_sheet("Flags", ["Assembly Code", "Item", "Issue"], flag_rows)
    for sheet in wb.worksheets:
        sheet.page_setup.orientation = "landscape"
        sheet.page_setup.fitToWidth = 1
        sheet.sheet_properties.pageSetUpPr.fitToPage = True
    output = io.BytesIO()
    sanitize_workbook(wb)
    wb.save(output)
    return output.getvalue()


def workbook_export(con: sqlite3.Connection, order: dict[str, float] | None = None) -> bytes:
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Assemblies"
    ws.append(["Code", "Name", "Type", "Revision", "Drawing Ref", "Notes"])
    for row in con.execute("SELECT code,name,type,revision,drawing_ref,notes FROM assemblies ORDER BY code"):
        ws.append(list(row))
    ws = wb.create_sheet("BOM")
    ws.append(["Assembly Code", "Item", "Qty", "Part Number", "Description", "Material", "Section", "Notes"])
    for row in con.execute("""SELECT b.assembly_code,b.item,b.qty,
                              COALESCE(NULLIF(p.part_number,''),NULLIF(b.part_number_raw,''),b.part_key),
                              b.description,b.material,b.section,b.notes FROM bom_lines b
                              LEFT JOIN parts p ON p.key=b.part_key ORDER BY b.assembly_code,b.sort,b.id"""):
        ws.append(list(row))
    ws = wb.create_sheet("Parts")
    ws.append(["Part Number", "G-Number", "Description", "Material", "Classification", "Supplier Type",
               "Supplier", "Suggested Code", "Unit Cost", "Currency", "Cost Date", "HS Code", "Weight kg", "Notes"])
    for part in con.execute("SELECT * FROM parts ORDER BY key"):
        cost = latest_cost(con, part["key"])
        ws.append([part["part_number"] or ("HARDWARE" if part["key"].startswith("HW:") else part["key"]),
                   part["g_number"], part["description"], part["material"], part["classification"],
                   part["supplier_type"], part["supplier"], part["suggested_code"],
                   cost["unit_cost"] if cost else None, cost["currency"] if cost else None,
                   cost["date"] if cost else None, part["hs_code"], part["weight_kg"], part["notes"]])
    ws = wb.create_sheet("Flags")
    ws.append(["Assembly Code", "Item", "Issue"])
    for row in con.execute("SELECT assembly_code,item,issue FROM flags ORDER BY assembly_code,id"):
        ws.append(list(row))
    for sheet in wb.worksheets:
        sheet.freeze_panes = "A2"
        sheet.auto_filter.ref = sheet.dimensions
        for cell in sheet[1]:
            cell.font = Font(bold=True, color="FFFFFF")
            cell.fill = PatternFill("solid", fgColor="244B73")
        for col in sheet.columns:
            letter = get_column_letter(col[0].column)
            width = min(48, max(12, max((len(str(c.value or "")) for c in col[:100]), default=10) + 2))
            sheet.column_dimensions[letter].width = width
        sheet.page_setup.orientation = "landscape"
        sheet.page_setup.fitToWidth = 1
        sheet.sheet_properties.pageSetUpPr.fitToPage = True
        output = io.BytesIO()
        sanitize_workbook(wb)
    wb.save(output)
    return output.getvalue()


def detect_import_mode(path: str | Path, requested: str = "workbook") -> str:
    requested = clean(requested).lower()
    if requested in ("prices", "cad", "cost_workbook", "part_register"):
        return requested
    if Path(path).suffix.lower() in (".xlsx", ".xlsm"):
        workbook = openpyxl.load_workbook(path, read_only=True, data_only=True)
        try:
            names = set(workbook.sheetnames)
            if any(_register_header_indices(next(sheet.iter_rows(
                    min_row=1, max_row=1, values_only=True), ())) for sheet in workbook.worksheets):
                return "part_register"
        finally:
            workbook.close()
        if "Settings" in names:
            return "master_data"
        if "Master" in names:
            return "cost_workbook"
        if {"Assemblies", "BOM"}.issubset(names):
            return "workbook"
    return "cad" if Path(path).suffix.lower() == ".csv" else "workbook"


def parse_master_workbook(path: str | Path, con: sqlite3.Connection) -> dict:
    workbook = openpyxl.load_workbook(path, data_only=True, read_only=True)

    def table(name):
        if name not in workbook.sheetnames:
            return [], []
        rows = list(workbook[name].iter_rows(values_only=True))
        header_row = next((index for index, row in enumerate(rows) if any(clean(value) for value in row)), None)
        if header_row is None:
            return [], []
        headers = _headers(rows[header_row])
        return headers, rows[header_row + 1:]

    def value(row, headers, *names):
        return _value(row, headers, *names)

    def yes(value):
        return int(clean(value).upper() in ("Y", "YES", "TRUE", "1"))

    def present(headers, aliases):
        return {field for field, names in aliases.items() if any(name in headers for name in names)}

    parsed = {"parts": [], "assemblies": [], "bom": [], "settings": {}, "fx": [], "destinations": [],
              "hs_duty": [], "product_dest_duty": []}
    try:
        headers, rows = table("Parts")
        part_aliases = {
        "part_number": ("part number",), "g_number": ("g-number", "g number"),
            "origin": ("origin",), "origin_currency": ("origin currency",), "origin_cost": ("origin cost",),
            "description": ("description",), "material": ("material",),
            "classification": ("classification",), "supplier_type": ("supplier type",),
            "supplier": ("supplier",), "suggested_code": ("suggested code",),
            "hs_code": ("hs code",), "weight_kg": ("weight kg",), "notes": ("notes",),
            "exw_cny": ("exw cny",), "tool_cny": ("tool cny",),
            "tool_usd_override": ("tool usd override",),
            "tool_unit_usd_override": ("tool per-unit override usd",),
            "moq": ("moq",), "labour_hours": ("labour hrs", "labour hours"),
            "markup_cny_override": ("markup override cny",),
            "exw_usd_override": ("exw override usd",),
            "freight_usd_override": ("freight override usd",),
            "packaging_usd": ("packaging usd",), "duty_exempt": ("duty exempt (y/n)", "duty exempt"),
            "local_supply": ("local supply (y/n)", "local supply"),
            "web_rrp_aud": ("sheet rrp aud", "web rrp aud"),
            "catalogue_rrp_aud": ("catalogue rrp aud",),
            "po_value_usd_override": ("po override usd",),
            "landed_checkpoint_usd_override": ("landed checkpoint override usd",),
            "landed_usd_override": ("landed override usd",), "cost_notes": ("cost notes",),
        }
        part_fields_present = present(headers, part_aliases)
        for row in rows:
            part_number = clean(value(row, headers, "part number"))
            g_number = clean(value(row, headers, "g-number", "g number")).upper()
            part_key_value = clean(value(row, headers, "part key"))
            if not part_number and not g_number and not part_key_value:
                continue
            key = part_key_value or g_number or part_key(part_number, clean(value(row, headers, "description")))
            unit_cost = number(value(row, headers, "unit cost"))
            part = {
                "key": key, "part_number": part_number, "g_number": g_number,
                "origin": clean(value(row, headers, "origin")).upper() or "CN",
                "origin_currency": clean(value(row, headers, "origin currency")).upper(),
                "origin_cost": number(value(row, headers, "origin cost")),
                "description": clean(value(row, headers, "description")),
                "material": clean(value(row, headers, "material")),
                "classification": clean(value(row, headers, "classification")),
                "supplier_type": clean(value(row, headers, "supplier type")),
                "supplier": clean(value(row, headers, "supplier")),
                "suggested_code": clean(value(row, headers, "suggested code")),
                "hs_code": clean(value(row, headers, "hs code")),
                "weight_kg": number(value(row, headers, "weight kg")),
                "notes": clean(value(row, headers, "notes")),
                "exw_cny": number(value(row, headers, "exw cny")),
                "tool_cny": number(value(row, headers, "tool cny")),
                "tool_usd_override": number(value(row, headers, "tool usd override")),
                "tool_unit_usd_override": number(value(row, headers, "tool per-unit override usd")),
                "moq": number(value(row, headers, "moq")),
                "labour_hours": number(value(row, headers, "labour hrs", "labour hours")),
                "markup_cny_override": number(value(row, headers, "markup override cny")),
                "exw_usd_override": number(value(row, headers, "exw override usd")),
                "freight_usd_override": number(value(row, headers, "freight override usd")),
                "packaging_usd": number(value(row, headers, "packaging usd")),
                "duty_exempt": yes(value(row, headers, "duty exempt (y/n)", "duty exempt")),
                "local_supply": yes(value(row, headers, "local supply (y/n)", "local supply")),
                "web_rrp_aud": number(value(row, headers, "sheet rrp aud", "web rrp aud")),
                "catalogue_rrp_aud": number(value(row, headers, "catalogue rrp aud")),
                "po_value_usd_override": number(value(row, headers, "po override usd")),
                "landed_checkpoint_usd_override": number(value(row, headers, "landed checkpoint override usd")),
                "landed_usd_override": number(value(row, headers, "landed override usd")),
                "cost_notes": clean(value(row, headers, "cost notes")),
                "_provided_fields": part_fields_present,
            }
            if unit_cost is not None:
                part["quote"] = {"unit_cost": unit_cost,
                                 "currency": clean(value(row, headers, "currency")).upper() or "AUD",
                                 "supplier": clean(value(row, headers, "supplier")),
                                 "date": parse_date(value(row, headers, "cost date")),
                                 "source": "Master workbook"}
            parsed["parts"].append(part)

        headers, rows = table("Assemblies")
        assembly_aliases = {
            "name": ("name",), "type": ("type",), "revision": ("revision",),
            "drawing_ref": ("drawing ref",), "notes": ("notes",), "hs_code": ("hs code",),
            "weight_kg": ("weight kg",), "exw_cny": ("exw cny",),
            "labour_hours": ("labour hrs",), "labour_cny": ("labour+packaging cny",),
            "packaging_usd": ("packaging usd",), "web_rrp_aud": ("sheet rrp aud", "web rrp aud"),
            "catalogue_rrp_aud": ("catalogue rrp aud",), "reference_landed_usd": ("your landed usd",),
            "po_value_usd_override": ("po override usd",),
            "landed_checkpoint_usd_override": ("landed checkpoint override usd",),
            "local_supply": ("local supply (y/n)", "local supply"),
            "duty_exempt": ("duty exempt (y/n)", "duty exempt"),
            "origin": ("origin",), "origin_currency": ("origin currency",), "origin_cost": ("origin cost",),
            "paint_hours": ("paint hours",), "paint_rate_cny": ("paint rate cny",),
            "paint_material_cny": ("paint material cny",), "paint_tools_cny": ("paint tools cny",),
        }
        assembly_fields_present = present(headers, assembly_aliases)
        for row in rows:
            code = clean(value(row, headers, "code")).upper()
            if not code:
                continue
            parsed["assemblies"].append({
                "code": code, "name": clean(value(row, headers, "name")),
                "type": clean(value(row, headers, "type")).upper() or "ASSEMBLY",
                "revision": clean(value(row, headers, "revision")),
                "drawing_ref": clean(value(row, headers, "drawing ref")),
                "notes": clean(value(row, headers, "notes")), "hs_code": clean(value(row, headers, "hs code")),
                "weight_kg": number(value(row, headers, "weight kg")),
                "exw_cny": number(value(row, headers, "exw cny")),
                "labour_hours": number(value(row, headers, "labour hrs")),
                "labour_cny": number(value(row, headers, "labour+packaging cny")),
                "packaging_usd": number(value(row, headers, "packaging usd")),
                "web_rrp_aud": number(value(row, headers, "sheet rrp aud", "web rrp aud")),
                "catalogue_rrp_aud": number(value(row, headers, "catalogue rrp aud")),
                "reference_landed_usd": number(value(row, headers, "your landed usd")),
                "po_value_usd_override": number(value(row, headers, "po override usd")),
                "landed_checkpoint_usd_override": number(value(row, headers, "landed checkpoint override usd")),
                "local_supply": yes(value(row, headers, "local supply (y/n)", "local supply")),
                "duty_exempt": yes(value(row, headers, "duty exempt (y/n)", "duty exempt")),
                "origin": clean(value(row, headers, "origin")).upper() or "CN",
                "origin_currency": clean(value(row, headers, "origin currency")).upper(),
                "origin_cost": number(value(row, headers, "origin cost")),
                "paint_hours": number(value(row, headers, "paint hours"), 0) or 0,
                "paint_rate_cny": number(value(row, headers, "paint rate cny"), 0) or 0,
                "paint_material_cny": number(value(row, headers, "paint material cny"), 0) or 0,
                "paint_tools_cny": number(value(row, headers, "paint tools cny"), 0) or 0,
                "_provided_fields": assembly_fields_present,
            })

        imported_part_aliases = defaultdict(set)
        for part in parsed["parts"]:
            for alias in (part.get("key"), part.get("part_number"), part.get("g_number")):
                if clean(alias):
                    imported_part_aliases[clean(alias).upper()].add(part["key"])

        def imported_part_key(alias):
            matches = imported_part_aliases.get(clean(alias).upper(), set())
            return next(iter(matches)) if len(matches) == 1 else None

        headers, rows = table("BOM")
        default_sort = defaultdict(int)
        for row in rows:
            code = clean(value(row, headers, "assembly code")).upper()
            if not code or not clean(value(row, headers, "item")) and not clean(value(row, headers, "part number")):
                continue
            bom_part_key = clean(value(row, headers, "part key")).upper()
            part_number = clean(value(row, headers, "part number")).upper()
            raw_part_number = clean(value(row, headers, "part number raw")) \
                if "part number raw" in headers else part_number
            description = clean(value(row, headers, "description")).upper()
            part = None
            key = ""
            if bom_part_key:
                part = con.execute("SELECT key FROM parts WHERE upper(key)=?", (bom_part_key,)).fetchone()
                key = part["key"] if part else imported_part_key(bom_part_key) or ""
            if not key and part_number:
                part = con.execute("""SELECT key FROM parts WHERE upper(key)=? OR upper(g_number)=?
                                      OR upper(part_number)=? ORDER BY CASE WHEN upper(description)=? THEN 0
                                      WHEN upper(g_number)=? THEN 1 WHEN upper(key)=? THEN 2 ELSE 3 END LIMIT 1""",
                                   (part_number, part_number, part_number, description, part_number, part_number)).fetchone()
                key = part["key"] if part else imported_part_key(part_number) or ""
            if not key:
                key = bom_part_key or part_number or ""
            sort_value = number(value(row, headers, "sort"))
            if sort_value is None:
                sort_value = default_sort[code]
            sort_value = int(sort_value)
            default_sort[code] = max(default_sort[code], sort_value + 1)
            parsed["bom"].append({"assembly_code": code, "item": clean(value(row, headers, "item")),
                "qty": number(value(row, headers, "qty"), 0) or 0, "part_key": key,
                "part_key_explicit": bool(bom_part_key),
                "part_number_raw": raw_part_number, "description": clean(value(row, headers, "description")),
                "material": clean(value(row, headers, "material")), "section": clean(value(row, headers, "section")) or "BUILD",
                "notes": clean(value(row, headers, "notes")), "sort": sort_value})

        headers, rows = table("Settings")
        parsed["settings"] = {clean(value(row, headers, "key")): value(row, headers, "value")
                              for row in rows if clean(value(row, headers, "key")) in COST_SETTINGS_DEFAULTS}
        headers, rows = table("FX")
        parsed["fx"] = [{"currency": clean(value(row, headers, "currency")).upper(),
                         "usd_per_unit": number(value(row, headers, "usd per 1 unit"))}
                        for row in rows if clean(value(row, headers, "currency"))]
        headers, rows = table("Destinations")
        parsed["destinations"] = [{"destination": clean(value(row, headers, "destination")).upper(),
                                   "key": clean(value(row, headers, "key")),
                                   "value": value(row, headers, "value")}
                                  for row in rows if clean(value(row, headers, "destination")) and
                                  clean(value(row, headers, "key"))]
        headers, rows = table("HS Duty")
        parsed["hs_duty"] = [{"destination": clean(value(row, headers, "destination")).upper(),
                              "hs_code": clean(value(row, headers, "hs code")),
                              "duty_pct": number(value(row, headers, "duty %"))}
                             for row in rows if clean(value(row, headers, "destination")) and
                             clean(value(row, headers, "hs code"))]
        headers, rows = table("Product Duty")
        parsed["product_dest_duty"] = [{"product_code": clean(value(row, headers, "product code")),
                                        "destination": clean(value(row, headers, "destination")).upper(),
                                        "duty_pct": number(value(row, headers, "duty %"))}
                                       for row in rows if clean(value(row, headers, "product code")) and
                                       clean(value(row, headers, "destination"))]
    finally:
        workbook.close()
    return parsed


def preview_master_workbook(path: str | Path, con: sqlite3.Connection) -> dict:
    parsed = parse_master_workbook(path, con)
    changes = []

    def compare(table, key, incoming, existing, fields):
        changed = []
        provided_fields = incoming.get("_provided_fields")
        for field in fields:
            if provided_fields is not None and field not in provided_fields:
                continue
            new = incoming.get(field)
            old = existing.get(field) if existing else None
            if isinstance(new, (int, float)) or isinstance(old, (int, float)):
                equal = number(old) == number(new) or (number(old) is not None and number(new) is not None and
                                                       math.isclose(number(old), number(new), abs_tol=1e-9))
            else:
                equal = clean(old) == clean(new)
            if not equal:
                changed.append({"field": field, "old": old, "new": new})
        if changed:
            changes.append({"table": table, "key": key, "changes": changed})

    part_fields = tuple(field for field in parsed["parts"][0]
                        if field not in ("key", "quote", "_provided_fields")) \
        if parsed["parts"] else ()
    for part in parsed["parts"]:
        existing = con.execute("SELECT * FROM parts WHERE key=?", (part["key"],)).fetchone()
        compare("parts", part["key"], part, dict(existing) if existing else None, part_fields)
        if part.get("quote") and not price_exists(con, {"part_key": part["key"], **part["quote"]}):
            changes.append({"table": "part_costs", "key": part["key"], "changes": [{"field": "quote"}]})
    assembly_fields = tuple(field for field in parsed["assemblies"][0]
                            if field not in ("code", "_provided_fields")) \
        if parsed["assemblies"] else ()
    for assembly in parsed["assemblies"]:
        existing = con.execute("SELECT * FROM assemblies WHERE code=?", (assembly["code"],)).fetchone()
        compare("assemblies", assembly["code"], assembly, dict(existing) if existing else None, assembly_fields)
    current_bom = dict_rows(con.execute("""SELECT assembly_code,item,qty,part_key,part_number_raw,description,material,section,notes,sort
                                           FROM bom_lines ORDER BY assembly_code,sort,id"""))
    expected_bom = parsed["bom"]
    if len(current_bom) != len(expected_bom):
        changes.append({"table": "bom_lines", "key": "BOM", "changes": [{"field": "rows",
                         "old": len(current_bom), "new": len(expected_bom)}]})
    else:
        for index, (old, new) in enumerate(zip(current_bom, expected_bom)):
            diff = [{"field": field, "old": old.get(field), "new": new.get(field)}
                    for field in ("assembly_code", "item", "qty", "part_key", "part_number_raw",
                                  "description", "material", "section", "notes", "sort")
                    if (number(old.get(field)) != number(new.get(field)) if field in ("qty", "sort") else
                        clean(old.get(field)) != clean(new.get(field)))]
            if diff:
                changes.append({"table": "bom_lines", "key": str(index + 1), "changes": diff})
    for key, new in parsed["settings"].items():
        old = con.execute("SELECT value FROM cost_settings WHERE key=?", (key,)).fetchone()
        if clean(old["value"] if old else COST_SETTINGS_DEFAULTS.get(key)) != clean(new):
            changes.append({"table": "cost_settings", "key": key, "changes": [{"field": "value",
                             "old": old["value"] if old else COST_SETTINGS_DEFAULTS.get(key), "new": new}]})
    for item in parsed["fx"]:
        old = con.execute("SELECT usd_per_unit FROM fx_usd WHERE currency=?", (item["currency"],)).fetchone()
        old_rate = number(old["usd_per_unit"] if old else None)
        new_rate = number(item["usd_per_unit"])
        if old_rate is None or new_rate is None or not math.isclose(old_rate, new_rate, rel_tol=0, abs_tol=1e-9):
            changes.append({"table": "fx_usd", "key": item["currency"], "changes": [{"field": "usd_per_unit"}]})
    for item in parsed["destinations"]:
        old = con.execute("SELECT value FROM destination_overrides WHERE destination=? AND key=?",
                          (item["destination"], item["key"])).fetchone()
        if clean(old["value"] if old else "") != clean(item["value"]):
            changes.append({"table": "destination_overrides",
                            "key": f'{item["destination"]}:{item["key"]}', "changes": [{"field": "value"}]})
    for item in parsed.get("hs_duty", []):
        old = con.execute("SELECT duty_pct FROM hs_duty WHERE destination=? AND hs_code=?",
                          (item["destination"], item["hs_code"])).fetchone()
        if number(old["duty_pct"] if old else None) != number(item["duty_pct"]):
            changes.append({"table": "hs_duty", "key": f'{item["destination"]}:{item["hs_code"]}',
                            "changes": [{"field": "duty_pct"}]})
    for item in parsed.get("product_dest_duty", []):
        old = con.execute("SELECT duty_pct FROM product_dest_duty WHERE product_code=? AND destination=?",
                          (item["product_code"], item["destination"])).fetchone()
        if number(old["duty_pct"] if old else None) != number(item["duty_pct"]):
            changes.append({"table": "product_dest_duty",
                            "key": f'{item["product_code"]}:{item["destination"]}',
                            "changes": [{"field": "duty_pct"}]})
    preview_id = uuid.uuid4().hex
    PREVIEWS[preview_id] = {"path": str(path), "parsed": parsed, "mode": "master_data",
                            "changes": changes}
    by_table = {table: sum(1 for row in changes if row["table"] == table)
                for table in ("parts", "part_costs", "assemblies", "bom_lines", "cost_settings", "fx_usd",
                              "destination_overrides", "hs_duty", "product_dest_duty")}
    return {"preview_id": preview_id, "mode": "master_data", "filename": Path(path).name,
            "changes": changes, "counts": {**by_table, "changed": sum(len(row["changes"]) for row in changes)}}


def commit_master_workbook(preview_id: str, con: sqlite3.Connection) -> dict:
    pending = PREVIEWS.get(preview_id)
    if not pending or pending.get("mode") != "master_data":
        raise ValueError("Master workbook preview has expired; upload the file again.")
    parsed = pending["parsed"]
    con.execute("SAVEPOINT master_workbook_import")
    try:
        part_fields = tuple(field for field in parsed["parts"][0]
                            if field not in ("key", "quote", "_provided_fields")) \
            if parsed["parts"] else ()
        for part in parsed["parts"]:
            base_fields = ("part_number", "g_number", "description", "material", "classification", "supplier",
                           "supplier_type", "hs_code", "weight_kg", "suggested_code", "notes")
            candidates = tuple(dict.fromkeys((*base_fields, *part_fields)))
            provided_fields = part.get("_provided_fields", set(candidates))
            fields = tuple(field for field in candidates if field in provided_fields)
            values = {field: part.get(field) for field in fields}
            existing = con.execute("SELECT key FROM parts WHERE key=?", (part["key"],)).fetchone()
            if existing:
                if fields:
                    con.execute(f"UPDATE parts SET {','.join(field+'=?' for field in fields)},updated=? WHERE key=?",
                                (*[values[field] for field in fields], now(), part["key"]))
            else:
                cols = ("key", *fields, "updated")
                con.execute(f"INSERT INTO parts({','.join(cols)}) VALUES({','.join('?' for _ in cols)})",
                            (part["key"], *[values[field] for field in fields], now()))
            quote = part.get("quote")
            if quote and not price_exists(con, {"part_key": part["key"], **quote}):
                insert_part_cost(con, part["key"], quote["unit_cost"], quote["currency"], quote["supplier"],
                                 None, quote["date"], quote["source"])
        assembly_fields = ("name", "type", "revision", "drawing_ref", "notes", "hs_code", "weight_kg",
                           "exw_cny", "labour_hours", "labour_cny", "packaging_usd", "web_rrp_aud",
                           "catalogue_rrp_aud",
                           "reference_landed_usd", "po_value_usd_override", "landed_checkpoint_usd_override",
                           "duty_exempt", "local_supply", "origin", "origin_currency", "origin_cost",
                           "paint_hours", "paint_rate_cny", "paint_material_cny", "paint_tools_cny")
        for assembly in parsed["assemblies"]:
            existing = con.execute("SELECT code FROM assemblies WHERE code=?", (assembly["code"],)).fetchone()
            provided_fields = assembly.get("_provided_fields", set(assembly_fields))
            fields = tuple(field for field in assembly_fields if field in provided_fields)
            values = [assembly.get(field) for field in fields]
            if existing:
                if fields:
                    con.execute(f"UPDATE assemblies SET {','.join(field+'=?' for field in fields)} WHERE code=?",
                                (*values, assembly["code"]))
            else:
                columns = ("code", *fields)
                con.execute(f"INSERT INTO assemblies({','.join(columns)}) VALUES({','.join('?' for _ in columns)})",
                            (assembly["code"], *values))
        incoming_bom = parsed["bom"]
        current_bom = dict_rows(con.execute("""SELECT assembly_code,item,qty,part_key,part_number_raw,description,material,section,notes,sort
                                               FROM bom_lines ORDER BY assembly_code,sort,id"""))
        if len(current_bom) != len(incoming_bom) or any(
                any((number(a.get(k)) != number(b.get(k)) if k in ("qty", "sort") else
                     clean(a.get(k)) != clean(b.get(k))) for k in
                    ("assembly_code", "item", "qty", "part_key", "part_number_raw", "description",
                     "material", "section", "notes", "sort"))
                for a, b in zip(current_bom, incoming_bom)):
            con.execute("DELETE FROM bom_lines")
            for index, line in enumerate(incoming_bom):
                if line["part_key"] and not line.get("part_key_explicit") \
                        and not con.execute("SELECT 1 FROM parts WHERE key=?", (line["part_key"],)).fetchone() \
                        and not con.execute("SELECT 1 FROM assemblies WHERE code=?", (line["part_key"],)).fetchone():
                    line["part_key"] = upsert_bom_part(con, line["assembly_code"], line, line["part_key"])
                con.execute("""INSERT INTO bom_lines(assembly_code,item,qty,part_key,part_number_raw,description,
                    material,section,notes,sort) VALUES(?,?,?,?,?,?,?,?,?,?)""",
                    (line["assembly_code"], line["item"], line["qty"], line["part_key"], line["part_number_raw"],
                     line["description"], line["material"], line["section"], line["notes"], line["sort"]))
        for key, value in parsed["settings"].items():
            if key in COST_SETTINGS_DEFAULTS:
                con.execute("INSERT INTO cost_settings(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                            (key, str(value)))
        for item in parsed["fx"]:
            if item["currency"] and item["usd_per_unit"] is not None:
                con.execute("""INSERT INTO fx_usd(currency,usd_per_unit,updated) VALUES(?,?,?)
                    ON CONFLICT(currency) DO UPDATE SET usd_per_unit=excluded.usd_per_unit,updated=excluded.updated""",
                    (item["currency"], item["usd_per_unit"], now()))
        for item in parsed["destinations"]:
            con.execute("""INSERT INTO destination_overrides(destination,key,value) VALUES(?,?,?)
                ON CONFLICT(destination,key) DO UPDATE SET value=excluded.value""",
                (item["destination"], item["key"], str(item["value"])))
        for item in parsed.get("hs_duty", []):
            if item["duty_pct"] is not None:
                con.execute("""INSERT INTO hs_duty(destination,hs_code,duty_pct) VALUES(?,?,?)
                    ON CONFLICT(destination,hs_code) DO UPDATE SET duty_pct=excluded.duty_pct""",
                    (item["destination"], item["hs_code"], item["duty_pct"]))
        for item in parsed.get("product_dest_duty", []):
            if item["duty_pct"] is not None:
                con.execute("""INSERT INTO product_dest_duty(product_code,destination,duty_pct) VALUES(?,?,?)
                    ON CONFLICT(product_code,destination) DO UPDATE SET duty_pct=excluded.duty_pct""",
                    (item["product_code"], item["destination"], item["duty_pct"]))
        con.execute("RELEASE master_workbook_import")
        con.commit()
    except Exception:
        con.execute("ROLLBACK TO master_workbook_import")
        con.execute("RELEASE master_workbook_import")
        raise
    PREVIEWS.pop(preview_id, None)
    return {"ok": True, "changed": pending.get("changes", [])}


def _assembly_revision(con: sqlite3.Connection, code: str) -> str:
    row = con.execute("SELECT revision FROM assemblies WHERE code=?", (code,)).fetchone()
    return clean(row["revision"]) if row else "Unrevised"


def drawing_table_export(con: sqlite3.Connection, code: str, export_format: str = "xlsx") -> bytes:
    assembly = con.execute("SELECT revision FROM assemblies WHERE code=?", (code,)).fetchone()
    if not assembly:
        raise ValueError("assembly not found")
    headers = ["Item", "Qty", "Part Number", "Description", "Material"]
    rows = dict_rows(con.execute("""SELECT b.item,b.qty,COALESCE(NULLIF(p.part_number,''),b.part_number_raw)
                                   AS part_number,b.description,b.material FROM bom_lines b LEFT JOIN parts p
                                   ON p.key=b.part_key WHERE b.assembly_code=? ORDER BY b.sort,b.id""", (code,)))
    date = datetime.now().strftime("%Y-%m-%d")
    if export_format.lower() == "csv":
        output = io.StringIO(newline="")
        writer = csv.writer(output)
        writer.writerow([safe_cell(value) for value in
                         ("Assembly", code, "Revision", assembly["revision"], "Date", date)])
        writer.writerow([safe_cell(value) for value in headers])
        writer.writerows([[safe_cell(row.get(key.lower().replace(" ", "_"))) for key in
                           ("Item", "Qty", "Part Number", "Description", "Material")] for row in rows])
        return output.getvalue().encode("utf-8-sig")
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Drawing Table"
    ws.append(["Assembly", code, "Revision", assembly["revision"], "Date", date])
    ws.append(headers)
    for row in rows:
        ws.append([row["item"], row["qty"], row["part_number"], row["description"], row["material"]])
    ws.freeze_panes = "A3"
    ws.page_setup.orientation = "landscape"
    ws.page_setup.fitToWidth = 1
    ws.sheet_properties.pageSetUpPr.fitToPage = True
    output = io.BytesIO()
    sanitize_workbook(wb)
    wb.save(output)
    return output.getvalue()


def order_workbook(con: sqlite3.Connection, order: dict[str, float], overage_pct: float = 0,
                   ref: str = "", recipient: str = "China") -> bytes:
    exported = datetime.now().strftime("%Y-%m-%d")
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Order"
    ws.append([f"PB-Order {ref} · {recipient} · exported {exported}"])
    ws.append(["Assembly / 组件", "Name / 名称", "Revision / 版本", "Qty / 数量"])
    ordered = []
    for code, qty in order.items():
        assembly = con.execute("SELECT * FROM assemblies WHERE code=?", (code,)).fetchone()
        if assembly:
            ordered.append((code, float(qty), assembly))
            ws.append([code, assembly["name"], assembly["revision"], qty])
    headers = ["Part Number / 零件号", "G-Number / 内部编号", "Description / 描述", "Material / 材料",
               "Supplier / 供应商", "Qty / 数量", "Total Qty / 总数量", "Used in / 用于",
               "Unit Cost / 单价", "Ext Cost / 总价", "Section / 类别"]
    combined = {}
    all_flags = []
    for code, order_qty, assembly in ordered:
        for line in explode_bom(con, code):
            key = line["part_key"]
            row = combined.setdefault(key, {"line": line, "qty": 0.0, "used": []})
            row["qty"] += line["qty"] * order_qty
            row["used"].append(f"{code} {line['qty']:g}×{order_qty:g}={line['qty'] * order_qty:g}")
        for child_code in _assembly_tree(con, code):
            all_flags.extend(dict_rows(con.execute(
                "SELECT assembly_code,item,issue FROM flags WHERE resolved=0 AND assembly_code=?", (child_code,))))
    ws = wb.create_sheet("Combined BOM")
    ws.append([f"PB-Order {ref} · {recipient} · exported {exported}"])
    ws.append(headers)
    for key, record in sorted(combined.items(), key=lambda item: (
            item[1]["line"]["section"] or "BUILD", item[1]["line"]["part_number"] or "",
            item[1]["line"]["description"] or "")):
        line, qty = record["line"], record["qty"]
        part = con.execute("SELECT classification FROM parts WHERE key=?", (key,)).fetchone()
        qty = hardware_qty(qty, key, part["classification"] if part else None, overage_pct)
        cost = cost_aud(con, line["unit_cost"], line["currency"])
        ws.append([line["part_number"], line["g_number"], line["description"], line["material"], line["supplier"],
                   qty, qty, "; ".join(record["used"]), cost, qty * cost if cost is not None else None, line["section"]])
    for code, order_qty, assembly in ordered:
        title = re.sub(r"[\\/*?:\[\]]", "_", code)[:31] or "Assembly"
        base_title, suffix = title, 2
        while title in wb.sheetnames:
            title = f"{base_title[:27]}-{suffix}"
            suffix += 1
        ws = wb.create_sheet(title)
        ws.append([f"{code} · Rev {assembly['revision']} · BOM hash {assembly_bom_hash(con, code)[:8]} · "
                   f"exported {exported}"])
        ws.append(["Assembly / 组件", "Revision / 版本", "Item / 序号", *headers])
        for line in explode_bom(con, code):
            part = con.execute("SELECT classification FROM parts WHERE key=?", (line["part_key"],)).fetchone()
            qty = hardware_qty(line["qty"] * order_qty, line["part_key"],
                               part["classification"] if part else None, overage_pct)
            cost = cost_aud(con, line["unit_cost"], line["currency"])
            ws.append([code, assembly["revision"], line["item"], line["part_number"], line["g_number"], line["description"],
                       line["material"], line["supplier"], line["qty"], qty, f"{code} {line['qty']:g}×{order_qty:g}={qty:g}",
                       cost, qty * cost if cost is not None else None, line["section"]])
    ws = wb.create_sheet("Flags")
    ws.append(["Assembly / 组件", "Item / 序号", "Issue / 问题"])
    unique_flags = {(flag["assembly_code"], flag["item"], flag["issue"]): flag for flag in all_flags}
    for flag in unique_flags.values():
        ws.append([flag["assembly_code"], flag["item"], flag["issue"]])
    for sheet in wb.worksheets:
        sheet.freeze_panes = "A3" if sheet.title not in ("Flags",) else "A2"
        sheet.auto_filter.ref = sheet.dimensions
        sheet.page_setup.orientation = "landscape"
        sheet.page_setup.fitToWidth = 1
        sheet.sheet_properties.pageSetUpPr.fitToPage = True
        for cell in sheet[1]:
            cell.font = Font(bold=True, color="FFFFFF")
            cell.fill = PatternFill("solid", fgColor="244B73")
        for col in sheet.columns:
            sheet.column_dimensions[get_column_letter(col[0].column)].width = min(
                48, max(12, max((len(str(c.value or "")) for c in col[:100]), default=10) + 2))
    output = io.BytesIO()
    sanitize_workbook(wb)
    wb.save(output)
    return output.getvalue()


def order_pack(con: sqlite3.Connection, order: dict[str, float], ref: str, overage_pct: float = 0,
               recipient: str = "China") -> bytes:
    ref = re.sub(r"[^A-Za-z0-9_-]+", "_", ref).strip("_") or "Order"
    output = io.BytesIO()
    included = []
    open_flags = []
    with zipfile.ZipFile(output, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr(f"{ref}/BOM_{ref}.xlsx", order_workbook(con, order, overage_pct, ref, recipient))
        assemblies: set[str] = set()
        for code in order:
            assemblies.update(_assembly_tree(con, code))
        for code in sorted(assemblies):
            row = con.execute("SELECT revision FROM assemblies WHERE code=?", (code,)).fetchone()
            revision = row["revision"] or "Unrevised" if row else "Unrevised"
            safe_code = re.sub(r"[^A-Za-z0-9_.-]+", "_", code).strip("._") or "Assembly"
            safe_revision = re.sub(r"[^A-Za-z0-9_.-]+", "_", revision).strip("._") or "Unrevised"
            folder = f"{ref}/{safe_code} Rev {safe_revision}"
            for file in con.execute("SELECT filename,stored_path FROM files WHERE assembly_code=? ORDER BY id", (code,)):
                if not file["stored_path"]:
                    continue
                stored = DATA / file["stored_path"]
                if stored.is_file():
                    archive.write(stored, f"{folder}/{Path(file['filename']).name}")
                    included.append(f"{code}: {file['filename']}")
            open_flags.extend(dict_rows(con.execute("SELECT item,issue FROM flags WHERE resolved=0 AND assembly_code=?",
                                                    (code,))))
        text = ["Assembly Builder Order Pack", f"Reference: {ref}", f"Recipient: {recipient}", "", "Included attached files:"]
        text.extend(f"- {item}" for item in included) if included else text.append("- None")
        text.append("")
        text.append("Open flags:")
        text.extend(f"- {flag['item']}: {flag['issue']}" for flag in open_flags) if open_flags else text.append("- None")
        archive.writestr(f"{ref}/README.txt", "\n".join(text) + "\n")
    return output.getvalue()


def _assembly_tree(con: sqlite3.Connection, code: str, seen: set[str] | None = None) -> set[str]:
    seen = seen or set()
    if code in seen:
        return seen
    seen.add(code)
    for row in con.execute("SELECT part_key FROM bom_lines WHERE assembly_code=?", (code,)):
        if row["part_key"] and con.execute("SELECT 1 FROM assemblies WHERE code=?", (row["part_key"],)).fetchone():
            _assembly_tree(con, row["part_key"], seen)
    return seen


def assembly_bom_hash(con: sqlite3.Connection, code: str) -> str:
    lines = explode_bom(con, code)
    exported = [{"item": clean(line.get("item")), "qty": float(line.get("qty") or 0),
                 "part_key": clean(line.get("part_key")), "description": clean(line.get("description")),
                 "g_number": clean(line.get("g_number")), "material": clean(line.get("material")),
                 "section": clean(line.get("section"))} for line in lines]
    canonical = json.dumps(exported, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode()).hexdigest()


def latest_file_revision(con: sqlite3.Connection, code: str, kind: str,
                         inspect_drawing_text: bool = True) -> dict | None:
    row = con.execute("""SELECT * FROM files WHERE assembly_code=?
                         AND upper(replace(kind,'_',' '))=?
                         ORDER BY COALESCE(uploaded,'') DESC,id DESC LIMIT 1""",
                      (code, kind.upper().replace("_", " "))).fetchone()
    if not row:
        return None
    result = dict(row)
    if kind.upper().replace("_", " ") == "DRAWING" and inspect_drawing_text:
        result["revision"] = _drawing_revision(result)
    return result


_DRAWING_REVISION_CACHE = {}


def _drawing_revision(file_row: dict) -> str:
    stored_path = DATA / (file_row.get("stored_path") or "")
    try:
        key = (str(stored_path), stored_path.stat().st_mtime_ns, file_row.get("sha256"))
    except OSError:
        key = (str(stored_path), file_row.get("sha256"))
    if key not in _DRAWING_REVISION_CACHE:
        _DRAWING_REVISION_CACHE[key] = _drawing_revision_uncached(file_row)
    return _DRAWING_REVISION_CACHE[key]


def _drawing_revision_uncached(file_row: dict) -> str:
    stored_path = DATA / (file_row.get("stored_path") or "")
    if stored_path.is_file() and stored_path.suffix.lower() == ".pdf":
        try:
            module = _pymupdf()
            document = module.open(stored_path)
            try:
                spans = [span for page in document for block in page.get_text("dict").get("blocks", [])
                         for line in block.get("lines", []) for span in line.get("spans", [])]
                for span in spans:
                    match = re.search(r"\bREV(?:ISION)?\s*[:#-]?\s*([A-Z]{1,3}|\d{1,3})\b",
                                      clean(span.get("text")), re.I)
                    if match:
                        return match.group(1).upper()
                labels = [span for span in spans if "revision" in clean(span.get("text")).lower()]
                values = [span for span in spans if re.fullmatch(r"[A-Z]{1,3}|\d{1,3}",
                                                                  clean(span.get("text")).upper())]
                candidates = []
                for label in labels:
                    label_rect = module.Rect(label["bbox"])
                    for value in values:
                        value_rect = module.Rect(value["bbox"])
                        if value_rect.x0 >= label_rect.x0 - 10 and abs(value_rect.y0 - label_rect.y0) <= 50:
                            candidates.append((abs(value_rect.x0 - label_rect.x1) +
                                               abs(value_rect.y0 - label_rect.y0), clean(value.get("text"))))
                if candidates:
                    return min(candidates)[1].upper()
            finally:
                document.close()
        except (RuntimeError, OSError, ValueError):
            pass
    filename = Path(file_row.get("filename") or "").stem
    match = re.search(r"\bREV(?:ISION)?[\s._-]*([A-Z]{1,3}|\d{1,3})\b", filename, re.I)
    return match.group(1).upper() if match else clean(file_row.get("revision"))


def pending_bom_changes(con: sqlite3.Connection, code: str) -> dict:
    assembly = con.execute("SELECT revision FROM assemblies WHERE code=?", (code,)).fetchone()
    if not assembly:
        return {"revision": "", "count": 0, "changes": [], "summary": ""}
    snapshot = con.execute("SELECT revision,snapshot_json FROM bom_revisions WHERE assembly_code=? "
                           "ORDER BY id DESC LIMIT 1", (code,)).fetchone()
    old_lines = json.loads(snapshot["snapshot_json"]).get("bom", []) if snapshot else []
    current_lines = dict_rows(con.execute("SELECT item,qty,part_key,part_number_raw,description,material,section,"
                                          "notes,sort FROM bom_lines WHERE assembly_code=? ORDER BY sort,id", (code,)))

    def keyed(lines):
        counts, result = {}, {}
        for line in lines:
            item = clean(line.get("item"))
            counts[item] = counts.get(item, 0) + 1
            result[(item, counts[item])] = line
        return result

    old, current = keyed(old_lines), keyed(current_lines)
    changes = []
    fields = ("qty", "part_key", "part_number_raw", "description", "material", "section", "notes", "sort")
    for key in sorted(current.keys() - old.keys()):
        changes.append({"item": key[0], "kind": "added", "fields": {}})
    for key in sorted(old.keys() - current.keys()):
        changes.append({"item": key[0], "kind": "removed", "fields": {}})
    for key in sorted(current.keys() & old.keys()):
        delta = {field: [old[key].get(field), current[key].get(field)] for field in fields
                 if old[key].get(field) != current[key].get(field)}
        if delta:
            changes.append({"item": key[0], "kind": "changed", "fields": delta})
    summary = []
    for change in changes:
        item = change["item"]
        if change["kind"] == "added":
            summary.append(f"+{item}")
        elif change["kind"] == "removed":
            summary.append(f"-{item}")
        elif "qty" in change["fields"]:
            before, after = change["fields"]["qty"]
            summary.append(f"{item} QTY {before}→{after}")
        elif "description" in change["fields"]:
            before, after = change["fields"]["description"]
            summary.append(f"{item} DESC {before}→{after}")
        else:
            summary.append(f"{item} changed")
    return {"revision": snapshot["revision"] if snapshot else assembly["revision"],
            "count": len(changes), "changes": changes, "summary": "; ".join(summary)}


def next_revision(revision: str | None) -> str:
    value = clean(revision).upper()
    if value.isdigit():
        return str(int(value) + 1)
    if re.fullmatch(r"[A-Z]+", value):
        number_value = 0
        for char in value:
            number_value = number_value * 26 + ord(char) - ord("A") + 1
        number_value += 1
        result = ""
        while number_value:
            number_value, remainder = divmod(number_value - 1, 26)
            result = chr(ord("A") + remainder) + result
        return result
    return "A"


def _cycle_edges(con: sqlite3.Connection) -> dict[int, str]:
    assembly_codes = {row[0] for row in con.execute("SELECT code FROM assemblies")}
    graph: dict[str, list[dict]] = {code: [] for code in assembly_codes}
    for line in con.execute("SELECT id,assembly_code,item,part_key FROM bom_lines"):
        if line["part_key"] in assembly_codes:
            graph[line["assembly_code"]].append(dict(line))
    state: dict[str, int] = {}
    path_nodes: list[str] = []
    path_edges: list[dict] = []
    cycles: dict[int, str] = {}

    def visit(code: str) -> None:
        state[code] = 1
        path_nodes.append(code)
        for edge in graph.get(code, []):
            child = edge["part_key"]
            if state.get(child) == 1:
                start = path_nodes.index(child)
                chain = " → ".join(path_nodes[start:] + [child])
                for cycle_edge in path_edges[start:] + [edge]:
                    cycles[cycle_edge["id"]] = chain
            elif state.get(child, 0) == 0:
                path_edges.append(edge)
                visit(child)
                path_edges.pop()
        path_nodes.pop()
        state[code] = 2

    for code in graph:
        if state.get(code, 0) == 0:
            visit(code)
    return cycles


def bom_check(con: sqlite3.Connection, code: str | None = None, show_accepted: bool = False,
              inspect_drawing_text: bool = True) -> list[dict]:
    assemblies = {row["code"]: dict(row) for row in con.execute("SELECT * FROM assemblies")}
    lines = dict_rows(con.execute("""SELECT b.*,p.g_number,p.suggested_code,p.supplier,p.local_supply,
                                     p.part_number,p.description AS master_description
                                     FROM bom_lines b LEFT JOIN parts p ON p.key=b.part_key
                                     ORDER BY b.assembly_code,b.sort,b.id"""))
    lines_by_code: dict[str, list[dict]] = {}
    for line in lines:
        lines_by_code.setdefault(line["assembly_code"], []).append(line)
    findings: list[dict] = []
    register_flags_by_part: dict[str, list[str]] = defaultdict(list)
    for flag in con.execute("""SELECT item,issue FROM flags WHERE assembly_code='' AND resolved=0 ORDER BY id"""):
        issue = clean(flag["issue"])
        if issue.lower().startswith("register pb "):
            register_flags_by_part[clean(flag["item"]).upper()].append(issue)

    def add(assembly_code, item, line_id, part_key_value, severity, check, message, **extra):
        findings.append({"code": assembly_code, "item": clean(item), "line_id": line_id,
                         "part_key": part_key_value, "severity": severity, "check": check,
                         "message": message, **extra})

    cycles = _cycle_edges(con)
    shared: dict[str, list[dict]] = {}
    for line in lines:
        key = line.get("part_key")
        if key and line.get("description"):
            shared.setdefault(key, []).append(line)

    for assembly_code, assembly in assemblies.items():
        assembly_lines = lines_by_code.get(assembly_code, [])
        if not assembly_lines and clean(assembly.get("type")).upper() != "KIT":
            add(assembly_code, "", None, None, "red", "no_bom_lines",
                "Assembly has no BOM lines.")
        by_item: dict[str, list[dict]] = {}
        for line in assembly_lines:
            item = clean(line.get("item"))
            by_item.setdefault(item, []).append(line)
            if not any(clean(line.get(field)) for field in
                       ("part_key", "part_number_raw", "description", "material")):
                add(assembly_code, item, line["id"], None, "red", "empty_line",
                    "BOM line has no part number or description.")
            if line.get("qty") is None or float(line["qty"]) <= 0:
                add(assembly_code, item, line["id"], line.get("part_key"), "red", "invalid_quantity",
                    f"Quantity must be greater than zero; found {line.get('qty')!r}.")
            if line["id"] in cycles:
                add(assembly_code, item, line["id"], line.get("part_key"), "red", "subassembly_cycle",
                    f"Subassembly cycle detected: {cycles[line['id']]}.")
            key = line.get("part_key") or ""
            if key and key not in assemblies:
                g_number = clean(line.get("g_number"))
                if not g_number:
                    add(assembly_code, item, line["id"], key, "amber", "missing_g_number",
                        f"{key} has no G-number.")
                elif ";" in g_number or "," in g_number:
                    add(assembly_code, item, line["id"], key, "red", "multiple_g_numbers",
                        f"{key} has multiple G-numbers: {g_number}.")
                for identity in {clean(key).upper(), clean(g_number).upper(),
                                 clean(line.get("part_number")).upper()} - {""}:
                    for issue in register_flags_by_part.get(identity, []):
                        add(assembly_code, item, line["id"], key, "amber", "register_pb_conflict", issue)
            if key.startswith("HW:") and not clean(line.get("suggested_code")) and not clean(line.get("g_number")):
                add(assembly_code, item, line["id"], key, "info", "hardware_without_code",
                    "Hardware has no suggested code or G-Number.")
            price = latest_cost(con, key) if key else None
            if key and not line.get("local_supply") and price is None:
                add(assembly_code, item, line["id"], key, "info", "missing_price", "No price is recorded.")
            elif key and not line.get("local_supply") and price:
                currency = clean(price["currency"]).upper() or "AUD"
                rate = con.execute("SELECT rate_to_aud FROM fx WHERE currency=?", (currency,)).fetchone()
                if not rate or (currency != "AUD" and not float(rate[0] or 0)):
                    add(assembly_code, item, line["id"], key, "info", "missing_price",
                        f"No FX rate for {currency}.")
            if key and not clean(line.get("supplier")):
                add(assembly_code, item, line["id"], key, "info", "missing_supplier", "No supplier is recorded.")
            if not key.startswith("HW:") and line.get("description") and line.get("master_description"):
                line_numbers = set(re.findall(r"\d+(?:\.\d+)?", line["description"]))
                master_numbers = set(re.findall(r"\d+(?:\.\d+)?", line["master_description"]))
                if line_numbers and master_numbers and line_numbers != master_numbers:
                    add(assembly_code, item, line["id"], key, "amber", "description_numbers_differ",
                        f"Drawing description numbers {', '.join(sorted(line_numbers))} differ from part master "
                        f"numbers {', '.join(sorted(master_numbers))}.")
        for item, duplicates in by_item.items():
            if item and len(duplicates) > 1:
                for line in duplicates:
                    add(assembly_code, item, line["id"], line.get("part_key"), "red", "duplicate_item",
                        f"Item number {item} appears on {len(duplicates)} BOM lines.")
        integers = {int(item) for item in by_item if re.fullmatch(r"\d+", item)}
        if integers:
            missing = sorted(set(range(1, min(max(integers), 1000) + 1)) - integers)
            if missing:
                add(assembly_code, ",".join(map(str, missing)), None, None, "amber", "item_number_gap",
                    f"Missing item numbers: {', '.join(map(str, missing))}.")
        decimal_items: dict[str, set[int]] = {}
        for item in by_item:
            match = re.fullmatch(r"(\d+)\.(\d+)", item)
            if match:
                decimal_items.setdefault(match.group(1), set()).add(int(match.group(2)))
        for parent, children in decimal_items.items():
            missing = sorted(set(range(1, min(max(children), 1000) + 1)) - children)
            if missing:
                add(assembly_code, f"{parent}.{','.join(map(str, missing))}", None, None, "amber",
                    "item_number_gap", f"Missing sub-item numbers: {', '.join(f'{parent}.{n}' for n in missing)}.")
        for line in assembly_lines:
            key = line.get("part_key")
            variants = shared.get(key or "", [])
            if len({row["assembly_code"] for row in variants}) > 1 and \
                    len({normalize_description(row["description"]) for row in variants}) > 1:
                details = sorted({f"{row['assembly_code']} {row['item']}: {row['description']}" for row in variants})
                add(assembly_code, line.get("item"), line["id"], key, "amber", "shared_description_differs",
                    f"Shared part {key} has different drawing descriptions: {'; '.join(details)}.")
        unresolved = con.execute("SELECT item,issue FROM flags WHERE assembly_code=? AND resolved=0 ORDER BY id",
                                 (assembly_code,)).fetchall()
        for flag in unresolved:
            info = clean(flag["issue"]).lower().startswith("info:")
            add(assembly_code, flag["item"], None, None, "info" if info else "amber",
                "import_info" if info else "unresolved_flag", clean(flag["issue"]))
        is_kit = clean(assembly.get("type")).upper() == "KIT"
        if not is_kit and assembly.get("reference_landed_usd") is not None:
            add(assembly_code, "", None, None, "info", "assembly_fx_rate_difference",
                "Assembly_Sell uses 0.68 vs Master 0.6628.")
        drawing = latest_file_revision(con, assembly_code, "DRAWING", inspect_drawing_text)
        pack = latest_file_revision(con, assembly_code, "PRODUCTION PACK")
        revision = clean(assembly.get("revision"))
        if not is_kit:
            if not drawing:
                add(assembly_code, "", None, None, "amber", "missing_drawing", "No DRAWING file is attached.")
            elif clean(drawing.get("revision")) != revision:
                add(assembly_code, "", None, None, "red", "drawing_revision_mismatch",
                    f"BOM revision {revision or '(blank)'} differs from drawing revision "
                    f"{clean(drawing.get('revision')) or '(blank)'}.",
                    drawing_revision=clean(drawing.get("revision")))
            if pack and clean(pack.get("revision")) != revision:
                add(assembly_code, "", None, None, "red", "pack_revision_mismatch",
                    f"BOM revision {revision or '(blank)'} differs from Production Pack revision "
                    f"{clean(pack.get('revision')) or '(blank)'}.")
            if assembly.get("type") == "ASSEMBLY" and not pack:
                add(assembly_code, "", None, None, "info", "missing_production_pack",
                    "No production pack is attached.")

    ignores = {(row["code"], row["item"], row["check"], row["message"])
               for row in con.execute('SELECT code,item,"check",message FROM check_ignores')}
    for finding in findings:
        finding["ignored"] = (finding["code"], finding["item"], finding["check"], finding["message"]) in ignores
    if code is not None:
        findings = [finding for finding in findings if finding["code"] == code.upper()]
    if not show_accepted:
        findings = [finding for finding in findings if not finding["ignored"]]
    order = {"red": 0, "amber": 1, "info": 2}
    return sorted(findings, key=lambda row: (order[row["severity"]], row["code"], row["item"], row["check"]))


def accept_bom_findings(con: sqlite3.Connection, findings: list[dict], note: str = "") -> int:
    accepted = 0
    for finding in findings:
        code, item = clean(finding.get("code")).upper(), clean(finding.get("item"))
        check, message = clean(finding.get("check")), clean(finding.get("message"))
        if not code or not check or not message:
            continue
        con.execute('INSERT OR IGNORE INTO check_ignores(code,item,"check",message,note,ts) VALUES(?,?,?,?,?,?)',
                    (code, item, check, message, clean(note), now()))
        accepted += 1
    return accepted


def set_bom_revision_from_drawing(con: sqlite3.Connection, code: str, revision: str) -> str:
    code, revision = clean(code).upper(), clean(revision).upper()
    assembly = con.execute("SELECT revision FROM assemblies WHERE code=?", (code,)).fetchone()
    if not assembly or not revision:
        raise ValueError("assembly and drawing revision are required")
    previous = clean(assembly["revision"])
    if previous != revision:
        record_edit(con, "assemblies", code, "revision", previous, revision)
        con.execute("UPDATE assemblies SET revision=? WHERE code=?", (revision, code))
        write_snapshot(con, code, revision, f"Revision updated from title block Rev {revision}")
    return previous


def suggested_watched_assembly(con: sqlite3.Connection, filename: str) -> str:
    def tokens(value):
        return {token for token in re.findall(r"[a-z0-9]+", clean(value).lower())
                if token not in {"the", "and", "for", "production", "pack", "exploded", "rev", "revision"}}
    wanted = tokens(Path(filename).stem)
    scored = []
    for row in con.execute("SELECT code,name,drawing_ref,type FROM assemblies WHERE active=1"):
        own = tokens(f"{row['code']} {row['name']} {row['drawing_ref']}")
        common = wanted & own
        if common:
            scored.append((len(common), sum(len(token) for token in common),
                           int(clean(row["type"]).upper() == "ASSEMBLY"), row["code"]))
    return max(scored)[3] if scored else ""


def dashboard_rows(con: sqlite3.Connection, destination: str = "AU") -> list[dict]:
    result = []
    for assembly in con.execute("SELECT * FROM assemblies WHERE active=1 ORDER BY code"):
        code = assembly["code"]
        drawing, pack = latest_file_revision(con, code, "DRAWING"), latest_file_revision(con, code, "PRODUCTION PACK")
        pending = pending_bom_changes(con, code)
        revision = clean(assembly["revision"])
        is_kit = clean(assembly["type"]).upper() == "KIT"
        if is_kit:
            drawing = pack = None
        drawing_rev = "n/a" if is_kit else clean(drawing.get("revision")) if drawing else ""
        pack_rev = "n/a" if is_kit else clean(pack.get("revision")) if pack else ""
        findings = bom_check(con, code)
        counts = {severity: sum(row["severity"] == severity for row in findings)
                  for severity in ("red", "amber", "info")}
        missing_prices = len({row["part_key"] for row in findings
                              if row["check"] == "missing_price" and row["part_key"]})
        last_issue = con.execute("SELECT * FROM issues WHERE assembly_code=? ORDER BY id DESC LIMIT 1",
                                 (code,)).fetchone()
        cycle_error = ""
        try:
            bom_hash = assembly_bom_hash(con, code)
        except ValueError as exc:
            bom_hash, cycle_error = None, str(exc)
        resend = bool(last_issue and (
            clean(last_issue["revision"]) != revision or
            (not is_kit and (
                clean(last_issue["drawing_rev"]) != drawing_rev or
                clean(last_issue["pack_rev"]) != pack_rev or
                clean(last_issue["drawing_sha256"]) != clean(drawing.get("sha256") if drawing else "") or
                clean(last_issue["pack_sha256"]) != clean(pack.get("sha256") if pack else ""))) or
            (bom_hash is not None and last_issue["bom_hash"] != bom_hash)))
        status = "cycle" if cycle_error else "green" if (is_kit or drawing and drawing_rev == revision and \
            (not pack or pack_rev == revision)) and pending["count"] == 0 else "red"
        scope = "kit" if is_kit else "assembly"
        try:
            costing = evaluate_cost_product(con, code, scope, destination)
            rollup = evaluate_cost_product(con, code, "assembly_bom", destination) if not is_kit else costing
        except ValueError as exc:
            costing = {"landed_usd": None, "landed_aud": None, "web_rrp_aud": None,
                       "web": {"margin_pct": None}, "gap_pct": None, "unpriced": True,
                       "missing_reason": str(exc)}
            rollup = {"landed_usd": None, "unpriced": True}
        result.append({"code": code, "name": assembly["name"], "type": assembly["type"],
                       "revision": revision, "drawing_rev": drawing_rev or None, "pack_rev": pack_rev or None,
                       "status": status, "pending": pending, "checks": counts, "missing_prices": missing_prices,
                       "last_issue": dict(last_issue) if last_issue else None, "resend_needed": resend,
                       "bom_hash": bom_hash, "cycle_error": cycle_error,
                       "landed_usd": costing.get("landed_usd"),
                       "calculated_landed_usd": costing.get("calculated_landed_usd", costing.get("landed_usd")),
                       "landed_aud": costing.get("landed_aud"),
                       "web_rrp_aud": costing.get("web_rrp_aud"),
                       "sheet_web_rrp_aud": costing.get("sheet_web_rrp_aud"),
                       "catalogue_rrp_aud": costing.get("catalogue_rrp_aud"),
                       "catalogue_price_differs": costing.get("catalogue_price_differs", False),
                       "sheet_margin_pct": costing.get("sheet_margin_pct"),
                       "local_supply": costing.get("local_supply", False),
                       "margin_pct": (costing.get("web") or {}).get("margin_pct"),
                       "gap_pct": costing.get("gap_pct"), "unpriced": costing.get("unpriced"),
                       "issue_count": counts["red"] + counts["amber"],
                       "bom_rollup_usd": None if "No BOM" in (rollup.get("missing_reason") or "")
                       else rollup.get("landed_usd"),
                       "bom_rollup_unpriced": rollup.get("unpriced"),
                       "bom_rollup_no_bom": "No BOM" in (rollup.get("missing_reason") or ""),
                       "has_image": product_image_available(con, code)})
    return result


def record_issues(con: sqlite3.Connection, order: dict[str, float], ref: str, recipient: str) -> None:
    codes: set[str] = set()
    for code in order:
        codes.update(_assembly_tree(con, code))
    for code in sorted(codes):
        assembly = con.execute("SELECT revision FROM assemblies WHERE code=?", (code,)).fetchone()
        if not assembly:
            continue
        drawing, pack = latest_file_revision(con, code, "DRAWING"), latest_file_revision(con, code, "PRODUCTION PACK")
        con.execute("""INSERT INTO issues(ts,ref,recipient,assembly_code,revision,drawing_rev,pack_rev,bom_hash,
                       drawing_file_id,drawing_sha256,pack_file_id,pack_sha256)
                       VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (now(), ref, recipient, code, assembly["revision"],
                     drawing["revision"] if drawing else None, pack["revision"] if pack else None,
                     assembly_bom_hash(con, code), drawing["id"] if drawing else None,
                     drawing.get("sha256") if drawing else None, pack["id"] if pack else None,
                     pack.get("sha256") if pack else None))
    con.commit()


def _pymupdf():
    try:
        import pymupdf
    except ImportError as exc:
        raise RuntimeError("PDF drawing updates require PyMuPDF. Install it with: python -m pip install pymupdf") from exc
    return pymupdf


def _header_field(value: str) -> str:
    header = re.sub(r"[^a-z0-9]+", " ", clean(value).lower()).strip()
    if header == "item" or header.startswith("item "):
        return "item"
    if header in ("qty", "quantity") or header.startswith(("qty ", "quantity ")):
        return "qty"
    if "part number" in header or header in ("part no", "pn"):
        return "part_number"
    if "part name" in header:
        return "part_name"
    if "description" in header:
        return "description"
    if "material" in header:
        return "material"
    if header.startswith("zone"):
        return "zone"
    if header in ("sht", "sheet"):
        return "sheet"
    if header in ("rev", "revision"):
        return "revision"
    if "date" in header:
        return "date"
    if "approved" in header or header in ("by", "initials"):
        return "approved"
    return ""


def _table_text_style(page, bbox, bounds, headers):
    text = page.get_text("dict")
    spans = [span for block in text.get("blocks", []) for line in block.get("lines", [])
             for span in line.get("spans", []) if len(span.get("bbox", [])) == 4]
    sizes = sorted(float(span.get("size", 0)) for span in spans
                   if bbox[0] <= span["bbox"][0] <= bbox[2] and bbox[1] <= span["bbox"][1] <= bbox[3]
                   and float(span.get("size", 0)) > 0)
    font_size = sizes[len(sizes) // 2] if sizes else 9.0
    alignments = []
    for left, right in zip(bounds, bounds[1:]):
        inside = [span for span in spans if left <= (span["bbox"][0] + span["bbox"][2]) / 2 <= right
                  and bbox[1] <= span["bbox"][1] <= bbox[3]]
        centered = sum(abs((span["bbox"][0] + span["bbox"][2]) / 2 - (left + right) / 2) < (right - left) * 0.12
                       for span in inside)
        field = _header_field(headers[len(alignments)])
        alignments.append(1 if inside and centered / len(inside) >= 0.6 else
                          1 if not inside and field in ("item", "qty") else 0)
    return font_size, alignments


def _table_geometry(page, table, rows, header_index: int) -> dict:
    module = _pymupdf()
    bbox = tuple(float(value) for value in table.bbox)
    col_count = int(table.col_count)
    cells = list(table.cells)
    valid = [tuple(float(value) for value in cell) for cell in cells if cell and len(cell) == 4]
    bounds = sorted({round(value, 3) for cell in valid for value in (cell[0], cell[2])})
    if len(bounds) != col_count + 1:
        vertical, horizontal = _page_line_segments(page)
        bounds = sorted({round(x, 3) for x, top, bottom in vertical
                         if bbox[0] - 1 <= x <= bbox[2] + 1 and
                         top <= bbox[1] + 2 and bottom >= bbox[3] - 2})
        if len(bounds) != col_count + 1:
            row_cells = cells[header_index * col_count:(header_index + 1) * col_count]
            bounds = sorted({round(value, 3) for cell in row_cells if cell and len(cell) == 4
                             for value in (cell[0], cell[2])})
        if len(bounds) != col_count + 1:
            bounds = [bbox[0] + (bbox[2] - bbox[0]) * i / col_count for i in range(col_count + 1)]
    row_bounds = sorted({round(value, 3) for cell in valid for value in (cell[1], cell[3])})
    if len(row_bounds) != int(table.row_count) + 1:
        vertical, horizontal = _page_line_segments(page)
        row_bounds = sorted({round(y, 3) for y, left, right in horizontal
                             if bbox[1] - 1 <= y <= bbox[3] + 1 and
                             left <= bbox[0] + 2 and right >= bbox[2] - 2})
    if len(row_bounds) != int(table.row_count) + 1:
        row_bounds = [bbox[1] + (bbox[3] - bbox[1]) * i / max(int(table.row_count), 1)
                      for i in range(max(int(table.row_count), 1) + 1)]
    headers = [clean(value) for value in rows[header_index]]
    font_size, alignments = _table_text_style(page, bbox, bounds, headers)
    return {"bbox": bbox, "x_bounds": bounds, "headers": headers,
            "fields": [_header_field(value) for value in headers],
            "row_count": max(int(table.row_count), 1), "col_count": col_count,
            "header_index": header_index, "font_size": font_size, "row_bounds": row_bounds,
            "row_heights": [bottom - top for top, bottom in zip(row_bounds, row_bounds[1:])],
            "alignments": alignments}


def _find_drawing_tables(document):
    parts, history = [], []
    for page_index, page in enumerate(document):
        try:
            tables = page.find_tables(strategy="lines").tables
        except Exception:
            continue
        for table in tables:
            rows = table.extract()
            for row_index, row in enumerate(rows):
                values = [clean(value).lower() for value in row]
                fields = [_header_field(value) for value in values]
                if "item" in fields and "qty" in fields:
                    title = clean(rows[row_index - 1][0]) if row_index else ""
                    geometry = _table_geometry(page, table, rows, row_index)
                    item_column = fields.index("item")
                    geometry["source_items"] = [
                        clean(data[item_column]) for index, data in enumerate(rows) if index != row_index and
                        item_column < len(data) and
                        re.fullmatch(r"\d+(?:\.\d+)*[A-Za-z]?", clean(data[item_column]))]
                    parts.append({"page": page_index, "geometry": geometry,
                                  "title": title if "parts list" in title.lower() else ""})
                    break
                if "revision" in fields and "description" in fields and "date" in fields:
                    geometry = _table_geometry(page, table, rows, row_index)
                    history_rows = rows
                    if (geometry["bbox"][2] - geometry["bbox"][0]) * \
                            (geometry["bbox"][3] - geometry["bbox"][1]) > \
                            page.rect.width * page.rect.height * 0.5:
                        cropped = _cropped_history_table(page, rows, row_index)
                        if cropped:
                            geometry, history_rows = cropped
                    history.append({"page": page_index, "geometry": geometry, "rows": history_rows})
                    break
    return parts, history


def _page_line_segments(page) -> tuple[list[tuple[float, float, float]], list[tuple[float, float, float]]]:
    vertical, horizontal = [], []
    for drawing in page.get_drawings():
        for item in drawing.get("items", []):
            if item[0] == "l":
                first, second = item[1], item[2]
                if abs(first.x - second.x) < 1:
                    vertical.append((float(first.x), float(min(first.y, second.y)), float(max(first.y, second.y))))
                elif abs(first.y - second.y) < 1:
                    horizontal.append((float(first.y), float(min(first.x, second.x)), float(max(first.x, second.x))))
            elif item[0] == "re":
                rect = item[1]
                vertical.extend(((float(rect.x0), float(rect.y0), float(rect.y1)),
                                 (float(rect.x1), float(rect.y0), float(rect.y1))))
                horizontal.extend(((float(rect.y0), float(rect.x0), float(rect.x1)),
                                   (float(rect.y1), float(rect.x0), float(rect.x1))))
    return vertical, horizontal


def _cropped_history_table(page, rows, header_index):
    labels = {"zone": "Zone", "sht": "Sht", "rev": "Rev", "description": "Description",
              "date": "Date", "approved": "Approved"}
    words = [word for word in page.get_text("words") if clean(word[4]).lower() in labels]
    found = None
    for anchor in (word for word in words if clean(word[4]).lower() == "zone"):
        center = (anchor[1] + anchor[3]) / 2
        group = {}
        for word in words:
            key = clean(word[4]).lower()
            if abs((word[1] + word[3]) / 2 - center) <= 5:
                group.setdefault(key, word)
        if set(group) == set(labels):
            found = group
            break
    if not found:
        return None
    header_words = sorted(found.values(), key=lambda word: word[0])
    header_top = min(word[1] for word in header_words)
    header_bottom = max(word[3] for word in header_words)
    text_left = min(word[0] for word in header_words)
    text_right = max(word[2] for word in header_words)
    vertical, horizontal = _page_line_segments(page)
    header_segments = [(y, start, end) for y, start, end in horizontal
                       if (abs(y - header_top) <= 12 or abs(y - header_bottom) <= 12)
                       and start <= text_left + 2 and end >= text_right - 2]
    if len(header_segments) < 2:
        return None
    left = min(start for _, start, _ in header_segments)
    right = max(end for _, _, end in header_segments)
    header_lines = sorted({round(y, 3) for y, _, _ in header_segments})
    if len(header_lines) < 2:
        return None
    header_top_line = max((line for line in header_lines if line <= header_top + 2), default=None)
    header_bottom_line = min((line for line in header_lines if line >= header_bottom - 2), default=None)
    if header_top_line is None or header_bottom_line is None:
        return None
    data_top = max((y for y, start, end in horizontal
                    if y < header_top_line - 1 and start <= left + 2 and end >= right - 2), default=None)
    if data_top is None:
        return None
    x_bounds = sorted({round(x, 3) for x, top, bottom in vertical
                       if left - 2 <= x <= right + 2 and top <= header_top_line + 1 and
                       bottom >= header_bottom_line - 1})
    if len(x_bounds) != len(labels) + 1:
        return None
    header_row = [labels[key] for key, _ in sorted(found.items(), key=lambda item: item[1][0])]
    raw_fields = [_header_field(value) for value in rows[header_index]]
    field_positions = [index for index, field in enumerate(raw_fields) if field]
    source_row_index = header_index - 1 if header_index > 0 else header_index + 1
    if source_row_index < 0 or source_row_index >= len(rows):
        return None
    source = rows[source_row_index]
    data_row = [clean(source[index]) if index < len(source) else "" for index in field_positions]
    if len(data_row) != len(header_row) or not any(data_row):
        return None
    row_bounds = [data_top, header_top_line, header_bottom_line]
    bbox = (x_bounds[0], row_bounds[0], x_bounds[-1], row_bounds[-1])
    font_size, alignments = _table_text_style(page, bbox, x_bounds, header_row)
    geometry = {"bbox": bbox, "x_bounds": x_bounds, "headers": header_row,
                "fields": [_header_field(value) for value in header_row], "row_count": 2,
                "col_count": len(header_row), "header_index": 1, "font_size": font_size,
                "row_bounds": row_bounds,
                "row_heights": [bottom - top for top, bottom in zip(row_bounds, row_bounds[1:])],
                "alignments": alignments}
    return geometry, [data_row, header_row]


def _draw_pdf_table(page, geometry: dict, rows: list[list[str]], title: str = "",
                    changed_items: set[str] | None = None) -> None:
    module = _pymupdf()
    x0, y0, x1, y1 = geometry["bbox"]
    bounds = geometry["x_bounds"]
    title_rows = 1 if title else 0
    row_total = len(rows) + title_rows
    if row_total <= 0:
        return
    original_heights = geometry.get("row_heights") or []
    if len(original_heights) != geometry.get("row_count"):
        original_heights = [(y1 - y0) / max(geometry.get("row_count", row_total), 1)] * \
            max(geometry.get("row_count", row_total), 1)
    if row_total <= len(original_heights):
        row_heights = original_heights[:row_total]
    else:
        fixed_rows = min(row_total, max(1, geometry.get("header_index", 0) + 1) + title_rows)
        fixed_heights = original_heights[:fixed_rows]
        data_heights = original_heights[fixed_rows:] or original_heights[-1:]
        data_height = sum(data_heights) / len(data_heights)
        remaining = row_total - fixed_rows
        total_height = sum(fixed_heights) + data_height * remaining
        scale = min(1, (y1 - y0) / max(total_height, 1))
        row_heights = [height * scale for height in fixed_heights] + [data_height * scale] * remaining
    text_rows = ([["Parts List"] + [""] * (len(bounds) - 2)] if title else []) + rows
    texts = [[clean(value).replace("→", "->").replace("←", "<-") for value in row] for row in text_rows]
    font_size = float(geometry.get("font_size", 9))
    font_size = min(font_size, min((height - 2) / 1.2 for height in row_heights))
    def fits(candidate: float) -> bool:
        measure_doc = module.open()
        try:
            measure_page = measure_doc.new_page(width=page.rect.width, height=page.rect.height)
            top = y0
            for row, row_height in zip(texts, row_heights):
                bottom = top + row_height
                for column, left in enumerate(bounds[:-1]):
                    right = bounds[column + 1]
                    rect = module.Rect(left + 2, top + 0.25, right - 2, bottom - 0.25)
                    if rect.width <= 0 or rect.height <= 0:
                        return False
                    align = geometry.get("alignments", [0] * (len(bounds) - 1))[column]
                    if measure_page.insert_textbox(rect, row[column] if column < len(row) else "",
                                                    fontname="helv", fontsize=candidate, align=align) < 0:
                        return False
                top = bottom
            return True
        finally:
            measure_doc.close()

    while font_size >= 5 and not fits(font_size):
        font_size = round(font_size - 0.25, 2)
    if font_size < 5:
        raise ValueError("Drawing table text does not fit at 5 pt. Enlarge the table box or shorten the text.")
    top = y0
    for row_index, (row, row_height) in enumerate(zip(texts, row_heights)):
        bottom = top + row_height
        for column, left in enumerate(bounds[:-1]):
            right = bounds[column + 1]
            rect = module.Rect(left, top, right, bottom)
            page.draw_rect(rect, color=(0, 0, 0), width=0.55)
            text = row[column] if column < len(row) else ""
            align = geometry.get("alignments", [0] * (len(bounds) - 1))[column]
            color = (1, 0, 0) if row_index >= title_rows and row_index > 0 and \
                clean(row[0] if row else "") in (changed_items or set()) else (0, 0, 0)
            remainder = page.insert_textbox(module.Rect(left + 2, top + 0.25, right - 2, bottom - 0.25), text,
                                            fontname="helv", fontsize=font_size, align=align, color=color)
            if remainder < 0:
                raise ValueError(f"Drawing table text does not fit in row {row_index + 1}, column {column + 1}. "
                                 "Enlarge the table box or shorten the text.")
        top = bottom


def _fit_history_summary(text: str, width: float, font_size: float, row_height: float) -> str:
    text = clean(text).replace("→", "->").replace("←", "<-")
    text = re.sub(r"\bquantity\b", "QTY", text, flags=re.I)
    text = re.sub(r"\bdescription\b", "DESC", text, flags=re.I)
    max_chars = max(1, int((width - 4) / max(font_size * 0.52, 1)))
    max_lines = 2 if row_height >= font_size * 2.4 else 1
    capacity = max_chars * max_lines
    if len(text) <= capacity:
        return text
    changes = [part.strip() for part in text.split(";") if part.strip()]
    if len(changes) > 1:
        kept, remaining = changes[0], len(changes) - 1
        suffix = f"; +{remaining} more"
        if len(kept + suffix) > capacity:
            suffix = f"; +{remaining}"
        text = kept + suffix if len(kept + suffix) <= capacity else kept
    if len(text) > capacity:
        text = text[:max(1, capacity - 3)].rsplit(" ", 1)[0].rstrip(" ;,") + "..."
    if max_lines == 2 and len(text) > max_chars and "\n" not in text:
        words, lines, current = text.split(), [], ""
        for word in words:
            candidate = (current + " " + word).strip()
            if len(candidate) > max_chars and current:
                lines.append(current)
                current = word
            else:
                current = candidate
        if current:
            lines.append(current)
        if len(lines) <= 2:
            return "\n".join(lines)
    return text


def update_drawing_pdf(con: sqlite3.Connection, code: str, file_id: int, revision: str,
                       manual_table: dict | None = None, highlight_changed: bool = False,
                       history_description: str = "", approved_by: str = "") -> dict:
    module = _pymupdf()
    row = con.execute("SELECT * FROM files WHERE id=? AND assembly_code=?", (file_id, code)).fetchone()
    if not row or clean(row["kind"]).upper() not in ("DRAWING", "DRAWING PDF"):
        raise ValueError("Choose an attached DRAWING PDF.")
    source_path = DATA / row["stored_path"]
    if source_path.suffix.lower() != ".pdf" or not source_path.is_file():
        raise ValueError("The selected DRAWING file is not an available PDF.")
    source = source_path.read_bytes()
    document = module.open(stream=source, filetype="pdf")
    try:
        before_pix = document[0].get_pixmap(matrix=module.Matrix(1, 1), alpha=False).tobytes("png")
        parts, history = _find_drawing_tables(document)
        cached_tables = dict_rows(con.execute("SELECT * FROM dwg_tables WHERE file_id=? ORDER BY page", (file_id,)))
        if cached_tables and not manual_table:
            parts = []
            cached_history = []
            for cached in cached_tables:
                stored_geometry = json.loads(cached["columns_json"] or "{}")
                for geometry in stored_geometry.get("tables", [stored_geometry]):
                    if geometry:
                        parts.append({"page": cached["page"], "geometry": geometry,
                                      "title": geometry.get("title", "")})
                revhist = json.loads(cached["revhist_json"] or "{}")
                if revhist.get("geometry") and revhist.get("rows"):
                    cached_history.append({"page": cached["page"], "geometry": revhist["geometry"],
                                           "rows": revhist["rows"]})
            if cached_history:
                history = cached_history
        if manual_table:
            page_index = int(manual_table.get("page", 0))
            if page_index < 0 or page_index >= len(document):
                raise ValueError("Manual drawing-table page is outside the PDF.")
            rect = manual_table.get("rect")
            fields = manual_table.get("fields")
            if not isinstance(rect, list) or len(rect) != 4 or not isinstance(fields, list) or not fields:
                raise ValueError("Manual mapping needs a page, a rectangle, and ordered column fields.")
            geometry = {"bbox": tuple(float(value) for value in rect),
                        "x_bounds": [float(value) for value in manual_table.get("x_bounds", [])],
                        "headers": [clean(value) for value in fields],
                        "fields": [_header_field(value) for value in fields],
                        "row_count": max(int(manual_table.get("row_count", 8)), 1), "font_size": 9}
            x0, y0, x1, y1 = geometry["bbox"]
            vertical, horizontal = _page_line_segments(document[page_index])
            if len(geometry["x_bounds"]) != len(fields) + 1:
                internal_x = sorted({x for x, top, bottom in vertical
                                     if x0 + 1 < x < x1 - 1 and top <= y0 + 4 and bottom >= y1 - 4})
                detected = [x0, *internal_x, x1]
                if len(detected) == len(fields) + 1:
                    geometry["x_bounds"] = detected
                else:
                    geometry["x_bounds"] = [x0 + (x1 - x0) * i / len(fields)
                                            for i in range(len(fields) + 1)]
            row_bounds = sorted({round(y, 3) for y, left, right in horizontal
                                 if y0 - 1 <= y <= y1 + 1 and left <= x0 + 4 and right >= x1 - 4})
            if len(row_bounds) > 1:
                row_bounds[0], row_bounds[-1] = round(y0, 3), round(y1, 3)
                geometry["row_bounds"] = row_bounds
                geometry["row_heights"] = [b - a for a, b in zip(row_bounds, row_bounds[1:])]
                geometry["row_count"] = len(row_bounds) - 1
            else:
                geometry["row_heights"] = [(y1 - y0) / geometry["row_count"]] * geometry["row_count"]
            geometry["font_size"], geometry["alignments"] = _table_text_style(
                document[page_index], geometry["bbox"], geometry["x_bounds"], fields)
            parts = [{"page": page_index, "geometry": geometry, "title": ""}]
        if not parts:
            raise ValueError("No lined Item/Qty table was detected. Use manual table mapping with page, rectangle, and columns.")
        code_rows = dict_rows(con.execute("""SELECT b.item,b.qty,b.part_key,b.part_number_raw,p.part_number,b.description,b.material
                                            FROM bom_lines b LEFT JOIN parts p ON p.key=b.part_key
                                            WHERE b.assembly_code=? ORDER BY b.sort,b.id""", (code,)))
        table_for_item = {}
        for table_index, part_table in enumerate(parts):
            for item in part_table["geometry"].get("source_items", []):
                if clean(item):
                    table_for_item.setdefault(clean(item), table_index)
        assigned_rows = [[] for _ in parts]
        preceding_table = 0
        for line in code_rows:
            item = clean(line.get("item"))
            table_index = table_for_item.get(item, preceding_table)
            assigned_rows[table_index].append(line)
            preceding_table = table_index
        for table_index, part_table in enumerate(parts):
            geometry = part_table["geometry"]
            header = geometry["headers"]
            rows = []
            for line in assigned_rows[table_index]:
                values = []
                for field in geometry["fields"]:
                    if field == "part_name":
                        pn = clean(line["part_number"] or line["part_number_raw"])
                        values.append(f"{pn} - {clean(line['description'])}".strip(" -"))
                    elif field == "part_number":
                        values.append(clean(line["part_number"] or line["part_number_raw"]))
                    elif field == "qty":
                        values.append(f"{float(line['qty'] or 0):g}")
                    else:
                        values.append(clean(line.get(field, "")))
                rows.append(values)
            geometry["source_items"] = [clean(line.get("item")) for line in assigned_rows[table_index]
                                        if clean(line.get("item"))]
            page = document[part_table["page"]]
            x0, y0, x1, y1 = geometry["bbox"]
            page.add_redact_annot(module.Rect(x0, y0, x1, y1), fill=(1, 1, 1))
            header_index = geometry.get("header_index", 0)
            part_table["rows"] = [*rows, header] if header_index == len(geometry.get("row_heights", [])) - 1 \
                else [header, *rows]
        for history_table in history:
            geometry = history_table["geometry"]
            page = document[history_table["page"]]
            rows = [[clean(value) for value in row] for row in history_table["rows"]]
            header_index = geometry["header_index"]
            description_column = next((index for index, field in enumerate(geometry["fields"])
                                       if field == "description"), None)
            original_heights = geometry.get("row_heights") or [
                (geometry["bbox"][3] - geometry["bbox"][1]) / max(geometry.get("row_count", 1), 1)
            ] * max(geometry.get("row_count", 1), 1)
            history_row_height = original_heights[0] if header_index == len(rows) - 1 else original_heights[-1]
            description = history_description or pending_bom_changes(con, code)["summary"]
            if description_column is not None:
                bounds = geometry["x_bounds"]
                description = _fit_history_summary(
                    description, bounds[description_column + 1] - bounds[description_column],
                    float(geometry.get("font_size", 9)), history_row_height)
            new_row = []
            for field in geometry["fields"]:
                new_row.append({"zone": "ALL", "sheet": "1", "revision": revision,
                                "description": description,
                                "date": datetime.now().strftime("%d/%m/%Y"),
                                "approved": approved_by or "TG"}.get(field, ""))
            insert_at = 0 if header_index == len(rows) - 1 else len(rows)
            rows.insert(insert_at, new_row)
            x0, y0, x1, y1 = geometry["bbox"]
            if insert_at == 0:
                y0 -= history_row_height
                if y0 < page.rect.y0:
                    raise ValueError("There is no room above the Revision History table for another row.")
                geometry["row_heights"] = [history_row_height, *original_heights]
                old_bounds = geometry.get("row_bounds", [y0 + history_row_height])
                geometry["row_bounds"] = [y0, *old_bounds]
            else:
                y1 += history_row_height
                if y1 > page.rect.y1:
                    raise ValueError("There is no room below the Revision History table for another row.")
                geometry["row_heights"] = [*original_heights, history_row_height]
                geometry["row_bounds"] = [*geometry.get("row_bounds", []), y1]
            geometry["bbox"] = (x0, y0, x1, y1)
            geometry["row_count"] = len(rows)
            history_table["rows"] = rows
            page.add_redact_annot(module.Rect(x0, y0, x1, y1), fill=(1, 1, 1))
        warnings = []
        title_replacements = []
        old_revision = _drawing_revision(dict(row))
        for page_index, page in enumerate(document):
            text_dict = page.get_text("dict")
            spans = [span for block in text_dict.get("blocks", []) for line in block.get("lines", [])
                     for span in line.get("spans", [])]
            labels = [span for span in spans if "revision" in clean(span.get("text")).lower()]
            replacement = None
            direct = next((span for span in spans if old_revision and
                           module.Rect(span["bbox"]).width >= module.Rect(span["bbox"]).height and
                           re.search(rf"\bREV(?:ISION)?\s*[:#-]?\s*{re.escape(old_revision)}\b",
                                     clean(span.get("text")), re.I)), None)
            if direct:
                text = clean(direct.get("text"))
                replacement_text = re.sub(rf"(\bREV(?:ISION)?\s*[:#-]?\s*){re.escape(old_revision)}\b",
                                          rf"\g<1>{revision}", text, flags=re.I)
                replacement = (module.Rect(direct["bbox"]), float(direct.get("size", 8)), replacement_text)
                page.add_redact_annot(replacement[0], fill=(1, 1, 1))
            for label in labels:
                if replacement:
                    break
                label_rect = module.Rect(label["bbox"])
                candidates = [span for span in spans if clean(span.get("text")) == old_revision and old_revision and
                              module.Rect(span["bbox"]).x0 >= label_rect.x0 - 10 and
                              abs(module.Rect(span["bbox"]).y0 - label_rect.y0) <= 50]
                if candidates:
                    target = min(candidates, key=lambda span: abs(module.Rect(span["bbox"]).x0 - label_rect.x1))
                    replacement = (module.Rect(target["bbox"]), float(target.get("size", 8)), revision)
                    page.add_redact_annot(replacement[0], fill=(1, 1, 1))
                    break
            if replacement:
                title_replacements.append((page_index, *replacement))
            elif old_revision:
                warnings.append(f"Revision text {old_revision} was not found beside a REVISION label on page {page_index + 1}.")
        for page in document:
            if page.first_annot:
                page.apply_redactions(images=0, graphics=0, text=0)
        pending = pending_bom_changes(con, code)
        changed_items = {clean(change["item"]) for change in pending["changes"]} if highlight_changed else set()
        for part_table in parts:
            try:
                _draw_pdf_table(document[part_table["page"]], part_table["geometry"],
                                part_table["rows"], part_table["title"], changed_items)
            except ValueError as exc:
                items = part_table["geometry"].get("source_items", [])
                item_range = f"items {items[0]}–{items[-1]}" if items else "unassigned items"
                raise ValueError(f"Parts table on page {part_table['page'] + 1} ({item_range}) overflowed: {exc}") from exc
        for history_table in history:
            _draw_pdf_table(document[history_table["page"]], history_table["geometry"],
                            history_table["rows"])
        for page_index, rect, font_size, text in title_replacements:
            document[page_index].insert_text((rect.x0, rect.y1 - 1), text,
                                             fontname="helv", fontsize=max(5, font_size))
        updated = document.tobytes(garbage=4, deflate=True)
        result_doc = module.open(stream=updated, filetype="pdf")
        try:
            after_pix = result_doc[0].get_pixmap(matrix=module.Matrix(1, 1), alpha=False).tobytes("png")
        finally:
            result_doc.close()
        metadata = []
        for page_index in sorted({table["page"] for table in parts}):
            page_tables = [{**table["geometry"], "title": table["title"]}
                           for table in parts if table["page"] == page_index]
            revision_history = next(({"geometry": item["geometry"], "rows": item["rows"]} for item in history
                                     if item["page"] == page_index), {})
            metadata.append({"page": page_index, "geometry": {**page_tables[0], "tables": page_tables},
                             "revhist": revision_history})
        return {"pdf": updated, "before_png": base64.b64encode(before_pix).decode("ascii"),
                "after_png": base64.b64encode(after_pix).decode("ascii"),
                "metadata": metadata, "warnings": warnings}
    finally:
        document.close()


def watch_paths(con: sqlite3.Connection) -> tuple[Path, Path]:
    values = {row["key"]: row["value"] for row in con.execute(
        "SELECT key,value FROM settings WHERE key IN ('images_folder','drawings_folder')")}
    return (Path(values.get("images_folder") or IMAGES_IN).expanduser(),
            Path(values.get("drawings_folder") or DRAWINGS_IN).expanduser())


def ensure_watch_folders(con: sqlite3.Connection) -> tuple[Path, Path]:
    images_folder, drawings_folder = watch_paths(con)
    images_folder.mkdir(parents=True, exist_ok=True)
    drawings_folder.mkdir(parents=True, exist_ok=True)
    return images_folder, drawings_folder


def resolve_image_code(con: sqlite3.Connection, code: str) -> str | None:
    value = clean(code).strip()
    if not value:
        return None
    assembly = con.execute("SELECT code FROM assemblies WHERE upper(code)=upper(?)", (value,)).fetchone()
    if assembly:
        return assembly["code"]
    part = con.execute("""SELECT key,g_number,part_number FROM parts
                          WHERE upper(key)=upper(?) OR upper(g_number)=upper(?) OR upper(part_number)=upper(?)
                          ORDER BY CASE WHEN upper(key)=upper(?) THEN 0 WHEN upper(g_number)=upper(?) THEN 1 ELSE 2 END
                          LIMIT 1""", (value, value, value, value, value)).fetchone()
    if not part:
        return None
    if part["g_number"] and part["g_number"].upper() == value.upper():
        return part["g_number"]
    return part["key"]


def catalogue_price_candidates(path: str | Path) -> dict[str, float]:
    module = _pymupdf()
    document = module.open(path)
    prices = {}
    pattern = re.compile(r"\n((?:G|HW|KIT|Kit|ASM)[\w.\-]+)\n(.*?)\nAUD \$([\d,.]+)", re.S | re.I)
    try:
        for page in document:
            text = page.get_text()
            if "PART NUMBER" not in text.upper():
                continue
            for match in pattern.finditer(text):
                try:
                    prices[match.group(1).upper()] = float(match.group(3).replace(",", ""))
                except ValueError:
                    continue
    finally:
        document.close()
    return prices


def apply_catalogue_prices(con: sqlite3.Connection, prices: dict[str, float]) -> dict:
    matches = defaultdict(set)
    for row in con.execute("SELECT key,g_number,part_number FROM parts"):
        for code in (row["key"], row["g_number"], row["part_number"]):
            if clean(code):
                matches[clean(code).upper()].add(("parts", "key", row["key"]))
    for row in con.execute("SELECT code FROM assemblies"):
        matches[clean(row["code"]).upper()].add(("assemblies", "code", row["code"]))
    counts = {"updated": 0, "unchanged": 0, "unmatched": 0}
    for code, price in prices.items():
        targets = matches.get(clean(code).upper(), set())
        if not targets:
            counts["unmatched"] += 1
            continue
        for table, key_field, key in targets:
            old = con.execute(f"SELECT catalogue_rrp_aud FROM {table} WHERE {key_field}=?", (key,)).fetchone()
            if old and number(old["catalogue_rrp_aud"]) is not None and \
                    math.isclose(float(old["catalogue_rrp_aud"]), float(price), rel_tol=0, abs_tol=1e-9):
                counts["unchanged"] += 1
                continue
            con.execute(f"UPDATE {table} SET catalogue_rrp_aud=? WHERE {key_field}=?", (price, key))
            counts["updated"] += 1
    return counts


def extract_catalogue_prices(path: str | Path, con: sqlite3.Connection) -> dict:
    return apply_catalogue_prices(con, catalogue_price_candidates(path))


def store_image(con: sqlite3.Connection, code: str, payload: bytes, extension: str, source: str,
                source_mtime: float | None = None) -> str:
    canonical = resolve_image_code(con, code)
    if not canonical:
        return "unmatched"
    extension = extension.lower()
    if extension == ".jpeg":
        extension = ".jpg"
    if extension not in (".png", ".jpg", ".webp"):
        return "unmatched"
    filename = re.sub(r"[^A-Za-z0-9_.-]+", "_", canonical) + extension
    digest = hashlib.sha256(payload).hexdigest()
    old = con.execute("SELECT * FROM images WHERE lower(code)=lower(?)", (canonical,)).fetchone()
    if old and source_mtime is not None and old["mtime"] is not None and old["mtime"] > source_mtime:
        return "unchanged"
    if old and old["sha256"] == digest and (IMAGES / old["filename"]).is_file():
        return "unchanged"
    IMAGES.mkdir(parents=True, exist_ok=True)
    (IMAGES / filename).write_bytes(payload)
    con.execute("""INSERT INTO images(code,filename,sha256,source,ts,mtime) VALUES(?,?,?,?,?,?)
        ON CONFLICT(code) DO UPDATE SET filename=excluded.filename,sha256=excluded.sha256,
        source=excluded.source,ts=excluded.ts,mtime=excluded.mtime""",
                (canonical, filename, digest, source, now(), source_mtime or datetime.now().timestamp()))
    return "updated" if old else "added"


def catalogue_image_candidates(path: str | Path) -> list[dict]:
    module = _pymupdf()
    document = module.open(path)
    candidates = []
    try:
        for page in document:
            match = re.search(r"\bPART\s*NO\.?\s*[:#]?\s*([A-Z0-9][A-Z0-9._/-]*)",
                              page.get_text(), re.IGNORECASE)
            if not match:
                continue
            code = match.group(1).rstrip(".,;:")
            chosen = None
            for image in page.get_images(full=True):
                xref = int(image[0])
                if not xref:
                    continue
                try:
                    if any(rect.y0 < 200 for rect in page.get_image_rects(xref)):
                        chosen = document.extract_image(xref)
                        break
                except Exception:
                    continue
            candidates.append({"code": code, "payload": chosen["image"] if chosen else None,
                               "extension": "." + chosen["ext"] if chosen else "",
                               "reason": "" if chosen else "No image appears above the 200 pt page position."})
    finally:
        document.close()
    return candidates


def extract_catalogue_images(path: str | Path, con: sqlite3.Connection, source: str = "catalogue") -> dict:
    result = {"added": 0, "updated": 0, "unchanged": 0, "unmatched": 0}
    source_mtime = Path(path).stat().st_mtime
    result["catalogue_prices"] = extract_catalogue_prices(path, con)
    for candidate in catalogue_image_candidates(path):
        if not candidate["payload"]:
            result["unmatched"] += 1
            continue
        status = store_image(con, candidate["code"], candidate["payload"], candidate["extension"],
                             source, source_mtime)
        result[status if status in result else "unmatched"] += 1
    con.commit()
    return result


def preview_image_upload(name: str, content: bytes, con: sqlite3.Connection) -> dict:
    suffix = Path(name).suffix.lower()
    images = []
    prices = {}
    if suffix == ".pdf":
        temp_pdf = DATA / f".catalogue_{uuid.uuid4().hex}.pdf"
        try:
            temp_pdf.write_bytes(content)
            prices = catalogue_price_candidates(temp_pdf)
            images = catalogue_image_candidates(temp_pdf)
        finally:
            temp_pdf.unlink(missing_ok=True)
    elif suffix == ".zip":
        expanded = 0
        with zipfile.ZipFile(io.BytesIO(content)) as archive:
            for info in archive.infolist():
                extension = Path(info.filename).suffix.lower()
                if info.is_dir() or extension not in (".png", ".jpg", ".jpeg", ".webp"):
                    continue
                expanded += info.file_size
                if expanded > MAX_UPLOAD or info.file_size > MAX_UPLOAD:
                    raise ValueError("Image archive expands beyond the upload limit.")
                image_name = Path(info.filename).name
                images.append({"code": Path(image_name).stem, "payload": archive.read(info),
                               "extension": extension, "reason": ""})
    elif suffix in (".png", ".jpg", ".jpeg", ".webp"):
        images.append({"code": Path(name).stem, "payload": content, "extension": suffix, "reason": ""})
    else:
        raise ValueError("Choose a catalogue PDF, image ZIP, or named image.")

    matched, unmatched, pending = [], [], []
    for candidate in images:
        canonical = resolve_image_code(con, candidate["code"])
        if not canonical:
            unmatched.append({"code": candidate["code"], "reason": "No matching part, kit or assembly."})
            continue
        if not candidate["payload"]:
            unmatched.append({"code": candidate["code"], "reason": candidate["reason"] or "No image was extracted."})
            continue
        candidate = {**candidate, "canonical": canonical}
        pending.append(candidate)
        matched.append({"code": canonical, "source_code": candidate["code"]})
    token = uuid.uuid4().hex
    PREVIEWS[token] = {"mode": "images", "name": name, "images": pending, "prices": prices}
    return {"preview_id": token, "filename": name, "matched": matched, "unmatched": unmatched,
            "catalogue_prices": len(prices)}


def commit_image_upload(preview_id: str, con: sqlite3.Connection) -> dict:
    pending = PREVIEWS.get(preview_id)
    if not pending or pending.get("mode") != "images":
        raise ValueError("Image preview has expired; upload the file again.")
    counts = {"added": 0, "updated": 0, "unchanged": 0, "unmatched": 0}
    for image in pending["images"]:
        status = store_image(con, image["canonical"], image["payload"], image["extension"],
                             f"upload:{pending['name']}")
        counts[status if status in counts else "unmatched"] += 1
    counts["catalogue_prices"] = apply_catalogue_prices(con, pending.get("prices", {}))
    con.commit()
    PREVIEWS.pop(preview_id, None)
    return counts


def _filename_code(value: str) -> str:
    return re.sub(r"[^a-z0-9]", "", value.lower())


def match_watched_assembly(con: sqlite3.Connection, path: Path) -> str | None:
    stem = path.stem
    mapping = con.execute("SELECT assembly_code FROM folder_mappings WHERE lower(stem)=lower(?)",
                          (stem,)).fetchone()
    if mapping and con.execute("SELECT 1 FROM assemblies WHERE code=?", (mapping["assembly_code"],)).fetchone():
        return mapping["assembly_code"]
    filename = _filename_code(stem)
    candidates = []
    for row in con.execute("SELECT code,drawing_ref FROM assemblies WHERE active=1"):
        for token in (clean(row["code"]), clean(row["drawing_ref"])):
            normalized = _filename_code(token)
            if normalized and normalized in filename:
                candidates.append((len(normalized), row["code"]))
    return max(candidates)[1] if candidates else None


def _attach_watched_file(con: sqlite3.Connection, code: str, path: Path, digest: str) -> str:
    suffix = path.suffix.lower()
    name = path.name.lower()
    kind = "PRODUCTION PACK" if "pack" in name or suffix in (".xlsx", ".xlsm", ".docx") else "DRAWING"
    latest = latest_file_revision(con, code, kind)
    if latest and latest.get("sha256") == digest:
        return "unchanged"
    folder = FILES / re.sub(r"[^A-Za-z0-9_.-]", "_", code)
    folder.mkdir(parents=True, exist_ok=True)
    filename = path.name
    stored = folder / f"{uuid.uuid4().hex[:8]}_{filename}"
    shutil.copy2(path, stored)
    revision = ""
    rev_match = re.search(r"\bREV(?:ISION)?\s*[-_ ]*([A-Z]{1,3}|\d{1,3})\b", path.stem, re.I)
    if rev_match:
        revision = rev_match.group(1).upper()
    cursor = con.execute("""INSERT INTO files(assembly_code,kind,filename,stored_path,revision,uploaded,sha256)
        VALUES(?,?,?,?,?,?,?)""", (code, kind, filename, str(stored.relative_to(DATA)), revision, now(), digest))
    if kind == "DRAWING":
        row = dict(con.execute("SELECT * FROM files WHERE id=?", (cursor.lastrowid,)).fetchone())
        detected = _drawing_revision(row)
        if detected:
            con.execute("UPDATE files SET revision=? WHERE id=?", (detected, cursor.lastrowid))
    return "attached"


def unmatched_folder_files(con: sqlite3.Connection) -> list[dict]:
    rows = []
    for row in con.execute("SELECT path,result FROM folder_scan ORDER BY path"):
        try:
            result = json.loads(row["result"] or "{}")
        except ValueError:
            result = {}
        if result.get("unmatched"):
            filename = Path(row["path"]).name
            import_mode = ""
            if Path(filename).suffix.lower() in (".xlsx", ".xlsm"):
                try:
                    import_mode = detect_import_mode(Path(row["path"]), "workbook")
                except Exception:
                    import_mode = ""
            rows.append({"path": row["path"], "filename": filename,
                         "message": result.get("message", "No matching product found"),
                         "suggested_assembly": suggested_watched_assembly(con, filename),
                         "import_mode": import_mode,
                         "kind": "PRODUCTION PACK" if "pack" in filename.lower() else "DRAWING"})
    return rows


def scan_watched_folders(con: sqlite3.Connection) -> dict:
    images_folder, drawings_folder = ensure_watch_folders(con)
    counts = {"new_images": 0, "updated_images": 0, "drawings_attached": 0,
              "catalogue_prices_updated": 0, "catalogue_prices_unmatched": 0,
              "unmatched": 0, "skipped": 0, "errors": []}
    image_extensions = {".png", ".jpg", ".jpeg", ".webp"}

    def record(path: Path, size: int, mtime: float, digest: str, result: dict) -> None:
        con.execute("""INSERT INTO folder_scan(path,size,mtime,sha256,result,scanned) VALUES(?,?,?,?,?,?)
            ON CONFLICT(path) DO UPDATE SET size=excluded.size,mtime=excluded.mtime,
            sha256=excluded.sha256,result=excluded.result,scanned=excluded.scanned""",
                    (str(path.resolve()), size, mtime, digest, json.dumps(result), now()))

    for path in sorted(images_folder.rglob("*")):
        if not path.is_file() or path.suffix.lower() not in image_extensions | {".pdf"}:
            continue
        try:
            stat = path.stat()
            digest = hashlib.sha256(path.read_bytes()).hexdigest()
        except OSError as exc:
            counts["errors"].append(f"{path}: {exc}")
            continue
        scan_path = str(path.resolve())
        old = con.execute("SELECT sha256 FROM folder_scan WHERE path=?", (scan_path,)).fetchone()
        if old and old["sha256"] == digest:
            if path.suffix.lower() == ".pdf":
                price_result = extract_catalogue_prices(path, con)
                counts["catalogue_prices_updated"] += price_result["updated"]
                counts["catalogue_prices_unmatched"] += price_result["unmatched"]
            counts["skipped"] += 1
            continue
        result = {"unmatched": False, "message": ""}
        if path.suffix.lower() == ".pdf":
            try:
                image_result = extract_catalogue_images(path, con, f"catalogue:{path.name}")
                counts["new_images"] += image_result["added"]
                counts["updated_images"] += image_result["updated"]
                counts["unmatched"] += image_result["unmatched"]
                counts["catalogue_prices_updated"] += image_result["catalogue_prices"]["updated"]
                counts["catalogue_prices_unmatched"] += image_result["catalogue_prices"]["unmatched"]
                result.update(image_result=image_result,
                              unmatched=bool(image_result["unmatched"]),
                              message=f"{image_result['unmatched']} catalogue page(s) had no matching image")
            except Exception as exc:
                counts["errors"].append(str(exc))
                result.update(unmatched=True, message=str(exc))
        else:
            code = resolve_image_code(con, path.stem)
            status = store_image(con, code or path.stem, path.read_bytes(), path.suffix, f"folder:{path}",
                                 stat.st_mtime)
            if status == "added":
                counts["new_images"] += 1
            elif status == "updated":
                counts["updated_images"] += 1
            elif status == "unmatched":
                counts["unmatched"] += 1
                result.update(unmatched=True, message=f"No product matches {path.name}")
        record(path, stat.st_size, stat.st_mtime, digest, result)

    for path in sorted(drawings_folder.rglob("*")):
        if not path.is_file() or path.suffix.lower() not in (".pdf", ".xlsx", ".xlsm", ".docx"):
            continue
        try:
            stat = path.stat()
            digest = hashlib.sha256(path.read_bytes()).hexdigest()
        except OSError as exc:
            counts["errors"].append(f"{path}: {exc}")
            continue
        scan_path = str(path.resolve())
        old = con.execute("SELECT sha256 FROM folder_scan WHERE path=?", (scan_path,)).fetchone()
        if old and old["sha256"] == digest:
            counts["skipped"] += 1
            continue
        code = match_watched_assembly(con, path)
        result = {"unmatched": False, "message": ""}
        if not code:
            counts["unmatched"] += 1
            result.update(unmatched=True, message="Choose the assembly for this file.")
        else:
            try:
                status = _attach_watched_file(con, code, path, digest)
                if status == "attached":
                    counts["drawings_attached"] += 1
                result.update(assembly_code=code, status=status)
            except Exception as exc:
                counts["errors"].append(f"{path}: {exc}")
                result.update(unmatched=True, message=str(exc))
        record(path, stat.st_size, stat.st_mtime, digest, result)
    con.commit()
    counts["unmatched_files"] = unmatched_folder_files(con)
    return counts


def copy_data_folder(destination: str | Path) -> None:
    target = Path(destination).expanduser().resolve()
    source = DATA.resolve()
    if target == source or source in target.parents:
        raise ValueError("Choose a different data folder outside the current data folder.")
    if (target / "assemblies.db").exists():
        raise ValueError("That folder already has Assembly Builder data; choose an empty folder, or switch without copying.")
    target.mkdir(parents=True, exist_ok=True)
    if DB_PATH.is_file():
        source_db = db()
        target_db = sqlite3.connect(target / "assemblies.db", timeout=10)
        try:
            source_db.backup(target_db)
        finally:
            target_db.close()
            source_db.close()
    for folder_name in ("raw", "files", "exports", "images", "images_in", "drawings_in"):
        origin = source / folder_name
        if origin.is_dir():
            shutil.copytree(origin, target / folder_name, dirs_exist_ok=True)


def write_data_dir_config(destination: str | Path, copy_current: bool = False) -> str:
    target = Path(destination).expanduser().resolve()
    if copy_current:
        copy_data_folder(target)
    try:
        config = json.loads(CONFIG_PATH.read_text(encoding="utf-8")) if CONFIG_PATH.exists() else {}
    except (OSError, ValueError):
        config = {}
    config["data_dir"] = str(target)
    CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
    temporary = CONFIG_PATH.with_suffix(".tmp")
    temporary.write_text(json.dumps(config, indent=2) + "\n", encoding="utf-8")
    temporary.replace(CONFIG_PATH)
    return str(target)


def part_where_used_costs(con: sqlite3.Connection, key: str, destination: str = "AU") -> list[dict]:
    usages = []
    for assembly in con.execute("SELECT code,name,type FROM assemblies WHERE active=1 ORDER BY code"):
        code = assembly["code"]
        try:
            lines = explode_bom(con, code)
        except ValueError:
            continue
        quantity = sum(number(line.get("qty"), 0) or 0 for line in lines if line.get("part_key") == key)
        if not quantity:
            continue
        scope = "kit" if clean(assembly["type"]).upper() == "KIT" else "assembly_bom"
        try:
            result = evaluate_cost_product(con, code, scope, destination)
            usages.append({"code": code, "name": assembly["name"], "quantity": quantity,
                           "landed_usd": result.get("landed_usd"), "unpriced": result.get("unpriced"),
                           "missing_reason": result.get("missing_reason")})
        except ValueError as exc:
            usages.append({"code": code, "name": assembly["name"], "quantity": quantity,
                           "landed_usd": None, "unpriced": True, "missing_reason": str(exc)})
    return usages


def product_image_available(con: sqlite3.Connection, code: str) -> bool:
    image = con.execute("SELECT filename FROM images WHERE lower(code)=lower(?)", (code,)).fetchone()
    if not image:
        part = con.execute("SELECT g_number FROM parts WHERE lower(key)=lower(?)", (code,)).fetchone()
        if part and part["g_number"]:
            image = con.execute("SELECT filename FROM images WHERE lower(code)=lower(?)",
                                (part["g_number"],)).fetchone()
    return bool(image and (IMAGES / image["filename"]).is_file())


def cost_dashboard_rows(con: sqlite3.Connection, kind: str, destination: str,
                        below_target: bool = False, unpriced_only: bool = False) -> list[dict]:
    kind = kind.lower()
    if kind == "part":
        products = dict_rows(con.execute(
            """SELECT key AS code,part_number,g_number,description,classification,supplier,exw_cny,web_rrp_aud,
                      local_supply,origin,origin_currency FROM parts
               WHERE upper(key) NOT LIKE 'ASM-%' AND upper(key) NOT LIKE 'KIT-%' ORDER BY key"""))
        scope = "part"
    else:
        type_filter = "type='KIT'" if kind == "kit" else "type='ASSEMBLY'"
        products = dict_rows(con.execute(
            f"""SELECT code,name,type AS classification,'' AS supplier,exw_cny,reference_landed_usd,
                web_rrp_aud,local_supply,origin,origin_currency,
                (SELECT COUNT(*) FROM bom_lines b WHERE b.assembly_code=assemblies.code) line_count
                FROM assemblies WHERE {type_filter} ORDER BY code"""))
        scope = kind
    issue_counts_by_code = defaultdict(Counter)
    if kind != "part":
        for finding in bom_check(con, inspect_drawing_text=False):
            issue_counts_by_code[finding["code"]][finding["severity"]] += 1
    rows = []
    for product in products:
        try:
            result = evaluate_cost_product(con, product["code"], scope, destination)
        except ValueError as exc:
            result = {"po_value_usd": None, "landed_usd": None, "landed_aud": None, "rrp_aud": None,
                      "web_rrp_aud": None, "web": {"margin_pct": None, "below_target": False},
                      "tier1": {"margin_pct": None, "below_target": False},
                      "tier2": {"margin_pct": None, "below_target": False}, "unpriced": True,
                      "missing_reason": str(exc), "blocks": []}
        below = any((result.get(key) or {}).get("below_target") for key in ("web", "tier1", "tier2"))
        if below_target and not below:
            continue
        if unpriced_only and not result.get("unpriced"):
            continue
        bom_result = None
        if kind == "assembly":
            try:
                bom_result = evaluate_cost_product(con, product["code"], "assembly_bom", destination)
            except ValueError as exc:
                bom_result = {"landed_usd": None, "unpriced": True, "missing_reason": str(exc)}
        contributions = [{"label": block.get("label") or block.get("type"),
                          "usd": block.get("contribution", 0)}
                         for block in result.get("blocks", []) if block.get("type") != "fx" and
                         not block.get("override")]
        issue_counts = issue_counts_by_code.get(product["code"], Counter())
        rows.append({"code": product["code"], "description": product.get("description") or product.get("name") or "",
                     "classification": product.get("classification") or "",
                     "supplier": product.get("supplier") or "", "po_value_usd": result.get("po_value_usd"),
                     "landed_usd": result.get("landed_usd"),
                     "calculated_landed_usd": result.get("calculated_landed_usd", result.get("landed_usd")),
                     "landed_aud": result.get("landed_aud"),
                     "rrp_usd": result.get("rrp_usd"), "rrp_aud": result.get("rrp_aud"),
                     "web_rrp_aud": result.get("web_rrp_aud"),
                     "sheet_web_rrp_aud": result.get("sheet_web_rrp_aud"),
                     "catalogue_rrp_aud": result.get("catalogue_rrp_aud"),
                     "catalogue_price_differs": result.get("catalogue_price_differs", False),
                     "sheet_margin_pct": result.get("sheet_margin_pct"),
                     "retained_margin_pct": (result.get("web") or {}).get("margin_pct"),
                     "tier1_margin_pct": (result.get("tier1") or {}).get("margin_pct"),
                     "tier2_margin_pct": (result.get("tier2") or {}).get("margin_pct"),
                     "below_target": below, "unpriced": bool(result.get("unpriced")),
                     "local_supply": bool(result.get("local_supply")),
                     "origin": result.get("origin") or product.get("origin") or "CN",
                     "origin_currency": result.get("origin_currency") or product.get("origin_currency") or "",
                     "duty_pct": result.get("duty_pct"),
                     "duty_source": result.get("duty_source") or "default",
                     "au_sheet_overrides_ignored": result.get("au_sheet_overrides_ignored", False),
                     "missing_reason": result.get("missing_reason") or "",
                     "contributions": contributions, "image_code": product["code"],
                     "has_image": product_image_available(con, product["code"]),
                     "g_number": product.get("g_number"), "exw_cny": product.get("exw_cny"),
                     "web_rrp_usd": result.get("web_rrp_usd"), "profit_usd": result.get("profit_usd"),
                     "line_count": product.get("line_count"),
                     "china_price_usd": result.get("po_value_usd")
                     if kind == "assembly" and not result.get("fallback_from_bom") else None,
                     "bom_rollup_usd": bom_result.get("landed_usd")
                     if bom_result and product.get("line_count") and
                     "No BOM" not in (bom_result.get("missing_reason") or "") else None,
                     "bom_rollup_unpriced": bom_result.get("unpriced") if bom_result else None,
                     "bom_rollup_no_bom": bool(bom_result and (not product.get("line_count") or
                         bom_result.get("no_bom") or "No BOM" in (bom_result.get("missing_reason") or ""))),
                     "your_figure_usd": result.get("reference_landed_usd"),
                     "gap_usd": result.get("gap_usd"), "gap_pct": result.get("gap_pct"),
                     "landed_label": "from BOM" if result.get("fallback_from_bom") else "",
                     "kit_reference_landed_usd": result.get("kit_reference_landed_usd"),
                     "kit_contents_landed_usd": result.get("kit_contents_landed_usd"),
                     "kit_labour_delta_usd": result.get("kit_labour_delta_usd"),
                     "part_number": product.get("part_number") or product.get("code"),
                     "used_in_count": con.execute(
                         "SELECT COUNT(DISTINCT assembly_code) FROM bom_lines WHERE part_key=?",
                         (product["code"],)).fetchone()[0] if kind == "part" else None,
                     "issue_count": con.execute(
                         "SELECT COUNT(*) FROM flags WHERE assembly_code=? AND resolved=0",
                         (product["code"],)).fetchone()[0] if kind != "part" else 0,
                     "issue_red": issue_counts["red"], "issue_amber": issue_counts["amber"]})
    return rows


def _api_json(handler: BaseHTTPRequestHandler, obj, status=200) -> None:
    payload = json.dumps(obj, ensure_ascii=False, default=str).encode()
    handler.send_response(status)
    handler.send_header("Content-Type", "application/json; charset=utf-8")
    handler.send_header("Content-Length", str(len(payload)))
    handler.end_headers()
    handler.wfile.write(payload)


def _allowed_request_hosts(server) -> set[str]:
    bind_address = str(server.server_address[0]).lower().split("%", 1)[0].strip("[]")
    allowed = {"127.0.0.1", "localhost", "::1"}
    if bind_address not in {"127.0.0.1", "localhost", "::1"}:
        allowed.add(bind_address)
        for hostname in {socket.gethostname(), socket.getfqdn()}:
            if hostname:
                allowed.add(hostname.lower())
            try:
                for info in socket.getaddrinfo(hostname, None):
                    allowed.add(info[4][0].lower().split("%", 1)[0])
            except OSError:
                pass
    return allowed


def _allowed_authority(authority: str, allowed: set[str], port: int) -> bool:
    if not authority:
        return False
    try:
        parsed = urlparse(f"//{authority}")
        return not parsed.username and not parsed.password and parsed.hostname is not None and \
            parsed.hostname.lower().split("%", 1)[0] in allowed and parsed.port == port
    except ValueError:
        return False


HTML = r"""<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>PartsBender Assembly Builder</title><style>
:root{--bg:#f4f6f8;--panel:#fff;--ink:#202a34;--muted:#687786;--edge:#d9e0e6;--blue:#145ea8;--gold:#d6a537;--hover:#edf4fb}
[data-theme=dark]{--bg:#141b22;--panel:#1e2933;--ink:#e8edf2;--muted:#a0acb8;--edge:#374552;--blue:#78b9f5;--gold:#e4bd5a;--hover:#263847}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--ink);font:14px system-ui,Segoe UI,sans-serif}header{background:var(--panel);border-bottom:1px solid var(--edge);padding:12px 22px;display:flex;align-items:center;gap:14px;position:sticky;top:0;z-index:5}header img{width:42px;height:42px;object-fit:contain}header h1{font-size:18px;margin:0}header small{color:var(--muted)}header .spacer{flex:1}button,input,select,textarea{font:inherit;color:inherit}button{cursor:pointer;border:1px solid var(--edge);background:var(--panel);border-radius:6px;padding:7px 10px}button:hover,.tab:hover{border-color:var(--blue);color:var(--blue)}button.primary{background:var(--blue);border-color:var(--blue);color:white}.layout{display:flex;min-height:calc(100vh - 67px)}nav{width:190px;padding:16px 10px;background:var(--panel);border-right:1px solid var(--edge)}.tab{display:block;width:100%;text-align:left;border:0;background:transparent;padding:11px;border-radius:6px;color:var(--muted);font-weight:650}.tab.active{background:var(--hover);color:var(--blue)}main{flex:1;padding:24px;max-width:1500px;margin:auto;width:100%}.toolbar{display:flex;gap:9px;flex-wrap:wrap;align-items:center;margin:12px 0}.card{background:var(--panel);border:1px solid var(--edge);border-radius:9px;padding:16px;margin:12px 0;box-shadow:0 2px 8px #1736530a}.grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(240px,1fr));gap:12px}.tile{position:relative;border:1px solid var(--edge);background:var(--panel);border-radius:9px;padding:15px}.tile h3{margin:0 0 5px;color:var(--blue)}.tile .qty{display:flex;align-items:center;gap:8px;margin-top:12px}.qty input{width:60px;text-align:center}.field{border:1px solid var(--edge);border-radius:5px;background:var(--panel);padding:7px}.field.sm{width:90px}input[type=number]{max-width:120px}table{width:100%;border-collapse:collapse;background:var(--panel);font-size:13px}th,td{padding:8px;border-bottom:1px solid var(--edge);text-align:left;vertical-align:top}th{color:var(--muted);font-size:11px;text-transform:uppercase;position:sticky;top:0;background:var(--panel)}.scroll{overflow:auto;max-height:65vh}.muted{color:var(--muted)}.money{font-variant-numeric:tabular-nums}.section{color:var(--blue);font-weight:700;padding-top:18px}.alert{border-left:4px solid #c67b20;background:#fff6e8;padding:10px;margin:10px 0}.split{display:grid;grid-template-columns:1fr 1fr;gap:16px}.pill{border-radius:99px;background:var(--hover);padding:3px 8px;font-size:11px}.actions{display:flex;gap:6px;flex-wrap:wrap}.preview label{display:flex;gap:8px;padding:6px;border-bottom:1px solid var(--edge)}textarea{min-height:70px;width:100%}.hide{display:none}.tabs{display:flex;gap:4px;flex-wrap:wrap}.hint{font-size:12px;color:var(--muted)}a{color:var(--blue)}@media(max-width:700px){.layout{display:block}nav{width:auto;display:flex;overflow:auto;border-right:0;border-bottom:1px solid var(--edge)}nav .tab{width:auto;white-space:nowrap}main{padding:14px}.split{grid-template-columns:1fr}}
@media print{header,nav,.toolbar,.actions,button{display:none!important}.layout{display:block}main{padding:0;max-width:none}.card{box-shadow:none}}
.status-pill{border-radius:99px;padding:3px 9px;font-weight:700}.status-green{background:#d9f3df;color:#17652a}.status-red{background:#fde2e2;color:#9b2020}.status-amber{background:#fff1cc;color:#865c00}.status-info{background:#e2edf8;color:#24547a}button[data-severity=red]{background:#fde2e2;color:#9b2020}button[data-severity=amber]{background:#fff1cc;color:#865c00}button[data-severity=info]{background:#e2edf8;color:#24547a}.finding-line{outline:3px solid #db9c25;background:#fff7dc}.print-header{display:none}@media print{.print-header{display:block;font-weight:700;margin:8px 0}}
.cost-top{display:flex;align-items:flex-start;gap:14px;flex-wrap:wrap}.cost-picker{flex:1;min-width:280px}.cost-product-list{display:grid;grid-template-columns:repeat(auto-fill,minmax(150px,1fr));gap:8px;max-height:210px;overflow:auto;margin-top:8px}.cost-product{display:flex;align-items:center;gap:8px;text-align:left;min-height:58px}.cost-product img,.cost-thumb{width:42px;height:42px;object-fit:contain;border-radius:5px;background:var(--bg)}.cost-product img:not([src]),.cost-thumb:not([src]){display:none}.cost-flow-layout{display:grid;grid-template-columns:minmax(0,2fr) minmax(270px,1fr);gap:14px;align-items:start}.flow-grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(205px,1fr));gap:12px}.flow-card{position:relative;min-width:0;border:1px solid var(--edge);border-radius:9px;padding:12px;background:var(--panel);box-shadow:0 2px 8px #1736530a}.flow-card:not(:nth-child(4n)):after{content:"→";position:absolute;right:-12px;top:44%;z-index:2;color:var(--blue);font-weight:800}.flow-card.disabled{opacity:.55}.flow-head{display:flex;align-items:center;gap:7px}.flow-handle{cursor:grab;color:var(--muted)}.flow-head strong{flex:1}.flow-rate{display:flex;gap:6px;align-items:center;margin:10px 0}.flow-rate input{width:94px}.flow-value{font-variant-numeric:tabular-nums;font-weight:700}.contribution-chip{display:inline-block;border-radius:99px;background:var(--hover);padding:3px 8px;font-size:11px}.cost-side{position:sticky;top:84px}.contribution-bar{display:flex;height:18px;overflow:hidden;border-radius:99px;background:var(--edge);margin:10px 0}.contribution-bar span{min-width:2px}.margin-chip{display:inline-block;border-radius:99px;padding:3px 8px;margin:2px;font-size:11px;background:#d9f3df;color:#17652a}.margin-chip.below{background:#fde2e2;color:#9b2020}.cost-dashboard-table td{vertical-align:middle}.cost-dashboard-table tr[data-action]{cursor:pointer}.cost-dashboard-table tr[data-action]:hover{background:var(--hover)}.sortable{cursor:pointer}.cost-dash-bar{display:flex;width:150px;height:12px;border-radius:99px;overflow:hidden;background:var(--edge)}.scope-tabs button.active,.destination-tabs button.active{background:var(--blue);color:#fff;border-color:var(--blue)}@media(max-width:900px){.cost-flow-layout{grid-template-columns:1fr}.cost-side{position:static}.flow-card:not(:nth-child(4n)):after{display:none}}
</style></head><body><header><img src="/logo.png" alt=""><div><h1>PB Assembly Builder</h1><small>Local BOM purchasing · costing · revision control</small></div><span class="spacer"></span><button onclick="toggleTheme()">☼ Theme</button></header><div class="layout"><nav id="nav"></nav><main id="app">Loading…</main></div><script>
const $=s=>document.querySelector(s), esc=s=>String(s??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
let tab='DASHBOARD',order=JSON.parse(localStorage.getItem('ab-order')||'{}'),currentAssembly='',previewId='',pricePreview='';
async function api(path,opts={}){if(opts.method&&opts.method!=='GET')opts.headers={...opts.headers,'X-PB-App':'1'};const r=await fetch('/api/'+path,opts);let d;if((r.headers.get('content-type')||'').includes('json'))d=await r.json();else d=await r.blob();if(!r.ok)throw Error(d.error||r.statusText);return d}
function json(method,obj){return {method,headers:{'Content-Type':'application/json','X-PB-App':'1'},body:JSON.stringify(obj)}}
function nav(){const tabs=['DASHBOARD','COST-DASHBOARD','ORDER','BOM-CHECK','ASSEMBLIES','PARTS','COSTING','SETTINGS','DATA'];$('#nav').innerHTML=tabs.map(x=>`<button class="tab ${x===tab?'active':''}" data-action="go" data-tab="${x}" ${x===tab?'aria-current="page"':''}>${x==='BOM-CHECK'?'BOM CHECK':x==='COST-DASHBOARD'?'COST DASHBOARD':x}</button>`).join('')}
function go(t){tab=t;nav();render().catch(error)}
function error(e){$('#app').insertAdjacentHTML('afterbegin',`<div class="alert">${esc(e.message||e)}</div>`)}
function toggleTheme(){document.documentElement.dataset.theme=document.documentElement.dataset.theme==='dark'?'':'dark';localStorage.setItem('ab-theme',document.documentElement.dataset.theme)}
if(localStorage.getItem('ab-theme'))document.documentElement.dataset.theme=localStorage.getItem('ab-theme');
function fmt(v){return v==null?'—':Number(v).toFixed(2)}
async function render(){nav();if(tab==='DASHBOARD')await dashboardView();else if(tab==='COST-DASHBOARD')await costDashboardView();else if(tab==='ORDER')await orderView();else if(tab==='BOM-CHECK')await bomCheckView();else if(tab==='ASSEMBLIES')await assemblyView();else if(tab==='PARTS')await partsView();else if(tab==='COSTING')await costingView();else if(tab==='SETTINGS')await settingsView();else await dataView();const title=($('#app h2')?.textContent||'').toUpperCase();if(title.startsWith('COST DASHBOARD'))tab='COST-DASHBOARD';else if(title.startsWith('BOM CHECK'))tab='BOM-CHECK';else if(['DASHBOARD','ORDER','ASSEMBLIES','PARTS','COSTING','SETTINGS','DATA'].includes(title))tab=title;nav()}
async function dashboardView(){const d=await api('dashboard');$('#app').innerHTML=`<h2>DASHBOARD</h2><div class="toolbar"><button data-action="open-bom-check">Open BOM Check</button></div><div class="scroll"><table><thead><tr><th>Assembly / Kit</th><th>BOM rev</th><th>Drawing rev</th><th>Production pack rev</th><th>Alignment</th><th>Pending changes</th><th>BOM Check</th><th>Missing prices</th><th>Last issued</th><th>Resend</th></tr></thead><tbody>${d.assemblies.map(a=>`<tr><td><button data-action="open-assembly" data-code="${esc(a.code)}">${esc(a.code)}</button><br>${esc(a.name||'')}</td><td>${esc(a.revision||'—')}</td><td>${esc(a.drawing_rev||'—')}</td><td>${esc(a.pack_rev||'—')}</td><td><span class="status-pill status-${a.status==='green'?'green':'red'}">${a.status==='cycle'?'CYCLE':a.status==='green'?'ALIGNED':'NOT ALIGNED'}</span></td><td>${a.pending.count?`<button data-action="filter-check" data-code="${esc(a.code)}">${a.pending.count} changes since Rev ${esc(a.pending.revision||'—')}</button>`:'None'}</td><td>${['red','amber','info'].map(level=>`<button data-action="filter-check" data-code="${esc(a.code)}" data-severity="${level}">${level}: ${a.checks[level]||0}</button>`).join(' ')}</td><td><button data-action="filter-check" data-code="${esc(a.code)}" data-check="missing_price">${a.missing_prices}</button></td><td>${a.last_issue?`Rev ${esc(a.last_issue.revision||'—')} · ${esc(a.last_issue.ts)} · ${esc(a.last_issue.recipient||'')}`:'Never issued'}</td><td>${a.resend_needed?'<span class="status-pill status-red">RESEND NEEDED</span>':'—'}</td></tr>`).join('')||'<tr><td colspan="10" class="muted">No active assemblies. Import a workbook in DATA.</td></tr>'}</tbody></table></div>`}
async function bomCheckView(){const showAccepted=!!window.showAccepted,query=showAccepted?'?show_accepted=1':'',d=await api('bom-check'+query),findings=d.findings||[],codes=[...new Set(findings.map(x=>x.code))],checks=[...new Set(findings.map(x=>x.check))],severity=window.checkSeverity||'',check=window.checkType||'',code=window.checkCode||'';const visible=findings.filter(x=>(!severity||x.severity===severity)&&(!check||x.check===check)&&(!code||x.code===code));$('#app').innerHTML=`<h2>BOM Check</h2><div class="toolbar"><label>Assembly <select class="field" onchange="window.checkCode=this.value;bomCheckView()"><option value="">All</option>${codes.map(x=>`<option value="${esc(x)}" ${x===code?'selected':''}>${esc(x)}</option>`).join('')}</select></label><label>Severity <select class="field" onchange="window.checkSeverity=this.value;bomCheckView()"><option value="">All</option>${['red','amber','info'].map(x=>`<option ${x===severity?'selected':''}>${x}</option>`).join('')}</select></label><label>Check <select class="field" onchange="window.checkType=this.value;bomCheckView()"><option value="">All</option>${checks.map(x=>`<option value="${esc(x)}" ${x===check?'selected':''}>${esc(x.replaceAll('_',' '))}</option>`).join('')}</select></label><label><input type="checkbox" ${showAccepted?'checked':''} onchange="window.showAccepted=this.checked;bomCheckView()"> Show accepted</label></div><div class="scroll"><table><thead><tr><th>Severity</th><th>Assembly / item</th><th>Check</th><th>Finding</th><th>Action</th></tr></thead><tbody>${visible.map(f=>`<tr><td><span class="status-pill status-${f.severity}">${esc(f.severity)}</span></td><td><button data-action="finding-navigation" data-code="${esc(f.code)}" data-item="${esc(f.item)}" data-line-id="${f.line_id??''}" data-part-key="${esc(f.part_key||'')}">${esc(f.code)} · ${esc(f.item||'Assembly')}</button></td><td>${esc(f.check.replaceAll('_',' '))}</td><td>${esc(f.message)}</td><td>${f.ignored?`<button data-action="unaccept-finding" data-code="${esc(f.code)}" data-item="${esc(f.item)}" data-check="${esc(f.check)}" data-message="${esc(f.message)}">Unaccept</button>`:`<button data-action="accept-finding" data-code="${esc(f.code)}" data-item="${esc(f.item)}" data-check="${esc(f.check)}" data-message="${esc(f.message)}">Accept</button>`}</td></tr>`).join('')||'<tr><td colspan="5" class="muted">No findings match these filters.</td></tr>'}</tbody></table></div>`}
async function bomCheckReviewView(){const showAccepted=!!window.showAccepted,query=showAccepted?'?show_accepted=1':'',data=await api('bom-check'+query),findings=(data.findings||[]).slice().sort((a,b)=>['red','amber','info'].indexOf(a.severity)-['red','amber','info'].indexOf(b.severity)||a.code.localeCompare(b.code)||String(a.item).localeCompare(String(b.item))),severity=window.checkSeverity||'',check=window.checkType||'',code=window.checkCode||'',codes=[...new Set(findings.map(row=>row.code))],checks=[...new Set(findings.map(row=>row.check))],visible=findings.filter(row=>(!severity||row.severity===severity)&&(!check||row.check===check)&&(!code||row.code===code));window.reviewFindings=visible;window.reviewIndex=Math.min(window.reviewIndex||0,Math.max(0,visible.length-1));const counts={red:findings.filter(row=>row.severity==='red').length,amber:findings.filter(row=>row.severity==='amber').length,info:findings.filter(row=>row.severity==='info').length};if(!visible.length){$('#app').innerHTML=`<h2>BOM Check · Review</h2><div class="toolbar"><span class="status-pill status-red">${counts.red} red</span><span class="status-pill status-amber">${counts.amber} amber</span><span class="status-pill status-info">${counts.info} info</span></div><div class="card"><h3>All clear</h3><p>No findings match the current filters.</p></div>`;return}const finding=visible[window.reviewIndex];let editor='';if(finding.line_id){const assembly=await api('assembly/'+encodeURIComponent(finding.code)),line=assembly.bom.find(row=>Number(row.id)===Number(finding.line_id));if(line)editor=`<div class="grid">${[['item','Item'],['qty','Qty'],['part_number_raw','Part number'],['description','Description'],['material','Material'],['section','Section']].map(([field,label])=>`<label>${label}<input class="field" data-review-field="${field}" data-table="bom_lines" data-rowid="${line.id}" value="${esc(line[field]??'')}"></label>`).join('')}</div>`}else if(finding.part_key){const partData=await api('part/'+encodeURIComponent(finding.part_key));editor=`<div class="grid">${[['part_number','Part number'],['g_number','G-Number'],['description','Description'],['material','Material'],['supplier','Supplier']].map(([field,label])=>`<label>${label}<input class="field" data-review-field="${field}" data-table="parts" data-rowid="${esc(finding.part_key)}" value="${esc(partData.part[field]??'')}"></label>`).join('')}</div>`}$('#app').innerHTML=`<h2>BOM Check · Review</h2><div class="toolbar"><label>Assembly <select class="field" data-action="review-filter-code"><option value="">All</option>${codes.map(value=>`<option value="${esc(value)}" ${value===code?'selected':''}>${esc(value)}</option>`).join('')}</select></label><label>Severity <select class="field" data-action="review-filter-severity"><option value="">All</option>${['red','amber','info'].map(value=>`<option value="${value}" ${value===severity?'selected':''}>${value}</option>`).join('')}</select></label><label>Check <select class="field" data-action="review-filter-check"><option value="">All</option>${checks.map(value=>`<option value="${esc(value)}" ${value===check?'selected':''}>${esc(value.replaceAll('_',' '))}</option>`).join('')}</select></label><label><input type="checkbox" data-action="review-show-accepted" ${showAccepted?'checked':''}> Show accepted</label><span class="status-pill status-red">${counts.red} red</span><span class="status-pill status-amber">${counts.amber} amber</span><span class="status-pill status-info">${counts.info} info</span></div><div class="card"><div class="toolbar"><span class="status-pill status-${finding.severity}">${esc(finding.severity)}</span><b>${esc(finding.code)} · ${esc(finding.item||'Assembly')}</b><span>${window.reviewIndex+1} of ${visible.length}</span></div><h3>${esc(finding.check.replaceAll('_',' '))}</h3><p>${esc(finding.message)}</p>${editor||'<p class="muted">This finding has no inline-editable BOM line.</p>'}<div class="toolbar"><button data-action="review-prev">Previous</button><button data-action="review-skip">Skip</button>${finding.ignored?`<button data-action="unaccept-finding" data-code="${esc(finding.code)}" data-item="${esc(finding.item)}" data-check="${esc(finding.check)}" data-message="${esc(finding.message)}">Unaccept</button>`:`<button data-action="accept-finding" data-code="${esc(finding.code)}" data-item="${esc(finding.item)}" data-check="${esc(finding.check)}" data-message="${esc(finding.message)}">Accept</button>`}<button class="primary" data-action="review-fix-next">Fix &amp; Next</button><button data-action="review-next">Next</button><button data-action="finding-navigation" data-code="${esc(finding.code)}" data-item="${esc(finding.item)}" data-line-id="${finding.line_id??''}" data-part-key="${esc(finding.part_key||'')}">Open finding</button></div></div>`}
async function reviewFixNext(){for(const field of document.querySelectorAll('[data-review-field]'))await api('field',json('POST',{table:field.dataset.table,id:field.dataset.rowid,field:field.dataset.reviewField,value:field.value}));bomCheckView()}
function reviewMove(delta){window.reviewIndex=Math.max(0,Math.min((window.reviewFindings||[]).length-1,(window.reviewIndex||0)+delta));bomCheckView()}
document.addEventListener('click',event=>{const el=event.target.closest('[data-action]');if(!el)return;const action=el.dataset.action;if(action==='review-fix-next')reviewFixNext().catch(error);else if(action==='review-next'||action==='review-skip')reviewMove(1);else if(action==='review-prev')reviewMove(-1)});
document.addEventListener('change',event=>{const el=event.target.closest('[data-action]');if(!el)return;const action=el.dataset.action;if(action==='review-filter-code'){window.checkCode=el.value;window.reviewIndex=0;bomCheckView()}else if(action==='review-filter-severity'){window.checkSeverity=el.value;window.reviewIndex=0;bomCheckView()}else if(action==='review-filter-check'){window.checkType=el.value;window.reviewIndex=0;bomCheckView()}else if(action==='review-show-accepted'){window.showAccepted=el.checked;window.reviewIndex=0;bomCheckView()}});
bomCheckView=bomCheckReviewView;
function openBomCheck(filters={}){window.checkCode=filters.code||'';window.checkSeverity=filters.severity||'';window.checkType=filters.check||'';tab='BOM-CHECK';nav();bomCheckView()}
async function navigateFinding(el){const code=el.dataset.code,lineId=el.dataset.lineId,partKey=el.dataset.partKey;if(!lineId&&partKey){tab='PARTS';nav();await partDetail(partKey);return}tab='ASSEMBLIES';currentAssembly=code;window.highlightLineId=Number(lineId)||0;nav();await assemblyDetail(code);if(lineId)document.getElementById('bom-line-'+lineId)?.scrollIntoView({behavior:'smooth',block:'center'})}
async function acceptFinding(el,accepted){const note=accepted?(prompt('Acceptance note (optional)')||''):'';await api('bom-check/'+(accepted?'ignore':'unignore'),json('POST',{code:el.dataset.code,item:el.dataset.item,check:el.dataset.check,message:el.dataset.message,note}));bomCheckView()}
document.addEventListener('click',event=>{const el=event.target.closest('[data-action]');if(!el)return;switch(el.dataset.action){case'go':go(el.dataset.tab);break;case'open-bom-check':openBomCheck();break;case'filter-check':openBomCheck({code:el.dataset.code,severity:el.dataset.severity,check:el.dataset.check});break;case'open-assembly':showAssembly(el.dataset.code);break;case'finding-navigation':navigateFinding(el);break;case'accept-finding':acceptFinding(el,true);break;case'unaccept-finding':acceptFinding(el,false);break;case'adjust-qty':setQty(el.dataset.code,Number(el.dataset.delta));break;case'assembly-details':showAssembly(el.dataset.code);break;case'back-assemblies':currentAssembly='';window.highlightLineId=0;assemblyView();break;case'duplicate-assembly':duplicateAssembly(el.dataset.code);break;case'bump-revision':bumpRevision(el.dataset.code);break;case'add-bom-line':addBomLine(el.dataset.code);break;case'delete-other-cost':deleteOtherCost(el.dataset.id);break;case'add-other-cost':addOtherCost(el.dataset.code);break;case'upload-file':uploadFile(el.dataset.code);break;case'delete-file':deleteFile(el.dataset.id);break;case'move-line':moveLine(el.dataset.id,Number(el.dataset.delta));break;case'delete-line':deleteLine(el.dataset.id);break;case'view-revision':viewRevision(el.dataset.id);break;case'resolve-flag':resolveFlag(el.dataset.id);break;case'update-dwg':startDrawingUpdate(el.dataset.code).catch(error);break;case'confirm-dwg':confirmDrawingUpdate(el.dataset.token).catch(error);break;case'part-detail':tab='PARTS';nav();partDetail(el.dataset.key);break;case'add-part-cost':addPartCost(el.dataset.key);break;case'delete-part-cost':deletePartCost(el.dataset.id,el.dataset.key);break;case'calculate-landed':showLanded(el.dataset.code);break;case'cost-order':showOrderCost();break;case'save-assembly-dest':saveAssemblyDest(el.dataset.code);break;case'undo-edit':undo(el.dataset.id);break;}});
document.addEventListener('change',event=>{const el=event.target.closest('[data-action]');if(!el)return;switch(el.dataset.action){case'set-qty':setQty(el.dataset.code,0,el.value);break;case'save-field':saveField(el.dataset.table,el.dataset.rowid,el.dataset.field,el.value);break;case'save-fx':saveFx(el.dataset.currency,el.value);break;case'save-dest':saveDest(el.dataset.id,el.dataset.field,el.value);break;case'cost-assembly':window.costAssembly=el.value;costingView();break;case'cost-destination':window.costDestination=el.value;costingView();break;}});
function persistOrder(){localStorage.setItem('ab-order',JSON.stringify(order))}
async function orderView(){const d=await api('assemblies'),assemblies=d.assemblies,filter=window.asmFilter||'';
let grouped=['ASSEMBLY','KIT'].map(type=>assemblies.filter(a=>a.type===type&&a.active&&(`${a.code} ${a.name}`).toLowerCase().includes(filter.toLowerCase())));
$('#app').innerHTML=`<h2>ORDER</h2><div class="toolbar"><input class="field" placeholder="Search assemblies…" value="${esc(filter)}" oninput="window.asmFilter=this.value;orderView()"><label>Hardware overage % <input id="overage" class="field sm" type="number" min="0" value="${window.overage||0}" onchange="window.overage=this.value;orderView()"></label><label>Reference <input id="order-ref" class="field" value="${esc(window.orderRef||'Order')}" onchange="window.orderRef=this.value"></label><label>Recipient <input id="order-recipient" class="field" value="${esc(window.recipient||'China')}" onchange="window.recipient=this.value"></label><button onclick="saveOrder()">Save order</button><button onclick="loadOrder()">Load order</button><button onclick="downloadOrderExcel()">Export Excel</button><button onclick="window.print()">Print</button><button class="primary" onclick="downloadPack()">Download Order Pack (.zip)</button></div>
${grouped.map((rows,i)=>`<h3>${i?'Kits':'Assemblies'}</h3><div class="grid">${rows.map(a=>`<article class="tile"><h3>${esc(a.code)}</h3><div>${esc(a.name||'')}</div><div class="muted">${esc(a.revision||'No revision')} · ${esc(a.drawing_ref||'')}</div><div class="qty"><button data-action="adjust-qty" data-code="${esc(a.code)}" data-delta="-1">−</button><input class="field" data-action="set-qty" data-code="${esc(a.code)}" type="number" min="0" value="${order[a.code]||0}"><button data-action="adjust-qty" data-code="${esc(a.code)}" data-delta="1">+</button><button data-action="assembly-details" data-code="${esc(a.code)}">Details</button></div></article>`).join('')||'<p class="muted">No assemblies yet. Import a workbook in DATA.</p>'}</div>`).join('')}
<div id="combined" class="card"><div class="print-header"></div><h3>Combined BOM</h3><p class="muted">Loading…</p></div>`;combinedView()}
function setQty(code,delta,val){let n=val===undefined?(Number(order[code]||0)+delta):Number(val);if(n>0)order[code]=n;else delete order[code];persistOrder();orderView()}
async function combinedView(){const codes=Object.keys(order);if(!codes.length){$('#combined').innerHTML='<h3>Combined BOM</h3><p class="muted">Set quantities above to build an order.</p>';return}
const d=await api('order/combined',json('POST',{order,overage:Number(window.overage||0)}));const table=rows=>`<div class="scroll"><table><thead><tr><th>Section</th><th>Part Number</th><th>G-Number</th><th>Description</th><th>Material</th><th>Supplier</th><th>Total Qty</th><th>Used in</th><th>Unit cost AUD</th><th>Ext cost AUD</th></tr></thead><tbody>${rows.map(x=>`<tr><td>${esc(x.section)}</td><td>${esc(x.part_number||x.part_number_raw||'')}</td><td>${esc(x.g_number||'')}</td><td>${esc(x.description||'')}</td><td>${esc(x.material||'')}</td><td>${esc(x.supplier||'')}</td><td>${x.qty}</td><td>${esc(x.used||'')}</td><td>${fmt(x.unit_cost_aud??x.unit_cost)}</td><td>${fmt(x.ext_cost)}</td></tr>`).join('')}</tbody></table></div>`;
$('#combined').innerHTML=`<h3>Combined BOM</h3><div class="toolbar"><button onclick="window.perAssembly=!window.perAssembly;combinedView()">${window.perAssembly?'Show combined BOM':'Per-assembly view'}</button></div>${d.missing?`<div class="alert">${(d.missing_detail||[]).map(x=>`${esc(x.part_key)}: ${esc(x.reason)}`).join('<br>')}</div>`:''}<p>Order material total: <b>AUD ${fmt(d.total)}</b>${Object.entries(d.assembly_totals||{}).map(([code,total])=>` · ${esc(code)}: AUD ${fmt(total)}`).join('')}</p>${window.perAssembly?Object.entries(d.per_assembly).map(([code,rows])=>{const meta=d.assembly_meta[code]||{};return `<div class="print-header">${esc(code)} · Rev ${esc(meta.revision||'—')} · BOM hash ${esc((meta.bom_hash||'').slice(0,8))} · exported ${new Date().toISOString().slice(0,10)}</div><h4>${esc(code)}</h4>${table(rows)}`}).join(''):table(d.lines)}`}
async function renderOrderLandedEstimate(){const host=$('#combined');if(!host)return;const old=$('#order-landed-estimate');old?.remove();if(!Object.keys(order).length)return;try{const query=new URLSearchParams({order:JSON.stringify(order),destination:'AU'}),data=await api('costing/order?'+query),card=document.createElement('div');card.id='order-landed-estimate';card.className='card';card.innerHTML=`<h3>Estimated landed cost</h3><p>${data.units} ordered units · USD ${fmt(data.total_landed_usd)} · AUD ${fmt(data.total_landed_aud)}</p>${data.missing?.length?`<div class="alert">${data.missing.map(esc).join('<br>')}</div>`:''}`;host.prepend(card)}catch(error){const card=document.createElement('div');card.id='order-landed-estimate';card.className='alert';card.textContent=error.message;host.prepend(card)}}
const originalCombinedViewV3=combinedView,originalOrderViewV3=orderView;combinedView=async function(){await originalCombinedViewV3();await renderOrderLandedEstimate()};orderView=async function(){await originalOrderViewV3();document.querySelectorAll('.tile').forEach(tile=>{if(tile.querySelector('.cost-thumb'))return;const code=tile.querySelector('h3')?.textContent;if(!code)return;const image=document.createElement('img');image.className='cost-thumb';image.alt='';image.src='/api/image/'+encodeURIComponent(code);tile.prepend(image)})}
async function saveOrder(){const ref=$('#order-ref').value||'Order';await api('orders',json('POST',{ref,order,notes:''}));alert('Order saved')}
async function loadOrder(){const d=await api('orders');const found=prompt('Saved order ref:\\n'+d.orders.map(x=>x.ref).join('\\n'));const o=d.orders.find(x=>x.ref===found);if(o){order=JSON.parse(o.lines_json);persistOrder();orderView()}}
async function download(name,path,obj){const r=await fetch('/api/'+path,{method:'POST',headers:{'Content-Type':'application/json','X-PB-App':'1'},body:JSON.stringify(obj||{})});if(!r.ok)return error(await r.json());const blob=await r.blob(),a=document.createElement('a');a.href=URL.createObjectURL(blob);a.download=name;a.click();URL.revokeObjectURL(a.href)}
function exportMeta(){return {ref:$('#order-ref')?.value||window.orderRef||'Order',recipient:$('#order-recipient')?.value||window.recipient||'China',overage:Number($('#overage')?.value||window.overage||0)}}
function exportName(ext){const m=exportMeta(),ref=m.ref.replace(/[^A-Za-z0-9_-]+/g,'_'),date=new Date().toISOString().slice(0,10);return `PB-Order_${ref}_${date}.${ext}`}
function downloadOrderExcel(){const m=exportMeta();download(exportName('xlsx'),'order/export',{order,...m})}
function downloadPack(){const m=exportMeta();download(exportName('zip'),'order/pack',{order,...m})}
async function assemblyView(){const d=await api('assemblies');let selected=window.assemblySearch||'';if(currentAssembly){return assemblyDetail(currentAssembly)}$('#app').innerHTML=`<h2>ASSEMBLIES</h2><div class="toolbar"><input class="field" placeholder="Search…" value="${esc(selected)}" oninput="window.assemblySearch=this.value;assemblyView()"><button class="primary" onclick="newAssembly()">New assembly</button></div><div class="scroll"><table><tr><th>Code</th><th>Name</th><th>Type</th><th>Revision</th><th>Lines</th></tr>${d.assemblies.filter(x=>(`${x.code} ${x.name}`).toLowerCase().includes(selected.toLowerCase())).map(x=>`<tr data-action="open-assembly" data-code="${esc(x.code)}"><td><a>${esc(x.code)}</a></td><td>${esc(x.name||'')}</td><td>${esc(x.type)}</td><td>${esc(x.revision||'')}</td><td>${x.line_count}</td></tr>`).join('')}</table></div>`}
function showAssembly(code){currentAssembly=code;tab='ASSEMBLIES';nav();assemblyView()}
async function assemblyDetail(code){const d=await api('assembly/'+encodeURIComponent(code)),a=d.assembly,checkData=await api('bom-check?code='+encodeURIComponent(code)),checks=checkData.findings||[],pending=d.pending_changes||{count:0};const alertLines=checks.slice(0,12).map(f=>`<div class="alert"><button data-action="finding-navigation" data-code="${esc(f.code)}" data-item="${esc(f.item)}" data-line-id="${f.line_id??''}" data-part-key="${esc(f.part_key||'')}">${esc(f.severity)} · ${esc(f.item||'Assembly')}</button> ${esc(f.message)} ${f.ignored?'':`<button data-action="accept-finding" data-code="${esc(f.code)}" data-item="${esc(f.item)}" data-check="${esc(f.check)}" data-message="${esc(f.message)}">Accept</button>`}</div>`).join('');$('#app').innerHTML=`<div class="toolbar"><button data-action="back-assemblies">← Assemblies</button><button data-action="duplicate-assembly" data-code="${esc(code)}">Duplicate</button><button data-action="bump-revision" data-code="${esc(code)}">Bump revision</button><button data-action="add-bom-line" data-code="${esc(code)}">Add BOM line</button><a class="button" href="/api/assembly/${encodeURIComponent(code)}/drawing-table?format=xlsx">Export drawing table XLSX</a><a class="button" href="/api/assembly/${encodeURIComponent(code)}/drawing-table?format=csv">Export drawing table CSV</a><button data-action="update-dwg" data-code="${esc(code)}">Update DWG table</button></div><h2>${esc(code)} — ${esc(a.name||'')}</h2>${pending.count?`<div class="alert">${pending.count} changes since Rev ${esc(pending.revision||'—')}: ${esc(pending.summary||'')} <button data-action="bump-revision" data-code="${esc(code)}">Bump revision</button></div>`:''}${d.cycle_error?`<div class="alert" style="border-left-color:#b42318;color:#9b2020">Cannot explode BOM: ${esc(d.cycle_error)}. Remove or correct the offending sub-assembly line below.</div>`:''}<section class="card"><h3>BOM Check · ${checks.length} findings</h3><button data-action="filter-check" data-code="${esc(code)}">View all findings</button>${alertLines||'<p class="muted">No findings for this assembly.</p>'}</section><div class="split"><div class="card"><h3>Assembly details</h3>${[['name','Name'],['type','Type'],['revision','Revision'],['drawing_ref','Drawing ref'],['notes','Notes'],['labour_hours','Labour hours'],['labour_rate','Labour rate'],['labour_currency','Labour currency']].map(([k,label])=>`<label>${label}<input class="field" data-action="save-field" data-table="assemblies" data-rowid="${esc(code)}" data-field="${k}" value="${esc(a[k]||'')}"></label><br>`).join('')}</div><div class="card"><h3>Cost roll-up</h3><p>Material: AUD ${fmt(d.cost.material)} · Labour: AUD ${fmt(d.cost.labour)} · Other: AUD ${fmt(d.cost.other)}</p><p>Open flags: ${d.flags.length}</p><h4>Other costs</h4>${d.other_costs.map(c=>`<p>${esc(c.name)} · ${fmt(c.amount)} ${esc(c.currency)} <button data-action="delete-other-cost" data-id="${c.id}">Delete</button></p>`).join('')}<button data-action="add-other-cost" data-code="${esc(code)}">Add consumable / other cost</button><h4>Files</h4><input type="file" id="file-upload"><select id="file-kind" class="field"><option>Drawing</option><option>Production pack</option><option>Test sheet</option><option>Flow chart</option><option>Other</option></select><button data-action="upload-file" data-code="${esc(code)}">Attach file</button>${d.files.map(f=>`<p><a href="/api/files/${f.id}">${esc(f.filename)}</a> · ${esc(f.kind)} <button data-action="delete-file" data-id="${f.id}">Delete</button></p>`).join('')}</div></div>
<h3>BOM</h3><div class="scroll"><table><tr><th>Item</th><th>Qty</th><th>Part Number</th><th>Description</th><th>Material</th><th>Section</th><th>Notes</th><th>Order</th><th></th></tr>${d.bom.map(x=>`<tr id="bom-line-${x.id}" class="${Number(x.id)===window.highlightLineId?'finding-line':''}">${['item','qty','part_number_raw','description','material','section','notes'].map(k=>`<td><input class="field" data-action="save-field" data-table="bom_lines" data-rowid="${x.id}" data-field="${k}" value="${esc(x[k]??'')}"></td>`).join('')}<td><button data-action="move-line" data-id="${x.id}" data-delta="-1">↑</button><button data-action="move-line" data-id="${x.id}" data-delta="1">↓</button></td><td><button data-action="delete-line" data-id="${x.id}">×</button></td></tr>`).join('')}</table></div>
<h3>Revision history</h3><div class="toolbar"><select id="revA" class="field">${d.revisions.map(r=>`<option value="${r.id}">${esc(r.revision||'—')} · ${esc(r.ts)}</option>`).join('')}</select><select id="revB" class="field">${d.revisions.map(r=>`<option value="${r.id}">${esc(r.revision||'—')} · ${esc(r.ts)}</option>`).join('')}</select><button onclick="compareRevisions()">Compare snapshots</button></div>${d.revisions.map(r=>`<p>Rev ${esc(r.revision||'—')} · ${esc(r.ts)} · ${esc(r.summary)} <button data-action="view-revision" data-id="${r.id}">View snapshot</button></p>`).join('')||'<p class="muted">No snapshots yet.</p>'}<div id="revision-view"></div><h3>Where used</h3><p>${d.parents.map(x=>esc(x.code)).join(', ')||'Not used as a sub-assembly'}</p>${d.flags.map(f=>`<div class="alert">${esc(f.item)}: ${esc(f.issue)} <button data-action="resolve-flag" data-id="${f.id}">Resolve</button></div>`).join('')}`}
const fileDropObserver=new MutationObserver(()=>{const uploadInput=$('#file-upload');if(!uploadInput)return;const target=uploadInput.parentElement;target.ondragover=e=>{e.preventDefault();target.style.outline='2px dashed var(--blue)'};target.ondragleave=()=>target.style.outline='';target.ondrop=e=>{e.preventDefault();target.style.outline='';if(e.dataTransfer.files[0])uploadFile(currentAssembly,e.dataTransfer.files[0])}});fileDropObserver.observe($('#app'),{childList:true,subtree:true})
async function saveField(table,id,field,value){const d=await api('field',json('POST',{table,id,field,value}));if(table==='assemblies')assemblyDetail(currentAssembly);else if(table==='parts'&&d.key_changed)partDetail(d.key)}
async function addBomLine(code){await api('bom/line',json('POST',{assembly_code:code,qty:1}));assemblyDetail(code)}
async function deleteLine(id){await api('bom/'+id+'/delete',json('POST',{}));assemblyDetail(currentAssembly)}
async function moveLine(id,delta){await api('bom/'+id+'/move',json('POST',{delta}));assemblyDetail(currentAssembly)}
async function addOtherCost(code){const name=prompt('Cost name');if(!name)return;const amount=Number(prompt('Amount')||0),currency=prompt('Currency','AUD')||'AUD';await api('other-cost',json('POST',{assembly_code:code,name,amount,currency}));assemblyDetail(code)}
async function deleteOtherCost(id){await api('other-cost/'+id+'/delete',json('POST',{}));assemblyDetail(currentAssembly)}
async function viewRevision(id){const d=await api('revision/'+id);$('#revision-view').innerHTML=`<pre>${esc(JSON.stringify(d.snapshot,null,2))}</pre>`}
function snapshotDiff(before,after,path=''){if(JSON.stringify(before)===JSON.stringify(after))return[];if(before&&after&&typeof before==='object'&&typeof after==='object'&&!Array.isArray(before)&&!Array.isArray(after))return[...new Set([...Object.keys(before),...Object.keys(after)])].flatMap(key=>snapshotDiff(before[key],after[key],path?`${path}.${key}`:key));return[{path,before:before??null,after:after??null}]}
async function compareRevisions(){if(!$('#revA').value||!$('#revB').value)return;const a=await api('revision/'+$('#revA').value),b=await api('revision/'+$('#revB').value);$('#revision-view').innerHTML=`<h4>Snapshot changes</h4><pre>${esc(JSON.stringify(snapshotDiff(a.snapshot,b.snapshot),null,2))}</pre>`}
async function bumpRevision(code){const d=await api('assembly/'+encodeURIComponent(code)),suggested=revisionAfter(d.assembly.revision),summary=prompt(`Revision change summary (next revision: ${suggested})`);if(summary===null)return;await api('assembly/'+encodeURIComponent(code)+'/bump',json('POST',{summary}));assemblyDetail(code)}
async function newAssembly(){const code=prompt('Assembly code');if(!code)return;await api('assembly',json('POST',{code,name:code,type:'ASSEMBLY'}));currentAssembly=code;assemblyDetail(code)}
async function duplicateAssembly(code){const next=prompt('New assembly code');if(next){await api('assembly/'+encodeURIComponent(code)+'/duplicate',json('POST',{code:next}));currentAssembly=next;assemblyDetail(next)}}
async function resolveFlag(id){const note=prompt('Resolution note')||'';await api('flag/'+id+'/resolve',json('POST',{note}));assemblyDetail(currentAssembly)}
async function uploadFile(code,droppedFile){const file=droppedFile||$('#file-upload').files[0];if(!file)return;const fd=new FormData();fd.append('file',file);fd.append('assembly_code',code);fd.append('kind',$('#file-kind').value);await fetch('/api/files',{method:'POST',headers:{'X-PB-App':'1'},body:fd});assemblyDetail(code)}
function revisionAfter(value){value=String(value||'').toUpperCase();if(/^\d+$/.test(value))return String(Number(value)+1);if(!/^[A-Z]+$/.test(value))return'A';let n=0;for(const c of value)n=n*26+c.charCodeAt(0)-64;n++;let result='';while(n){n--;result=String.fromCharCode(65+n%26)+result;n=Math.floor(n/26)}return result}
async function startDrawingUpdate(code){const d=await api('assembly/'+encodeURIComponent(code)),drawings=d.files.filter(f=>f.kind.toUpperCase()==='DRAWING');if(!drawings.length)throw Error('Attach a DRAWING PDF first.');const fileId=drawings.length===1?drawings[0].id:Number(prompt('Drawing file ID:\\n'+drawings.map(f=>`${f.id}: ${f.filename}`).join('\\n'),drawings[0].id));if(!fileId)return;const revision=prompt('New drawing / BOM revision',revisionAfter(d.assembly.revision));if(revision===null)return;const summary=prompt('Revision History description',d.pending_changes?.summary||'Drawing update');if(summary===null)return;const approved=prompt('Approver initials',localStorage.getItem('ab-approved-by')||'TG')||'',highlight=prompt('Highlight changed lines in red? (Y/N)','N')||'N';const args={code,file_id:fileId,revision,history_description:summary,approved_by:approved,highlight_changed:highlight.toUpperCase()==='Y'};try{await previewDrawingUpdate(args)}catch(e){if(e.message.includes('No lined Item/Qty table')||e.message.includes('manual table mapping')){await manualDrawingSetup(args)}else throw e}}
async function previewDrawingUpdate(args){const d=await api('drawings/preview',json('POST',args));window.dwgPreviewToken=d.token;$('#app').innerHTML=`<h2>Drawing update preview · Rev ${esc(d.revision)}</h2>${d.warnings.map(w=>`<div class="alert">${esc(w)}</div>`).join('')}<div class="split"><div><h3>Before</h3><img style="max-width:100%;border:1px solid var(--edge)" src="data:image/png;base64,${d.before_png}"></div><div><h3>After</h3><img style="max-width:100%;border:1px solid var(--edge)" src="data:image/png;base64,${d.after_png}"></div></div><div class="toolbar"><button data-action="confirm-dwg" data-token="${esc(d.token)}">Confirm and save new DRAWING revision</button><button onclick="assemblyDetail(currentAssembly)">Cancel</button></div>`}
async function manualDrawingSetup(args){window.manualDwgArgs=args;$('#app').innerHTML=`<h2>Manual drawing table mapping</h2><p>Drag a rectangle around the parts table. Detected vertical and horizontal vector lines are used for the column and row boundaries.</p><label>Page (zero-based) <input id="manual-page" class="field sm" type="number" min="0" value="0" onchange="loadManualDrawingPage()"></label><div class="card"><canvas id="manual-dwg-canvas" style="max-width:100%;height:auto;border:1px solid var(--edge);touch-action:none"></canvas></div><div id="manual-column-mapping" class="grid"></div><div class="toolbar"><button onclick="previewManualDrawing()">Preview table update</button><button onclick="assemblyDetail(currentAssembly)">Cancel</button></div>`;await loadManualDrawingPage()}
async function loadManualDrawingPage(){const pageIndex=Number($('#manual-page').value||0),d=await api('drawing/'+window.manualDwgArgs.file_id+'/page?page='+pageIndex);window.manualDwgPageData=d;window.manualDwgPage=d.page;window.manualDwgRect=null;window.manualDwgBounds=[];$('#manual-page').max=d.page_count-1;const target=$('#manual-dwg-canvas');target.width=Math.round(d.width);target.height=Math.round(d.height);const ctx=target.getContext('2d'),image=new Image();image.src='data:image/png;base64,'+d.image;await new Promise(resolve=>image.onload=resolve);ctx.drawImage(image,0,0,target.width,target.height);let start=null;target.onpointerdown=event=>{const rect=target.getBoundingClientRect();start={x:(event.clientX-rect.left)*target.width/rect.width,y:(event.clientY-rect.top)*target.height/rect.height};target.setPointerCapture(event.pointerId)};target.onpointerup=event=>{if(!start)return;const rect=target.getBoundingClientRect(),end={x:(event.clientX-rect.left)*target.width/rect.width,y:(event.clientY-rect.top)*target.height/rect.height},selection=[Math.min(start.x,end.x),Math.min(start.y,end.y),Math.max(start.x,end.x),Math.max(start.y,end.y)];ctx.drawImage(image,0,0,target.width,target.height);ctx.strokeStyle='red';ctx.lineWidth=3;ctx.strokeRect(selection[0],selection[1],selection[2]-selection[0],selection[3]-selection[1]);start=null;window.manualDwgRect=selection;setupManualColumns()}}
function setupManualColumns(){const rect=window.manualDwgRect,d=window.manualDwgPageData;if(!rect)return;const vertical=d.vertical_lines.filter(line=>line[0]>rect[0]+1&&line[0]<rect[2]-1&&line[1]<=rect[1]+4&&line[2]>=rect[3]-4).map(line=>line[0]),bounds=[rect[0],...new Set(vertical.sort((a,b)=>a-b)),rect[2]];window.manualDwgBounds=bounds;const names=['item','qty','part_number','part_name','description','material'];$('#manual-column-mapping').innerHTML=bounds.length>2?bounds.slice(0,-1).map((_,i)=>`<label>Column ${i+1}<select class="field manual-column"><option value="ignore">Ignore</option>${names.map((name,index)=>`<option value="${name}" ${name===names[i]?'selected':''}>${name.replaceAll('_',' ')}</option>`).join('')}</select></label>`).join(''):`<label>Column fields (comma-separated, left-to-right)<input id="manual-columns" class="field" value="item,qty,part_number,description,material"></label>`}
async function previewManualDrawing(){const rect=window.manualDwgRect;if(!rect)throw Error('Drag a rectangle around the drawing table first.');let fields=[...document.querySelectorAll('.manual-column')].map(el=>el.value);if(!fields.length)fields=$('#manual-columns').value.split(',').map(x=>x.trim()).filter(Boolean);if(fields.some(x=>!x&&x!=='ignore'))throw Error('Choose a field or Ignore for each detected column.');const x0=rect[0],x1=rect[2],x_bounds=window.manualDwgBounds.length===fields.length+1?window.manualDwgBounds:fields.map((_,i)=>x0+(x1-x0)*i/fields.length).concat(x1),horizontal=window.manualDwgPageData.horizontal_lines.filter(line=>line[0]>=rect[1]&&line[0]<=rect[3]&&line[1]<=x0+4&&line[2]>=x1-4),row_count=new Set(horizontal.map(line=>line[0])).size-1;await previewDrawingUpdate({...window.manualDwgArgs,manual_table:{page:window.manualDwgPage,rect,fields,x_bounds,row_count:row_count>0?row_count:8}})}
async function confirmDrawingUpdate(token){const result=await api('drawings/confirm',json('POST',{token}));window.dwgPreviewToken='';window.highlightLineId=0;await assemblyDetail(currentAssembly);if(result.warnings?.length)alert(result.warnings.join('\\n'))}
async function deleteFile(id){await api('files/'+id+'/delete',json('POST',{}));assemblyDetail(currentAssembly)}
async function partsView(){const d=await api('parts?q='+encodeURIComponent(window.partSearch||''));$('#app').innerHTML=`<h2>PARTS</h2><div class="toolbar"><input class="field" placeholder="Search parts…" value="${esc(window.partSearch||'')}" oninput="window.partSearch=this.value;partsView()"></div><div class="scroll"><table><tr><th>Part Number / Key</th><th>G-Number</th><th>Description</th><th>Material</th><th>Supplier</th><th>Current cost</th><th>Currency</th></tr>${d.parts.map(p=>`<tr data-action="part-detail" data-key="${esc(p.key)}"><td><a>${esc(p.part_number||p.key)}</a></td><td>${esc(p.g_number||'')}</td><td>${esc(p.description||'')}</td><td>${esc(p.material||'')}</td><td>${esc(p.supplier||'')}</td><td>${fmt(p.unit_cost)}</td><td>${esc(p.currency||'')}</td></tr>`).join('')}</table></div>`}
async function partDetail(key){const d=await api('part/'+encodeURIComponent(key)),p=d.part;$('#app').innerHTML=`<div class="toolbar"><button onclick="partsView()">← Parts</button></div><h2>${esc(p.part_number||p.key)} — ${esc(p.description||'')}</h2><div class="grid">${[['part_number','Part number'],['g_number','G-Number'],['description','Description'],['material','Material'],['classification','Classification'],['supplier_type','Supplier type'],['supplier','Supplier'],['suggested_code','Suggested code'],['hs_code','HS code'],['weight_kg','Weight kg'],['notes','Notes']].map(([k,l])=>`<label>${l}<input class="field" data-action="save-field" data-table="parts" data-rowid="${esc(key)}" data-field="${k}" value="${esc(p[k]||'')}"></label>`).join('')}</div><h3>Price history</h3><div class="toolbar"><input id="pcost" class="field" type="number" placeholder="Unit cost"><input id="pcur" class="field" value="AUD" placeholder="Currency"><input id="psupplier" class="field" placeholder="Supplier"><input id="pdate" class="field" placeholder="Date"><input id="pmoq" class="field" placeholder="MOQ"><button data-action="add-part-cost" data-key="${esc(key)}">Add price</button></div>${d.costs.map(c=>`<p>${fmt(c.unit_cost)} ${esc(c.currency)} · ${esc(c.date)} · ${esc(c.supplier)} · ${esc(c.source)} <button data-action="delete-part-cost" data-id="${c.id}" data-key="${esc(key)}">Delete</button></p>`).join('')||'<p class="muted">No price history.</p>'}<h3>Where used</h3><p>${d.where_used.map(x=>esc(x.code)).join(', ')||'Not used'}</p>`}
async function addPartCost(key){await api('part-cost',json('POST',{part_key:key,unit_cost:Number($('#pcost').value),currency:$('#pcur').value,supplier:$('#psupplier').value,date:$('#pdate').value,moq:$('#pmoq').value}));partDetail(key)}
async function deletePartCost(id,key){await api('part-cost/'+id+'/delete',json('POST',{}));partDetail(key)}
async function costingView(){const d=await api('costing'),code=window.costAssembly||d.assemblies[0]?.code||'',destId=Number(window.costDestination||d.destinations[0]?.id),assignment=d.assembly_dest.find(x=>x.assembly_code===code&&x.dest_id===destId)||{};$('#app').innerHTML=`<h2>COSTING</h2><div class="toolbar"><label>Assembly <select class="field" data-action="cost-assembly">${d.assemblies.map(a=>`<option value="${esc(a.code)}" ${a.code===code?'selected':''}>${esc(a.code)}</option>`).join('')}</select></label><label>Destination <select id="cost-destination" class="field" data-action="cost-destination">${d.destinations.map(x=>`<option value="${x.id}" ${x.id===destId?'selected':''}>${esc(x.name)}</option>`).join('')}</select></label><label>Units per shipment <input id="units" class="field sm" type="number" value="1"></label><label><input id="order-units" type="checkbox"> Use current order quantity</label><button data-action="calculate-landed" data-code="${esc(code)}">Calculate assembly</button><button data-action="cost-order">Cost current order</button></div><div class="toolbar"><label>Duty override % <input id="duty-override" class="field sm" value="${esc(assignment.duty_pct_override??'')}"></label><label>HS code <input id="hs-code" class="field sm" value="${esc(assignment.hs_code||'')}"></label><label>Current sell price AUD <input id="sell-price" class="field sm" value="${esc(assignment.current_sell_price??'')}"></label><button data-action="save-assembly-dest" data-code="${esc(code)}">Save assembly destination</button></div><div id="costresult"></div><div class="split"><div class="card"><h3>FX rates to AUD</h3><button onclick="addFx()">Add currency</button>${d.fx.map(f=>`<p>${esc(f.currency)} <input class="field sm" type="number" step="0.0001" value="${f.rate_to_aud}" ${f.currency==='AUD'?'disabled':''} data-action="save-fx" data-currency="${esc(f.currency)}"></p>`).join('')}</div><div class="card"><h3>Destinations</h3>${d.destinations.map(x=>`<details><summary>${esc(x.name)} — ${esc(x.currency)}</summary>${Object.keys(x).filter(k=>k!=='id').map(k=>`<label>${esc(k)} <input class="field sm" value="${esc(x[k]??'')}" data-action="save-dest" data-id="${x.id}" data-field="${esc(k)}"></label><br>`).join('')}</details>`).join('')}<button onclick="addDestination()">Add destination</button></div></div>`}
async function settingsView(){const d=await api('costing'),keys=['duty_pct','internal_markup_pct','fx_buffer_pct','hedge_pct'],destinations=['AU','US','EU'],euSet=d.destination_overrides.some(row=>row.destination==='EU');$('#app').innerHTML=`<h2>SETTINGS</h2><div class="card"><h3>Purchasing FX (per AUD)</h3><p class="muted">Rates used to convert supplier costs into AUD for purchasing estimates.</p>${d.fx.map(f=>`<label class="toolbar"><b>${esc(f.currency)}</b><input class="field sm" type="number" step="0.0001" value="${esc(f.rate_to_aud)}" ${f.currency==='AUD'?'disabled':''} data-action="save-fx" data-currency="${esc(f.currency)}"></label>`).join('')}<button onclick="addFx()">Add currency</button></div><div class="card"><h3>Destination and route overrides</h3><p class="muted">Enter a destination (US) or origin route (ZA&gt;US). ${euSet?'':'Europe rates not set.'}</p>${d.destination_overrides.map(row=>`<label class="toolbar"><b>${esc(row.destination)}</b><span>${esc(row.key)}</span><input class="field sm" type="number" step="0.01" data-action="destination-override" data-destination="${esc(row.destination)}" data-key="${esc(row.key)}" value="${esc(row.value)}"></label>`).join('')}<div class="toolbar"><input class="field" id="override-destination" placeholder="US or ZA&gt;US"><select class="field" id="override-key">${keys.map(key=>`<option value="${key}">${key}</option>`).join('')}</select><input class="field sm" id="override-value" type="number" step="0.01" placeholder="Value"><button onclick="addDestinationOverride()">Add override</button></div></div><div class="card"><h3>Duty by HS code</h3><p class="muted">HS-code duty overrides apply after per-product duty and before route/destination rates.</p>${d.hs_duty.map(row=>`<label class="toolbar"><b>${esc(row.destination)}</b><span>${esc(row.hs_code)}</span><input class="field sm" type="number" step="0.01" min="0" data-action="hs-duty" data-destination="${esc(row.destination)}" data-hs-code="${esc(row.hs_code)}" value="${esc(row.duty_pct)}"></label>`).join('')}<div class="toolbar"><select class="field" id="hs-duty-destination">${destinations.map(value=>`<option>${value}</option>`).join('')}</select><input class="field" id="hs-duty-code" placeholder="HS code"><input class="field sm" id="hs-duty-rate" type="number" step="0.01" min="0" placeholder="Duty %"><button onclick="addHsDuty()">Add HS duty</button></div></div>`}
async function addDestinationOverride(){const destination=$('#override-destination').value.trim(),key=$('#override-key').value,value=$('#override-value').value;if(!destination||value==='')return;await api('cost-setting',json('POST',{destination,key,value}));settingsView()}
async function addHsDuty(){const destination=$('#hs-duty-destination').value,hs_code=$('#hs-duty-code').value.trim(),duty_pct=$('#hs-duty-rate').value;if(!hs_code||duty_pct==='')return;await api('hs-duty',json('POST',{destination,hs_code,duty_pct}));settingsView()}
document.addEventListener('change',event=>{const el=event.target;if(el.dataset.action==='destination-override'){event.stopImmediatePropagation();api('cost-setting',json('POST',{destination:el.dataset.destination,key:el.dataset.key,value:el.value})).then(settingsView).catch(error)}else if(el.dataset.action==='hs-duty'){event.stopImmediatePropagation();api('hs-duty',json('POST',{destination:el.dataset.destination,hs_code:el.dataset.hsCode,duty_pct:el.value})).then(settingsView).catch(error)}},true);
async function showLanded(code){const d=await api('costing/'+encodeURIComponent(code)+'?units='+($('#units')?.value||1)+'&destination='+$('#cost-destination').value);showCostResult(`Landed cost · ${code}`,d)}
async function showOrderCost(){const units=$('#order-units').checked?Object.values(order).reduce((a,b)=>a+Number(b),0):Number($('#units').value);const query=new URLSearchParams({order:JSON.stringify(order),units,destination:$('#cost-destination').value});const d=await api('costing/order?'+query.toString());showCostResult('Current order landed cost',d)}
async function saveAssemblyDest(code){await api('assembly-dest',json('POST',{assembly_code:code,dest_id:Number($('#cost-destination').value),duty_pct_override:$('#duty-override').value===''?null:Number($('#duty-override').value),hs_code:$('#hs-code').value,current_sell_price:$('#sell-price').value===''?null:Number($('#sell-price').value)}))}
function showCostResult(title,d){const missingText=d.result.missing_prices.map(x=>`${x.part_key||x.part_number||'Part'}: ${x.missing_reason}`).map(esc).join('<br>');$('#costresult').innerHTML=`<div class="card"><h3>${esc(title)}</h3><div class="scroll"><table><tr><th>Build-up line</th><th>AUD</th></tr>${Object.entries(d.result.lines).map(([k,v])=>`<tr><td>${esc(k.replaceAll('_',' '))}</td><td>${fmt(v)}</td></tr>`).join('')}</table></div>${d.result.units!==undefined?`<p>Per-unit landed cost: <b>AUD ${fmt(d.result.lines.landed)}</b> · Order total (${d.result.units} units): <b>AUD ${fmt(d.result.order_total)}</b></p>`:''}<p>${d.result.missing_prices.length} missing part prices · ${d.result.lines.landed_in_dest_currency==null?'No FX rate for destination currency':`Destination currency value: ${fmt(d.result.lines.landed_in_dest_currency)} ${esc(d.destination.currency)}`}</p>${missingText?`<div class="alert">${missingText}</div>`:''}</div>`}
async function saveFx(c,v){await api('fx',json('POST',{currency:c,rate_to_aud:Number(v)}))}
async function saveDest(id,k,v){await api('destination/'+id,json('POST',{[k]:v}))}
async function addFx(){const c=prompt('Currency code');if(c)await api('fx',json('POST',{currency:c.toUpperCase(),rate_to_aud:0}))}
async function addDestination(){const n=prompt('Destination name');if(n)await api('destination',json('POST',{name:n}))}
function costSettingForBlock(block,scope){if(block.params?.setting)return block.params.setting;return({markup:'internal_markup_pct',tooling:'tooling_markup_pct',freight_kg:'freight_usd_per_kg',multiply:'rrp_markup',labour:scope==='part'?'labour_usd_per_hr':''})[block.type]||''}
function costProductField(block,scope){return({exw:'exw_cny',labour:scope==='part'?'labour_hours':'labour_cny',packaging:'packaging_usd',tooling:'tool_cny',freight_kg:'weight_kg',kit_labour:'labour_cny'})[block.type]||''}
function costUnit(key){return key?.endsWith('_pct')?'%':key==='freight_usd_per_kg'?'USD/kg':key==='labour_usd_per_hr'?'USD/hr':'rate'}
function renderCostProductList(){const list=$('#cost-product-list');if(!list)return;const query=String(window.costSearch||'').toLowerCase(),products=(window.costProducts||[]).filter(row=>`${row.code} ${row.description}`.toLowerCase().includes(query)).slice(0,40);list.innerHTML=products.map(row=>`<button class="cost-product" data-action="choose-cost-product" data-code="${esc(row.code)}"><img src="/api/image/${encodeURIComponent(row.image_code||row.code)}" alt=""><span><b>${esc(row.code)}</b><br>${esc(row.description||'')}</span></button>`).join('')||'<span class="muted">No matching products.</span>'}
function costFlowBlockCard(block,index,data,result,scope,code){const setting=costSettingForBlock(block,scope),field=costProductField(block,scope),product=result.product||{},rateValue=setting?data.settings[setting]:field?product[field]:null,unit=setting?costUnit(setting):field?(field.endsWith('_cny')?'CNY':field.endsWith('_usd')?'USD':field.endsWith('_kg')?'kg':field==='labour_hours'?'hours':''):'',contribution=result.blocks[index]?.contribution||0,valueAfter=result.blocks[index]?.value_after;return `<article class="flow-card ${block.enabled?'':'disabled'}" draggable="true" data-cost-block="${index}"><div class="flow-head"><span class="flow-handle" title="Drag to reorder">⠿</span><strong>${esc(block.label||block.type)}</strong><label><input type="checkbox" data-action="cost-block-enabled" data-index="${index}" ${block.enabled?'checked':''}></label><button data-action="remove-cost-block" data-index="${index}" aria-label="Delete block">×</button></div><div class="flow-rate">${setting?`<input class="field" type="number" step="0.01" data-action="cost-setting" data-setting="${esc(setting)}" value="${esc(rateValue??'')}">`:field?`<input class="field" type="number" step="0.01" data-action="cost-product-input" data-field="${field}" data-code="${esc(code)}" value="${esc(rateValue??'')}">`:block.type==='fixed'?`<input class="field" type="number" step="0.01" data-action="cost-fixed-amount" data-index="${index}" value="${esc(block.params?.amount??0)}">`:block.type==='fx'?`<span>${fmt(data.fx?.[block.params?.from||'CNY'])} USD/unit</span>`:'<span>—</span>'}<small>${esc(unit)}</small></div><div class="flow-value">After: ${fmt(valueAfter)} USD</div><p><span class="contribution-chip">+ ${fmt(contribution)} USD</span></p></article>`}
function costFlowBlockCardV3(block,index,data,result,scope,code){const setting=costSettingForBlock(block,scope),field=costProductField(block,scope),product=result.product||{},settingValue=setting?data.settings[setting]:null,productValue=field?product[field]:null,unit=field?(field.endsWith('_cny')?'CNY':field.endsWith('_usd')?'USD':field.endsWith('_kg')?'kg':field==='labour_hours'?'hours':''):'',contribution=result.blocks[index]?.contribution||0,valueAfter=result.blocks[index]?.value_after,rateWidget=setting?`<label>Rate <input class="field" type="number" step="0.01" data-action="cost-setting" data-setting="${esc(setting)}" value="${esc(settingValue??'')}"><small>${esc(costUnit(setting))}</small></label>`:'',inputWidget=field?`<label>Input <input class="field" type="number" step="0.01" data-action="cost-product-input" data-field="${field}" data-code="${esc(code)}" value="${esc(productValue??'')}"><small>${esc(unit)}</small></label>`:'',fixedWidget=block.type==='fixed'?`<label>Amount <input class="field" type="number" step="0.01" data-action="cost-fixed-amount" data-index="${index}" value="${esc(block.params?.amount??0)}"><small>${esc(block.params?.currency||'USD')}</small></label>`:'',fxWidget=block.type==='fx'?`<span>${fmt(data.fx?.[block.params?.from||'CNY'])} USD/unit</span>`:'';return `<article class="flow-card ${block.enabled?'':'disabled'}" draggable="true" data-cost-block="${index}"><div class="flow-head"><span class="flow-handle" title="Drag to reorder">⠿</span><strong>${esc(block.label||block.type)}</strong><label><input type="checkbox" data-action="cost-block-enabled" data-index="${index}" ${block.enabled?'checked':''}></label><button data-action="remove-cost-block" data-index="${index}" aria-label="Delete block">×</button></div><div class="flow-rate">${rateWidget}${inputWidget}${fixedWidget}${fxWidget||(!rateWidget&&!inputWidget&&!fixedWidget?'<span>—</span>':'')}</div><div class="flow-value">After: ${fmt(valueAfter)} USD</div><p><span class="contribution-chip">+ ${fmt(contribution)} USD</span></p></article>`}
costFlowBlockCard=costFlowBlockCardV3;
async function costingFlowView(){const scope=window.costScope||'part',destination=window.costFlowDestination||'AU',catalog=await api(`cost-dashboard?kind=${scope}&destination=${destination}`);window.costProducts=catalog.rows||[];let code=window.costCode;if(!window.costProducts.some(row=>row.code===code))code=window.costProducts[0]?.code||'';window.costCode=code;if(!code){$('#app').innerHTML=`<h2>COSTING FLOW</h2><p class="muted">No ${scope}s to cost yet. Import a workbook or cost workbook in DATA.</p>`;return}const query=new URLSearchParams({code,scope,destination}),data=await api('cost-flow?'+query),result=data.result,blocks=data.flow;window.costFlowBlocks=blocks;window.costFlowScope=scope;window.costFlowDestination=destination;const contributionRows=blocks.map((block,index)=>({block,index,value:Number(result.blocks[index]?.contribution||0)})),palette=['#2876b8','#48a16b','#ddaa3a','#8a6bc1','#d57b53','#4a9da0','#8998a6'],positive=contributionRows.reduce((sum,row)=>sum+Math.max(0,row.value),0)||1,product=result.product||{},impact=window.costInputImpact||[];window.costInputImpact=[];const kitLabour=contributionRows.filter(row=>row.block.type==='kit_labour').reduce((sum,row)=>sum+row.value,0);$('#app').innerHTML=`<h2>COSTING FLOW</h2><div class="cost-top"><div class="card cost-picker"><div class="tabs scope-tabs">${[['part','Part'],['kit','Kit'],['assembly','Assembly']].map(([key,label])=>`<button class="${scope===key?'active':''}" data-action="cost-scope" data-scope="${key}">${label}</button>`).join('')}</div><div class="tabs destination-tabs">${['AU','US','EU'].map(key=>`<button class="${destination===key?'active':''}" data-action="cost-destination-select" data-destination="${key}">${key}</button>`).join('')}</div><input id="cost-product-search" class="field" placeholder="Search products…" value="${esc(window.costSearch||'')}"><div id="cost-product-list" class="cost-product-list"></div></div><div class="card"><img class="cost-thumb" src="/api/image/${encodeURIComponent(code)}" alt=""><h3>${esc(code)}</h3><p>${esc(product.description||product.name||'')}</p><span class="pill">${esc(scope)}</span></div></div><div class="cost-flow-layout"><section><div class="flow-grid">${blocks.map((block,index)=>costFlowBlockCard(block,index,data,result,scope,code)).join('')}</div><div class="toolbar"><select id="cost-add-block-type" class="field">${['exw','markup','fx','labour','packaging','tooling','freight_kg','pct_of','checkpoint','children','kit_labour','fixed','multiply'].map(type=>`<option value="${type}">${type.replaceAll('_',' ')}</option>`).join('')}</select><button data-action="add-cost-block">+ Add block</button><button class="primary" data-action="save-cost-flow">Save flow</button></div></section><aside class="cost-side"><div class="card"><h3>Cost contributions</h3><div class="contribution-bar">${contributionRows.map(({value},index)=>value>0?`<span title="${esc(blocks[index].label)} ${fmt(value)} USD" style="width:${Math.max(1,value/positive*100)}%;background:${palette[index%palette.length]}"></span>`:'').join('')}</div>${contributionRows.map(({block,value},index)=>`<p><span class="pill" style="border-left:9px solid ${palette[index%palette.length]}">${esc(block.label)}</span> ${fmt(value)} USD</p>`).join('')}</div><div class="card"><h3>Sell side</h3><p>Landed USD <b>${fmt(result.landed_usd)}</b></p><p>Landed AUD <b>${fmt(result.landed_aud)}</b></p><p>Calculated RRP AUD <b>${fmt(result.rrp_aud)}</b></p>${result.web_rrp_aud==null?'<p class="muted">Not sold separately</p>':`<p>Web RRP AUD <b>${fmt(result.web_rrp_aud)}</b></p><span class="margin-chip ${result.web?.below_target?'below':''}">Retained ${fmt(result.web?.margin_pct)}%</span><span class="margin-chip ${result.tier1?.below_target?'below':''}">Tier 1 ${fmt(result.tier1?.margin_pct)}%</span><span class="margin-chip ${result.tier2?.below_target?'below':''}">Tier 2 ${fmt(result.tier2?.margin_pct)}%</span>`}${result.reference_landed_usd!=null?`<p>Reference landed USD ${fmt(result.reference_landed_usd)} · gap ${fmt((result.landed_usd??0)-result.reference_landed_usd)}</p>`:''}${scope==='kit'?`<p>Kit labour delta ${fmt(kitLabour)} USD · contents-only ${fmt((result.landed_usd??0)-kitLabour)} USD</p>`:''}${result.unpriced?`<div class="alert">${esc(result.missing_reason)}</div>`:''}</div>${impact.length?`<div class="card"><h3>Where-used landed impact</h3>${impact.map(row=>`<p>${esc(row.code)} · ${fmt(row.previous_landed_usd)} → ${fmt(row.landed_usd)} USD · Δ ${fmt(row.delta_usd)} USD</p>`).join('')}</div>`:''}</aside></div>`;renderCostProductList()}
costingView=costingFlowView;
const originalCostingViewForFx=costingView;costingView=async function(){await originalCostingViewForFx();if(!window.costFlowBlocks)return;const query=new URLSearchParams({code:window.costCode,scope:window.costScope||'part',destination:window.costFlowDestination||'AU'}),data=await api('cost-flow?'+query);window.costFlowFx=data.fx||{};document.querySelectorAll('.flow-card[data-cost-block]').forEach(card=>{const block=window.costFlowBlocks[Number(card.dataset.costBlock)];if(block?.type!=='fx'||card.querySelector('[data-action="cost-fx-rate"]'))return;const input=document.createElement('input');input.className='field';input.type='number';input.step='0.0001';input.dataset.action='cost-fx-rate';input.dataset.currency=block.params?.from||'CNY';input.value=window.costFlowFx[input.dataset.currency]??'';card.querySelector('.flow-rate').append(input)})};
async function dataView(){const d=await api('data');$('#app').innerHTML=`<h2>DATA</h2><div class="split"><div class="card"><h3>Import workbook / CAD list</h3><p class="hint">Import always previews before committing. Empty database by default.</p><input type="file" id="importfile" accept=".xlsx,.xlsm,.csv"><div class="toolbar"><select id="importmode" class="field"><option value="workbook">Workbook</option><option value="cad">CAD parts list</option><option value="prices">Prices</option></select><select id="cadassembly" class="field">${d.assemblies.map(a=>`<option>${esc(a.code)}</option>`).join('')}</select><button class="primary" onclick="previewUpload()">Preview import</button></div><div id="preview" class="preview"></div></div><div class="card"><h3>Import prices from PartsFinder</h3><input id="pfpath" class="field" placeholder="Path to partsfinder.db" style="width:100%"><button onclick="previewPF()">Preview matched prices</button><div id="pfpreview"></div><h3>Export / safety</h3><button onclick="download('AssemblyBuilder.xlsx','data/export')">Export full workbook</button><p><button onclick="flushAll()">Flush all data</button></p></div></div><div class="card"><h3>Check Fusion BOM against master</h3><p>Read-only comparison. Differences are labelled “Fusion is out of date here”.</p><input type="file" id="fusion-file" accept=".xlsx,.xlsm,.csv"><select id="fusion-assembly" class="field">${d.assemblies.map(a=>`<option value="${esc(a.code)}">${esc(a.code)}</option>`).join('')}</select><button onclick="checkFusion()">Compare to master</button><div id="fusion-result"></div></div><div class="card"><h3>Recent changes · undo</h3>${d.edits.map(x=>`<p>${esc(x.ts)} · ${esc(x.tbl)} ${esc(x.row_id)}.${esc(x.field)}: ${esc(x.old)} → ${esc(x.new)} ${x.undone?'(undone)':`<button data-action="undo-edit" data-id="${x.id}">Undo</button>`}</p>`).join('')||'<p class="muted">No edits yet.</p>'}</div><div class="card"><h3>Imports copied to raw/</h3>${d.raw.map(x=>`<p>${esc(x)}</p>`).join('')||'<p class="muted">None yet.</p>'}</div>`}
async function saveCostFlow(){await api('cost-flow',json('POST',{scope:window.costFlowScope,destination:window.costFlowDestination,blocks:window.costFlowBlocks}));costingView()}
async function saveCostSettingInput(el){await api('cost-setting',json('POST',{key:el.dataset.setting,destination:el.dataset.destination||window.costFlowDestination,value:el.value}));costingView()}
async function saveCostProductInput(el){const result=await api('cost-input',json('POST',{scope:window.costFlowScope,code:window.costCode,field:el.dataset.field,value:el.value}));window.costInputImpact=result.where_used_impact||[];costingView()}
async function costDashboardView(){const kind=window.costDashboardKind||'part',destination=window.costDashboardDestination||'AU',groupBy=window.costDashboardGroup||'',below=!!window.costDashboardBelow,unpriced=!!window.costDashboardUnpriced,query=new URLSearchParams({kind,destination,group_by:groupBy,below_target:below?'1':'0',unpriced:unpriced?'1':'0'}),data=await api('cost-dashboard?'+query),rows=data.rows||[],sort=window.costDashboardSort||'code',direction=window.costDashboardDirection||1;rows.sort((a,b)=>{const av=a[sort]??'',bv=b[sort]??'';return(typeof av==='number'&&typeof bv==='number'?(av-bv):String(av).localeCompare(String(bv)))*direction});const fields=[['po_value_usd','PO value USD'],['landed_usd','Total landed USD'],['landed_aud','Landed AUD'],['rrp_aud','Calc RRP AUD'],['web_rrp_aud','Web RRP AUD'],['retained_margin_pct','Retained margin %'],['tier1_margin_pct','Tier 1 %'],['tier2_margin_pct','Tier 2 %']];let lastGroup=null;const body=rows.map(row=>{const group=groupBy?(row[groupBy]||'Unassigned'):'';let heading='';if(groupBy&&group!==lastGroup){lastGroup=group;heading=`<tr><th colspan="12">${esc(group)}</th></tr>`}const total=row.contributions.reduce((sum,value)=>sum+Math.max(0,Number(value)||0),0)||1,bar=row.contributions.map((value,index)=>value>0?`<span style="width:${Math.max(1,value/total*100)}%;background:${['#2876b8','#48a16b','#ddaa3a','#8a6bc1','#d57b53'][index%5]}"></span>`:'').join('');return `${heading}<tr data-action="open-cost-flow-row" data-code="${esc(row.code)}" data-scope="${kind}"><td><img class="cost-thumb" src="/api/image/${encodeURIComponent(row.image_code||row.code)}" alt=""></td><td>${esc(row.code)}</td><td>${esc(row.description)}</td>${fields.map(([field])=>`<td>${field.includes('margin')?fmt(row[field])+'%':fmt(row[field])}</td>`).join('')}<td><div class="cost-dash-bar">${bar}</div></td></tr>`}).join('');$('#app').innerHTML=`<h2>COST DASHBOARD</h2><div class="tabs">${[['part','Parts'],['assembly','Assemblies'],['kit','Kits']].map(([key,label])=>`<button class="${kind===key?'active':''}" data-action="cost-dashboard-kind" data-kind="${key}">${label}</button>`).join('')}</div><div class="toolbar"><label>Destination <select class="field" data-action="cost-dashboard-destination">${[['AU','Australia'],['US','United States'],['EU','Europe']].map(([key,label])=>`<option value="${key}" ${destination===key?'selected':''}>${label}</option>`).join('')}</select></label><label>Group by <select class="field" data-action="cost-dashboard-group"><option value="">None</option><option value="classification" ${groupBy==='classification'?'selected':''}>Classification</option><option value="supplier" ${groupBy==='supplier'?'selected':''}>Supplier</option></select></label><label><input type="checkbox" data-action="cost-dashboard-below" ${below?'checked':''}> Below target</label><label><input type="checkbox" data-action="cost-dashboard-unpriced" ${unpriced?'checked':''}> Unpriced</label></div><div class="scroll"><table class="cost-dashboard-table"><thead><tr><th>Image</th><th class="sortable" data-action="sort-cost-dashboard" data-sort="code">Code</th><th class="sortable" data-action="sort-cost-dashboard" data-sort="description">Description</th>${fields.map(([field,label])=>`<th class="sortable" data-action="sort-cost-dashboard" data-sort="${field}">${label}</th>`).join('')}<th>Contribution</th></tr></thead><tbody>${body||'<tr><td colspan="12" class="muted">No products match these filters.</td></tr>'}</tbody></table></div>`}
async function partDetailV3(key){const [d,impact]=await Promise.all([api('part/'+encodeURIComponent(key)),api('cost-impact?part='+encodeURIComponent(key))]),p=d.part;$('#app').innerHTML=`<div class="toolbar"><button onclick="partsView()">← Parts</button><button data-action="open-cost-flow-row" data-code="${esc(key)}" data-scope="part">Open cost flow</button></div><div class="cost-top"><img class="cost-thumb" src="/api/image/${encodeURIComponent(key)}" alt=""><h2>${esc(p.part_number||p.key)} — ${esc(p.description||'')}</h2></div><div class="grid">${[['part_number','Part number'],['g_number','G-Number'],['description','Description'],['material','Material'],['classification','Classification'],['supplier_type','Supplier type'],['supplier','Supplier'],['suggested_code','Suggested code'],['hs_code','HS code'],['weight_kg','Weight kg'],['notes','Notes']].map(([field,label])=>`<label>${label}<input class="field" data-action="save-field" data-table="parts" data-rowid="${esc(key)}" data-field="${field}" value="${esc(p[field]||'')}"></label>`).join('')}</div><h3>Price history</h3><div class="toolbar"><input id="pcost" class="field" type="number" placeholder="Unit cost"><input id="pcur" class="field" value="AUD" placeholder="Currency"><input id="psupplier" class="field" placeholder="Supplier"><input id="pdate" class="field" placeholder="Date"><input id="pmoq" class="field" placeholder="MOQ"><button data-action="add-part-cost" data-key="${esc(key)}">Add price</button></div>${d.costs.map(c=>`<p>${fmt(c.unit_cost)} ${esc(c.currency)} · ${esc(c.date)} · ${esc(c.supplier)} · ${esc(c.source)} <button data-action="delete-part-cost" data-id="${c.id}" data-key="${esc(key)}">Delete</button></p>`).join('')||'<p class="muted">No price history.</p>'}<h3>Where-used landed cost</h3><div class="scroll"><table><tr><th>Assembly / Kit</th><th>Part quantity</th><th>Landed USD</th><th>Cost status</th></tr>${impact.where_used.map(row=>`<tr><td>${esc(row.code)}</td><td>${fmt(row.quantity)}</td><td>${fmt(row.landed_usd)}</td><td>${esc(row.missing_reason||'Priced')}</td></tr>`).join('')||'<tr><td colspan="4" class="muted">Not used in an assembly or kit.</td></tr>'}</table></div>`}
partDetail=partDetailV3;
function addThumbToRow(row,code){if(!code||row.querySelector('.cost-thumb'))return;const cell=row.querySelector('td');if(!cell)return;const image=document.createElement('img');image.className='cost-thumb';image.alt='';image.src='/api/image/'+encodeURIComponent(code);cell.prepend(image)}
const originalAssemblyDetailForImages=assemblyDetail,originalAssemblyViewForImages=assemblyView,originalPartsViewForImages=partsView,originalDashboardViewForImages=dashboardView;
assemblyDetail=async function(code){await originalAssemblyDetailForImages(code);const heading=$('#app h2');if(heading&&!heading.querySelector('.cost-thumb')){const image=document.createElement('img');image.className='cost-thumb';image.alt='';image.src='/api/image/'+encodeURIComponent(code);heading.prepend(image)}};
assemblyView=async function(){await originalAssemblyViewForImages();document.querySelectorAll('#app tr[data-action="open-assembly"]').forEach(row=>addThumbToRow(row,row.dataset.code))};
partsView=async function(){await originalPartsViewForImages();document.querySelectorAll('#app tr[data-action="open-part"]').forEach(row=>addThumbToRow(row,row.dataset.key||row.dataset.code))};
dashboardView=async function(){await originalDashboardViewForImages();document.querySelectorAll('#app tr[data-code]').forEach(row=>addThumbToRow(row,row.dataset.code))};
document.addEventListener('input',event=>{if(event.target.id==='cost-product-search'){window.costSearch=event.target.value;renderCostProductList()}});
document.addEventListener('change',event=>{const input=event.target.closest('[data-action="cost-fx-rate"]');if(input)api('fx-usd',json('POST',{currency:input.dataset.currency,usd_per_unit:Number(input.value)})).then(costingView).catch(error)});
function addFlowEditorControls(){const icons={exw:'📦',markup:'↗',fx:'💱',labour:'⚒',packaging:'🧰',tooling:'🛠',freight_kg:'🚚',pct_of:'%',checkpoint:'✓',children:'▤',kit_labour:'⚒',fixed:'$',multiply:'×'};document.querySelectorAll('.flow-card[data-cost-block]').forEach((card,index)=>{const title=card.querySelector('.flow-head strong'),block=window.costFlowBlocks[index];if(title&&!title.dataset.icon){title.dataset.icon='1';title.prepend(document.createTextNode(`${icons[block?.type]||'◉'} `))}const button=document.createElement('button');button.className='flow-insert';button.type='button';button.title='Insert a block here';button.textContent='＋';button.dataset.action='insert-cost-block';button.dataset.index=String(index+1);card.after(button)})}
const originalCostingViewForInsert=costingView;costingView=async function(){await originalCostingViewForInsert();addFlowEditorControls()};
document.addEventListener('click',event=>{const el=event.target.closest('[data-action]');if(!el)return;if(el.dataset.action==='insert-cost-block'){document.querySelector('.block-palette')?.remove();const palette=document.createElement('div');palette.className='card block-palette';palette.innerHTML=['exw','markup','fx','labour','packaging','tooling','freight_kg','pct_of','checkpoint','children','kit_labour','fixed','multiply'].map(type=>`<button data-action="choose-insert-block" data-index="${esc(el.dataset.index)}" data-type="${type}">${type.replaceAll('_',' ')}</button>`).join('');el.after(palette)}else if(el.dataset.action==='choose-insert-block'){const type=el.dataset.type,params=type==='fx'?{from:'CNY'}:type==='pct_of'?{setting:'duty_pct',of:'Landed'}:type==='checkpoint'?{name:'Checkpoint'}:type==='multiply'?{setting:'rrp_markup',checkpoint:'RRP'}:type==='fixed'?{currency:'USD',amount:0}:{};window.costFlowBlocks.splice(Number(el.dataset.index),0,{id:(crypto.randomUUID?.()||Math.random().toString(36).slice(2)).slice(0,10),type,label:type.replaceAll('_',' '),enabled:true,params});saveCostFlow().catch(error)}});
document.addEventListener('click',event=>{const el=event.target.closest('[data-action]');if(!el)return;const action=el.dataset.action;if(action==='cost-scope'){window.costScope=el.dataset.scope;window.costCode='';costingView()}else if(action==='cost-destination-select'){window.costFlowDestination=el.dataset.destination;costingView()}else if(action==='choose-cost-product'){window.costCode=el.dataset.code;costingView()}else if(action==='save-cost-flow'){saveCostFlow().catch(error)}else if(action==='add-cost-block'){const type=$('#cost-add-block-type').value,params=type==='fx'?{from:'CNY'}:type==='pct_of'?{setting:'duty_pct',of:'Landed'}:type==='checkpoint'?{name:'Checkpoint'}:type==='multiply'?{setting:'rrp_markup',checkpoint:'RRP'}:type==='fixed'?{currency:'USD',amount:0}:{};window.costFlowBlocks.push({id:(crypto.randomUUID?.()||Math.random().toString(36).slice(2)).slice(0,10),type,label:type.replaceAll('_',' '),enabled:true,params});saveCostFlow().catch(error)}else if(action==='remove-cost-block'){window.costFlowBlocks.splice(Number(el.dataset.index),1);saveCostFlow().catch(error)}else if(action==='open-cost-flow-row'){window.costScope=el.dataset.scope;window.costCode=el.dataset.code;tab='COSTING';nav();costingView()}else if(action==='sort-cost-dashboard'){if(window.costDashboardSort===el.dataset.sort)window.costDashboardDirection*=-1;else{window.costDashboardSort=el.dataset.sort;window.costDashboardDirection=1}costDashboardView()}});
document.addEventListener('change',event=>{const el=event.target.closest('[data-action]');if(!el)return;const action=el.dataset.action;if(action==='cost-setting')saveCostSettingInput(el).catch(error);else if(action==='cost-product-input')saveCostProductInput(el).catch(error);else if(action==='cost-block-enabled'){const index=Number(el.dataset.index);window.costFlowBlocks[index].enabled=el.checked;saveCostFlow().catch(error)}else if(action==='cost-fixed-amount'){const index=Number(el.dataset.index);window.costFlowBlocks[index].params.amount=Number(el.value);saveCostFlow().catch(error)}else if(action==='cost-dashboard-kind'){window.costDashboardKind=el.dataset.kind;costDashboardView()}else if(action==='cost-dashboard-destination'){window.costDashboardDestination=el.value;costDashboardView()}else if(action==='cost-dashboard-group'){window.costDashboardGroup=el.value;costDashboardView()}else if(action==='cost-dashboard-below'){window.costDashboardBelow=el.checked;costDashboardView()}else if(action==='cost-dashboard-unpriced'){window.costDashboardUnpriced=el.checked;costDashboardView()}});
document.addEventListener('dragstart',event=>{const card=event.target.closest('[data-cost-block]');if(card){event.dataTransfer.setData('text/plain',String(card.dataset.costBlock));event.dataTransfer.effectAllowed='move'}});
document.addEventListener('dragover',event=>{if(event.target.closest('[data-cost-block]'))event.preventDefault()});
document.addEventListener('drop',event=>{const card=event.target.closest('[data-cost-block]');if(!card)return;event.preventDefault();const from=Number(event.dataTransfer.getData('text/plain')),to=Number(card.dataset.costBlock);if(from===to||!Number.isInteger(from)||!Number.isInteger(to))return;const [block]=window.costFlowBlocks.splice(from,1);window.costFlowBlocks.splice(to,0,block);saveCostFlow().catch(error)});
async function dataViewV3(){const [d,settings]=await Promise.all([api('data'),api('app-settings')]);const result=window.dataActionResult;window.dataActionResult=null;$('#app').innerHTML=`<h2>DATA</h2>${result?`<div class="alert">${esc(JSON.stringify(result))}</div>`:''}<div class="split"><div class="card"><h3>Import workbook / CAD list</h3><p class="hint">Import always previews before committing. The app starts empty; cost workbooks add purchasing and sell-side inputs.</p><input type="file" id="importfile" accept=".xlsx,.xlsm,.csv"><div class="toolbar"><select id="importmode" class="field"><option value="workbook">BOM workbook</option><option value="cad">CAD parts list</option><option value="prices">Prices</option><option value="cost_workbook">Cost workbook</option></select><select id="cadassembly" class="field">${d.assemblies.map(a=>`<option value="${esc(a.code)}">${esc(a.code)}</option>`).join('')}</select><button class="primary" onclick="previewUpload()">Preview import</button></div><div id="preview" class="preview"></div></div><div class="card"><h3>Import prices from PartsFinder</h3><input id="pfpath" class="field" placeholder="Path to partsfinder.db" style="width:100%"><button onclick="previewPF()">Preview matched prices</button><div id="pfpreview"></div><h3>Export / safety</h3><button onclick="download('AssemblyBuilder.xlsx','data/export')">Export full workbook</button><p><button onclick="flushAll()">Flush all data</button></p></div></div><div class="split"><div class="card"><h3>Catalogue images</h3><p>Preview matched and unmatched products before importing a PDF, ZIP or named image files.</p><input type="file" id="image-import-file" accept=".pdf,.zip,.png,.jpg,.jpeg,.webp"><button onclick="previewImagesUpload()">Preview image import</button><div id="image-preview"></div></div><div class="card"><h3>Watched folders</h3><label>Images / catalogue folder <input id="images-folder" class="field" style="width:100%" value="${esc(settings.images_folder)}"></label><label>Drawings / packs folder <input id="drawings-folder" class="field" style="width:100%" value="${esc(settings.drawings_folder)}"></label><div class="toolbar"><button onclick="saveWatchedFolders()">Save folders</button><button onclick="refreshWatchedFolders()">Scan now</button></div><p class="hint">Images are copied into the data folder; matching PDFs, drawings and production packs attach by code. Files are never moved or deleted.</p>${d.unmatched_files.length?`<h4>Unmatched files</h4>${d.unmatched_files.map(file=>`<div class="toolbar"><span>${esc(file.filename)} · ${esc(file.message)}</span><select class="field"><option value="">Choose assembly</option>${d.assemblies.map(a=>`<option value="${esc(a.code)}">${esc(a.code)}</option>`).join('')}</select><button data-action="map-folder-file" data-path="${esc(file.path)}">Map</button></div>`).join('')}`:'<p class="muted">No unmatched files.</p>'}</div></div><div class="card"><h3>Data folder</h3><p>Current: <code>${esc(settings.data_dir)}</code></p><p>Config: <code>${esc(settings.config_path)}</code></p><label>New data folder <input id="new-data-dir" class="field" style="width:100%" placeholder="/path/to/AssemblyBuilder data"></label><label><input id="copy-data-dir" type="checkbox"> Copy current data (never moves or deletes it)</label><button onclick="saveDataDirectory()">Save for next restart</button><p class="hint">${esc(settings.one_pc_at_a_time)}</p></div><div class="card"><h3>Check Fusion BOM against master</h3><p>Read-only comparison. Differences are labelled “Fusion is out of date here”.</p><input type="file" id="fusion-file" accept=".xlsx,.xlsm,.csv"><select id="fusion-assembly" class="field">${d.assemblies.map(a=>`<option value="${esc(a.code)}">${esc(a.code)}</option>`).join('')}</select><button onclick="checkFusion()">Compare to master</button><div id="fusion-result"></div></div><div class="card"><h3>Recent changes · undo</h3>${d.edits.map(x=>`<p>${esc(x.ts)} · ${esc(x.tbl)} ${esc(x.row_id)}.${esc(x.field)}: ${esc(x.old)} → ${esc(x.new)} ${x.undone?'(undone)':`<button data-action="undo-edit" data-id="${x.id}">Undo</button>`}</p>`).join('')||'<p class="muted">No edits yet.</p>'}</div><div class="card"><h3>Imports copied to raw/</h3>${d.raw.map(x=>`<p>${esc(x)}</p>`).join('')||'<p class="muted">None yet.</p>'}</div>`}
dataView=dataViewV3;
async function previewImagesUpload(){const file=$('#image-import-file').files[0];if(!file)throw Error('Choose a catalogue PDF, ZIP, or image');const form=new FormData();form.append('file',file);const response=await fetch('/api/images/import',{method:'POST',headers:{'X-PB-App':'1'},body:form}),data=await response.json();if(!response.ok)throw Error(data.error);window.imagePreviewId=data.preview_id;$('#image-preview').innerHTML=`<p>${data.matched.length} matched · ${data.unmatched.length} unmatched</p><p>Matched: ${esc(data.matched.map(x=>x.code).join(', ')||'none')}</p>${data.unmatched.length?`<pre>${esc(JSON.stringify(data.unmatched,null,2))}</pre>`:''}<button class="primary" onclick="commitImageUpload()">Import matched images</button>`}
async function commitImageUpload(){const result=await api('images/commit',json('POST',{preview_id:window.imagePreviewId}));window.dataActionResult=result;dataView()}
async function saveWatchedFolders(){const result=await api('app-settings',json('POST',{images_folder:$('#images-folder').value,drawings_folder:$('#drawings-folder').value}));window.dataActionResult=result;dataView()}
async function refreshWatchedFolders(){window.dataActionResult=await api('folders/refresh',json('POST',{}));dataView()}
async function saveDataDirectory(){try{const path=$('#new-data-dir').value.trim();if(!path)throw Error('Enter a data folder path');window.dataActionResult=await api('app-settings',json('POST',{data_dir:path,copy_current:$('#copy-data-dir').checked}));dataView()}catch(e){error(e)}}
async function mapFolderFile(el){const assembly=el.parentElement.querySelector('select').value;if(!assembly)throw Error('Choose an assembly');await api('folder-map',json('POST',{path:el.dataset.path,assembly_code:assembly}));await refreshWatchedFolders()}
document.addEventListener('click',event=>{const el=event.target.closest('[data-action="map-folder-file"]');if(el)mapFolderFile(el).catch(error)});
async function checkFusion(){const file=$('#fusion-file').files[0];if(!file)throw Error('Choose a Fusion export first');const form=new FormData();form.append('file',file);form.append('assembly_code',$('#fusion-assembly').value);const r=await fetch('/api/fusion/compare',{method:'POST',headers:{'X-PB-App':'1'},body:form}),d=await r.json();if(!r.ok)throw Error(d.error);$('#fusion-result').innerHTML=`<h4>Fusion is out of date here</h4>${d.differences.length?`<pre>${esc(JSON.stringify(d.differences,null,2))}</pre>`:'<p class="muted">No differences found.</p>'}`}
async function previewUpload(){try{const file=$('#importfile').files[0];if(!file)throw Error('Choose a file first');const fd=new FormData();fd.append('file',file);fd.append('mode',$('#importmode').value);fd.append('assembly_code',$('#cadassembly').value);const r=await fetch('/api/import/preview',{method:'POST',headers:{'X-PB-App':'1'},body:fd});const d=await r.json();if(!r.ok)throw Error(d.error);if(d.mode==='prices'){pricePreview=d.preview_id;$('#preview').innerHTML=`Matched ${d.matched} prices; ${d.unmatched} unmatched.<button onclick="commitPrices()">Commit prices</button>`;return}previewId=d.preview_id;$('#preview').innerHTML=`<h4>Preview: ${esc(d.filename)}</h4><p>${d.counts.assemblies} assemblies · ${d.counts.parts} new/changed parts · ${d.counts.lines} changed lines · ${d.counts.prices} new prices · ${d.counts.flags} new flags</p>${d.assemblies.map(a=>`<label><input type="checkbox" checked value="${esc(a.code)}"><b>${esc(a.code)}</b> ${a.new_assembly?'New assembly':'Existing'}: +${a.added.length} added · −${a.removed.length} removed · ~${a.changed.length} changed; ${a.line_count} lines</label><details><summary>Line-level differences</summary><pre>${esc(JSON.stringify({added:a.added,removed:a.removed,changed:a.changed},null,2))}</pre></details>`).join('')}<details><summary>Part changes and new flags</summary><pre>${esc(JSON.stringify({parts:d.parts,flags:d.flags},null,2))}</pre></details><button class="primary" onclick="commitImport()">Commit selected</button>`}catch(e){error(e)}}
async function previewUploadV3(){try{const file=$('#importfile').files[0];if(!file)throw Error('Choose a file first');const form=new FormData();form.append('file',file);form.append('mode',$('#importmode').value);form.append('assembly_code',$('#cadassembly').value);const response=await fetch('/api/import/preview',{method:'POST',headers:{'X-PB-App':'1'},body:form}),data=await response.json();if(!response.ok)throw Error(data.error);if(data.mode==='prices'){pricePreview=data.preview_id;$('#preview').innerHTML=`Matched ${data.matched} prices; ${data.unmatched} unmatched.<button onclick="commitPrices()">Commit prices</button>`;return}previewId=data.preview_id;if(data.mode==='cost_workbook'){$('#preview').innerHTML=`<h4>Preview cost workbook: ${esc(data.filename)}</h4><p>${data.counts.parts} part changes · ${data.counts.assemblies} assemblies · ${data.counts.kits} kits · ${data.counts.master_rows} Master rows</p><details><summary>Changed values</summary><pre>${esc(JSON.stringify(data.changes,null,2))}</pre></details><button class="primary" onclick="commitImport()">Commit cost inputs</button>`;return}$('#preview').innerHTML=`<h4>Preview: ${esc(data.filename)}</h4><p>${data.counts.assemblies} assemblies · ${data.counts.parts} new/changed parts · ${data.counts.lines} changed lines · ${data.counts.prices} new prices · ${data.counts.flags} new flags</p>${data.assemblies.map(a=>`<label><input type="checkbox" checked value="${esc(a.code)}"><b>${esc(a.code)}</b> ${a.new_assembly?'New assembly':'Existing'}: +${a.added.length} added · −${a.removed.length} removed · ~${a.changed.length} changed; ${a.line_count} lines</label><details><summary>Line-level differences</summary><pre>${esc(JSON.stringify({added:a.added,removed:a.removed,changed:a.changed},null,2))}</pre></details>`).join('')}<details><summary>Part changes and new flags</summary><pre>${esc(JSON.stringify({parts:data.parts,flags:data.flags},null,2))}</pre></details><button class="primary" onclick="commitImport()">Commit selected</button>`}catch(e){error(e)}}
previewUpload=previewUploadV3;
async function commitImport(){const selected=[...$('#preview').querySelectorAll('input:checked')].map(x=>x.value);await api('import/commit',json('POST',{preview_id:previewId,assemblies:selected}));dataView()}
async function commitPrices(){await api('prices/commit',json('POST',{preview_id:pricePreview}));dataView()}
async function previewPF(){const d=await api('partsfinder/preview',json('POST',{path:$('#pfpath').value}));pricePreview=d.preview_id;$('#pfpreview').innerHTML=`<p>${d.matched} matched prices found.</p><button onclick="commitPrices()">Import matched prices</button>`}
async function flushAll(){if(prompt('Type FLUSH to delete all Assembly Builder data')==='FLUSH'){await api('flush',json('POST',{confirm:'FLUSH'}));location.reload()}}
async function undo(id){await api('edits/'+id+'/undo',json('POST',{}));dataView()}
const v4style=document.createElement('style');v4style.textContent=`
body{font-size:14px}.layout{align-items:flex-start}nav{position:sticky;top:67px;height:calc(100vh - 67px);overflow-y:auto;flex:0 0 190px}main{min-width:0;padding-top:12px}#app>h2{margin-top:0}
.image-placeholder{display:inline-flex;align-items:center;justify-content:center;background:#edf0f2;color:#8b969e;border-radius:6px;min-width:40px;min-height:40px}
.cost-picker-strip{display:flex;gap:8px;overflow-x:auto;overflow-y:hidden;flex-wrap:nowrap;padding:6px 0 10px;scrollbar-width:thin}
.cost-product-v4{flex:0 0 150px;width:150px;height:132px;text-align:left;padding:6px;display:flex;flex-direction:column;gap:3px;overflow:hidden}
.cost-product-v4 img,.cost-product-v4 .image-placeholder{width:48px;height:48px;object-fit:contain;align-self:center}
.cost-product-v4 b{display:block;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;font-size:12px}
.cost-product-v4 span:last-child{font-size:12px;line-height:1.25;display:-webkit-box;-webkit-line-clamp:2;-webkit-box-orient:vertical;overflow:hidden}
.cost-flow-chain{display:flex;flex-wrap:wrap;align-items:center;gap:5px}.flow-card-v4{width:190px;min-height:145px;flex:0 0 190px;padding:10px;border:1px solid var(--edge);border-radius:10px;background:var(--panel)}
.flow-card-v4.disabled{opacity:.55}.flow-head-v4{display:flex;align-items:center;gap:5px;font-size:13px}.flow-head-v4 strong{flex:1}.flow-head-v4 button{padding:2px 6px}
.flow-rate-v4{display:flex;align-items:center;gap:4px;margin:8px 0}.flow-rate-v4 input{width:70px;padding:4px}.flow-rate-v4 small{color:var(--muted)}
.flow-value-v4{font-size:15px;font-weight:700}.flow-card-v4 p{margin:8px 0 0}.flow-card-v4 .milestone{font-size:17px;font-weight:750;color:var(--blue)}
.flow-connector{display:flex;align-items:center;gap:4px;color:var(--muted)}.flow-connector:before{content:'';width:12px;border-top:1px solid var(--edge)}
.flow-plus{width:24px;height:24px;border-radius:50%;padding:0;line-height:20px}.cost-flow-top{display:grid;grid-template-columns:1fr 220px;gap:12px}.cost-picker{min-width:0}
.cost-flow-layout{display:grid;grid-template-columns:minmax(0,1fr) 320px;gap:14px;margin-top:12px}.cost-side{display:flex;flex-direction:column;gap:10px}
.cost-dashboard-table img{width:40px;height:40px;object-fit:contain}.cost-dash-bar{display:flex;width:110px;height:10px;border-radius:5px;overflow:hidden;background:var(--edge)}.cost-dash-bar span{height:100%}
.contribution-legend{display:flex;gap:12px;flex-wrap:wrap;font-size:12px}.contribution-legend span:before{content:'';display:inline-block;width:10px;height:10px;margin-right:4px;background:var(--legend)}
.tabs button.active{background:var(--blue);color:#fff;border-color:var(--blue)}
.part-code{display:flex;align-items:center;gap:8px;min-width:0}.part-code img,.part-code .image-placeholder{width:40px;height:40px;flex:0 0 40px;object-fit:contain;background:#f4f5f6;border-radius:6px}.part-code span{min-width:0}
.order-layout{display:grid;grid-template-columns:minmax(0,1fr) 300px;gap:14px}.order-products{display:grid;grid-template-columns:repeat(auto-fill,minmax(185px,1fr));gap:10px}
.order-card{position:relative;border:1px solid var(--edge);border-radius:10px;background:var(--panel);padding:8px}
.order-card.selected{border:2px solid var(--blue)}.order-card img,.order-card .order-photo{height:120px;width:100%;object-fit:contain;background:#f4f5f6;border-radius:6px}
.order-card .order-code{font-weight:700;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}.order-card .order-name{height:34px;display:-webkit-box;-webkit-line-clamp:2;-webkit-box-orient:vertical;overflow:hidden}
.qty-badge{position:absolute;right:12px;top:12px;background:var(--blue);color:#fff;border-radius:20px;padding:4px 9px;font-weight:700}
.order-basket{position:sticky;top:82px;align-self:start}.order-basket li{margin:5px 0}.review-groups{display:flex;gap:6px;flex-wrap:wrap;margin:10px 0}.review-group{display:inline-flex;align-items:center;gap:5px}.review-progress{height:8px;background:var(--edge);border-radius:5px;overflow:hidden}.review-progress span{display:block;height:100%;background:#39a875}
.recent-change{padding:6px 0;border-bottom:1px solid var(--edge)}.severity-red{color:#b42318}.severity-amber{color:#a56b00}.severity-info{color:#506c83}
@media(max-width:850px){nav{position:static;height:auto;overflow:visible;flex-basis:auto}.layout{display:block}.cost-flow-layout,.cost-flow-top,.order-layout{grid-template-columns:1fr}.order-basket{position:static}.cost-flow-chain{overflow-x:auto;flex-wrap:nowrap}}
`;document.head.append(v4style);
function imageMarkup(row,cls=''){return row?.has_image?`<img class="${cls}" src="/api/image/${encodeURIComponent(row.image_code||row.code)}" alt="">`:`<span class="image-placeholder ${cls}">▧</span>`}
function openCost(code,scope){window.costCode=code;window.costScope=scope;tab='COSTING';nav();costingView()}
async function dashboardViewV4(){const d=await api('dashboard'),rows=d.assemblies||[],filter=window.dashboardFilter||'all',query=(window.dashboardSearch||'').toLowerCase(),visible=rows.filter(r=>(filter==='all'||r.type.toLowerCase()===(filter==='kits'?'kit':'assembly'))&&(`${r.code} ${r.name}`.toLowerCase().includes(query))),red=rows.reduce((n,r)=>n+(r.checks.red||0),0),amber=rows.reduce((n,r)=>n+(r.checks.amber||0),0),unpriced=rows.filter(r=>r.unpriced).length,below=rows.filter(r=>(r.margin_pct??100)<50&&r.web_rrp_aud!=null).length;
$('#app').innerHTML=`<h2>DASHBOARD</h2><div class="kpis">${[['Products',rows.length],['Below target',below],['Unpriced',unpriced],['Red issues',red],['Amber issues',amber],['Resend',rows.filter(r=>r.resend_needed).length]].map(([n,v])=>`<div class="card"><small>${n}</small><h3>${v}</h3></div>`).join('')}</div><div class="toolbar"><button data-action="open-bom-check">BOM Check Review</button><input class="field" data-action="dashboard-search" placeholder="Search products" value="${esc(window.dashboardSearch||'')}"><div class="tabs">${[['all','All'],['assemblies','Assemblies'],['kits','Kits']].map(([key,label])=>`<button class="${filter===key?'active':''}" data-action="dashboard-filter" data-filter="${key}">${label}</button>`).join('')}</div></div><div class="scroll"><table><thead><tr><th>Product</th><th>Rev</th><th>Drawing / pack</th><th>Alignment</th><th>Landed USD</th><th>Web RRP AUD</th><th>Margin</th><th>Issues</th><th>Last issue / resend</th></tr></thead><tbody>${visible.map(r=>`<tr data-action="open-assembly" data-code="${esc(r.code)}"><td><div class="part-code">${imageMarkup(r)} <span><b>${esc(r.code)}</b><br>${esc(r.name||'')}</span></div></td><td>${esc(r.revision||'—')}</td><td>${r.type==='KIT'?'n/a':`${esc(r.drawing_rev||'—')} / ${esc(r.pack_rev||'—')}`}</td><td><span class="status-pill status-${r.status==='green'?'green':'red'}">${r.status==='cycle'?'CYCLE':r.status==='green'?'ALIGNED':'CHECK'}</span></td><td><button data-action="open-cost-flow-row" data-code="${esc(r.code)}" data-scope="${r.type==='KIT'?'kit':'assembly'}">${r.local_supply?'Local supply':fmt(r.landed_usd)}${r.type==='ASSEMBLY'&&r.gap_pct!=null?` · ${fmt(r.bom_rollup_usd)} BOM` :''}</button></td><td>${r.web_rrp_aud==null?'Not sold separately':fmt(r.web_rrp_aud)}</td><td>${r.local_supply?'N/A':r.web_rrp_aud==null?'—':fmt(r.margin_pct)+'%'}</td><td><span class="status-pill status-red">${r.checks.red} red</span> <span class="status-pill status-amber">${r.checks.amber} amber</span></td><td>${r.last_issue?`Rev ${esc(r.last_issue.revision||'—')} · ${r.resend_needed?'<b class="severity-red">RESEND</b>':'sent'}`:'Never issued'}</td></tr>`).join('')||'<tr><td colspan="9">No products match.</td></tr>'}</tbody></table></div>`}
async function costDashboardViewV4(){const kind=window.costDashboardKind||'part',destination=window.costDashboardDestination||'AU',groupBy=window.costDashboardGroup||'',below=!!window.costDashboardBelow,unpriced=!!window.costDashboardUnpriced,query=new URLSearchParams({kind,destination,group_by:groupBy,below_target:below?'1':'0',unpriced:unpriced?'1':'0'}),data=await api('cost-dashboard?'+query),rows=data.rows||[],sort=window.costDashboardSort||'code',dir=window.costDashboardDirection||1;rows.sort((a,b)=>((typeof a[sort]==='number'&&typeof b[sort]==='number')?a[sort]-b[sort]:String(a[sort]??'').localeCompare(String(b[sort]??'')))*dir);const labels=[...new Set(rows.flatMap(r=>r.contributions.map(c=>c.label)))],colors=['#2876b8','#48a16b','#ddaa3a','#8a6bc1','#d57b53','#4a9da0'];
const fields=[['po_value_usd','PO value USD'],['landed_usd','Total landed USD'],['landed_aud','Landed AUD'],['rrp_aud','Calc RRP AUD'],['web_rrp_aud','Web RRP AUD'],['retained_margin_pct','Margin %'],['tier1_margin_pct','Tier 1'],['tier2_margin_pct','Tier 2']];
let last='';const body=rows.map(r=>{const g=groupBy?(r[groupBy]||'Unassigned'):'';let group=g&&g!==last?`<tr><th colspan="13">${esc(g)}</th></tr>`:'';last=g;const total=r.contributions.reduce((n,c)=>n+Math.max(0,Number(c.usd)||0),0)||1,bar=r.contributions.map((c,i)=>Number(c.usd)>0?`<span title="${esc(c.label)} · USD ${fmt(c.usd)}" style="width:${Math.max(1,c.usd/total*100)}%;background:${colors[i%colors.length]}"></span>`:'').join(''),margin=x=>r.web_rrp_aud==null?'<span class="muted">Not sold separately</span>':fmt(x)+'%';return `${group}<tr data-action="open-cost-flow-row" data-code="${esc(r.code)}" data-scope="${kind}"><td>${imageMarkup(r,'cost-thumb')}</td><td>${esc(r.code)}</td><td>${esc(r.description)}</td>${kind==='assembly'?`<td>${fmt(r.china_price_usd)}${r.landed_label?' · BOM fallback':''}</td><td>${fmt(r.bom_rollup_usd)}</td><td>${fmt(r.your_figure_usd)}</td>`:''}${fields.map(([f])=>`<td>${f.includes('margin')?margin(r[f]):r[f]==null?'<span class="muted">—</span>':fmt(r[f])}</td>`).join('')}<td><div class="cost-dash-bar">${bar}</div></td></tr>`}).join('');
$('#app').innerHTML=`<h2>COST DASHBOARD</h2><div class="tabs">${[['part','Parts'],['assembly','Assemblies'],['kit','Kits']].map(([k,n])=>`<button class="${kind===k?'active':''}" data-action="cost-dashboard-kind" data-kind="${k}">${n}</button>`).join('')}</div><div class="toolbar"><label>Destination <select class="field" data-action="cost-dashboard-destination">${['AU','US','EU'].map(x=>`<option ${destination===x?'selected':''}>${x}</option>`).join('')}</select></label><label>Group by <select class="field" data-action="cost-dashboard-group"><option value="">None</option><option value="classification" ${groupBy==='classification'?'selected':''}>Classification</option><option value="supplier" ${groupBy==='supplier'?'selected':''}>Supplier</option></select></label><label><input type="checkbox" data-action="cost-dashboard-below" ${below?'checked':''}> Below target</label><label><input type="checkbox" data-action="cost-dashboard-unpriced" ${unpriced?'checked':''}> Unpriced</label></div><div class="contribution-legend">${labels.map((x,i)=>`<span style="--legend:${colors[i%colors.length]}">${esc(x)}</span>`).join('')}</div><div class="scroll"><table class="cost-dashboard-table"><thead><tr><th>Image</th>${[['code','Code'],['description','Description'],...fields].map(([f,n])=>`<th data-action="sort-cost-dashboard" data-sort="${f}">${n}</th>`).join('')}${kind==='assembly'?'<th>China price</th><th>BOM roll-up</th><th>Your figure</th>':''}<th>Contributions</th></tr></thead><tbody>${body||'<tr><td colspan="15" class="muted">No products match these filters.</td></tr>'}</tbody></table></div>`}
async function costFlowViewV4(){const scope=window.costScope||'part',destination=window.costFlowDestination||'AU',kind=scope==='part'?'part':scope==='kit'?'kit':'assembly',catalog=await api(`cost-dashboard?kind=${kind}&destination=${destination}`);window.costProducts=catalog.rows||[];const selected=window.costProducts.find(x=>x.code===window.costCode||x.g_number===window.costCode||x.part_number===window.costCode);let code=selected?.code||window.costProducts[0]?.code||'';window.costCode=code;
if(!code){$('#app').innerHTML=`<h2>COSTING</h2><p class="muted">No ${kind}s to cost. Import a workbook in DATA.</p>`;return}
const data=await api('cost-flow?'+new URLSearchParams({code,scope,destination})),result=data.result,blocks=data.flow,product=result.product||{},br=result.blocks||[],impact=window.costInputImpact||[];window.costInputImpact=[];window.costFlowBlocks=blocks;window.costFlowScope=result.calculated_scope||scope;window.costFlowDestination=destination;
 const search=window.costSearch||'',picker=window.costProducts.filter(x=>`${x.code} ${x.g_number||''} ${x.part_number||''} ${x.description}`.toLowerCase().includes(search.toLowerCase())).map(x=>`<button class="cost-product-v4 ${code===x.code?'active':''}" data-action="choose-cost-product" data-code="${esc(x.code)}">${imageMarkup(x)}<b>${esc(x.g_number||x.part_number||x.code)}</b><span>${esc(x.description)}</span></button>`).join('');
 const card=(b,i)=>{const r=br[i]||{},setting=costSettingForBlock(b,scope),field=costProductField(b,scope),value=setting?data.settings[setting]:field?product[field]:null,unit=setting?costUnit(setting):field?.endsWith('_cny')?'CNY':field?.endsWith('_usd')?'USD':field?.endsWith('_kg')?'kg':'',currency=r.currency_after||'USD',milestone=b.type==='checkpoint',fx=b.type==='fx',ov=r.override,shown=result.unpriced?'Unpriced':fmt(r.value_after),widget=setting?`<input class="field" type="number" step="0.01" data-action="cost-setting" data-setting="${esc(setting)}" value="${esc(value??'')}"><small>${esc(costUnit(setting))}</small>`:field?`<input class="field" type="number" step="0.01" data-action="cost-product-input" data-field="${field}" data-code="${esc(code)}" value="${esc(value??'')}"><small>${esc(unit)}</small>`:b.type==='fixed'?`<input class="field" type="number" step="0.01" data-action="cost-fixed-amount" data-index="${i}" value="${esc(b.params?.amount??0)}"> <small>${esc(b.params?.currency||'USD')}</small>`:fx?`×${fmt(r.fx_multiplier??data.fx?.[b.params?.from||'CNY'])}`:'';
 return `<article class="flow-card-v4 ${b.enabled?'':'disabled'} ${milestone?'milestone-card':''}" draggable="true" data-cost-block="${i}"><div class="flow-head-v4"><span class="flow-handle">⠿</span><strong>${esc(b.label||b.type)}</strong><label><input type="checkbox" data-action="cost-block-enabled" data-index="${i}" ${b.enabled?'checked':''}></label><button data-action="remove-cost-block" data-index="${i}">×</button></div><div class="flow-rate-v4">${widget}</div>${ov?`<div class="override-chip">Your figure ${fmt(ov.override_value)} · calculated ${fmt(ov.calculated_value)} <label><input type="checkbox" data-action="cost-use-calculated" data-checkpoint="${esc(ov.checkpoint)}" ${ov.use_calculated?'checked':''}> Use calculated</label></div>`:''}<div class="flow-value-v4 ${milestone?'milestone':''}">${fx?`${widget} → ${shown} USD`: `After: ${shown} ${esc(currency)}`}</div>${!fx&&!ov?`<p><span class="contribution-chip">+ ${fmt(r.contribution)} USD</span></p>`:''}</article>`};
const chain=blocks.map((b,i)=>`${i?`<div class="flow-connector"><button class="flow-plus" data-action="insert-cost-block" data-index="${i}">+</button></div>`:''}${card(b,i)}`).join('')+`<div class="flow-connector"><button class="flow-plus" data-action="insert-cost-block" data-index="${blocks.length}">+</button></div>`;
const palette=['exw','markup','fx','labour','packaging','tooling','freight_kg','pct_of','checkpoint','children','kit_labour','fixed','multiply'],paletteHtml=`<div class="block-palette hidden">${palette.map(t=>`<button data-action="choose-insert-block" data-type="${t}">${t.replaceAll('_',' ')}</button>`).join('')}</div>`;
const contributions=br.filter(r=>r.type!=='fx'&&!r.override&&Number(r.contribution)>0),total=contributions.reduce((n,r)=>n+Number(r.contribution),0)||1,colors=['#2876b8','#48a16b','#ddaa3a','#8a6bc1','#d57b53'],bars=contributions.map((r,i)=>`<span title="${esc(r.label)} · USD ${fmt(r.contribution)}" style="width:${Math.max(1,r.contribution/total*100)}%;background:${colors[i%colors.length]}"></span>`).join('');
const assemblySide=scope.startsWith('assembly')?`<p>China price <b>${result.china_price_usd==null?'—':fmt(result.china_price_usd)}</b></p><p>BOM roll-up <b>${result.no_bom?'No BOM':fmt(result.bom_rollup_usd??result.landed_usd)}</b>${result.fallback_from_bom?' (fallback)':''}</p><p>Your figure <b>${fmt(result.reference_landed_usd)}</b></p><p>Gap vs your figure <b>${fmt(result.gap_usd)} USD (${fmt(result.gap_pct)}%)</b></p>`:'';
const notes=product.cost_notes?`<div class="card"><h3>Master comments</h3><p>${esc(product.cost_notes)}</p></div>`:'';
$('#app').innerHTML=`<h2>COSTING</h2><div class="cost-flow-top"><div class="card cost-picker"><div class="tabs">${[['part','Part'],['kit','Kit'],['assembly','Assembly'],['assembly_bom','Assembly (BOM roll-up)']].map(([k,n])=>`<button class="${scope===k?'active':''}" data-action="cost-scope" data-scope="${k}">${n}</button>`).join('')}</div><div class="toolbar"><input id="cost-product-search" class="field" placeholder="Search products…" value="${esc(search)}"><span class="tabs">${['AU','US','EU'].map(x=>`<button class="${destination===x?'active':''}" data-action="cost-destination-select" data-destination="${x}">${x}</button>`).join('')}</span></div><div class="cost-picker-strip">${picker||'<span class="muted">No matching products.</span>'}</div></div><div class="card">${imageMarkup({code,has_image:product.has_image},'cost-thumb')}<h3>${esc(code)}</h3><p>${esc(product.description||product.name||'')}</p><span class="pill">${esc(scope)}</span></div></div><div class="cost-flow-layout"><section><div class="cost-flow-chain">${chain}</div>${paletteHtml}<div class="toolbar"><button class="primary" data-action="save-cost-flow">Save and recompute</button></div></section><aside class="cost-side"><div class="card"><h3>Contributions · USD</h3><div class="contribution-bar">${bars}</div>${contributions.map((r,i)=>`<p><span class="pill" style="border-left:8px solid ${colors[i%colors.length]}">${esc(r.label)}</span> ${fmt(r.contribution)} USD</p>`).join('')}</div><div class="card"><h3>Sell side</h3><p>Landed USD <b>${fmt(result.landed_usd)}</b></p><p>Landed AUD <b>${fmt(result.landed_aud)}</b></p><p>RRP <b>${fmt(result.rrp_aud)} AUD</b></p>${result.web_rrp_aud==null?'<p class="muted">Not sold separately</p>':`<p>Web RRP ${fmt(result.web_rrp_aud)} AUD</p><span class="margin-chip ${result.web?.below_target?'below':''}">Margin ${fmt(result.web?.margin_pct)}%</span><span class="margin-chip ${result.tier1?.below_target?'below':''}">Tier 1 ${fmt(result.tier1?.margin_pct)}%</span><span class="margin-chip ${result.tier2?.below_target?'below':''}">Tier 2 ${fmt(result.tier2?.margin_pct)}%</span>`}${assemblySide}${scope==='kit'?`<p>Kit reference ${fmt(result.kit_reference_landed_usd)} USD · labour delta ${fmt(result.kit_labour_delta_usd)} USD</p>`:''}${result.unpriced?`<p class="alert">${esc(result.missing_reason||'Unpriced')}</p>`:''}</div>${impact.length?`<div class="card"><h3>Where-used landed impact</h3>${impact.map(row=>`<p>${esc(row.code)} · qty ${fmt(row.quantity)} · USD ${fmt(row.previous_landed_usd)} → ${fmt(row.landed_usd)} · Δ ${fmt(row.delta_usd)}</p>`).join('')}</div>`:''}${notes}</aside></div>`}
async function dashboardViewV5(){const destination=window.dashboardDestination||'AU',[d,partData]=await Promise.all([api('dashboard?destination='+destination),api('cost-dashboard?kind=part')]),rows=d.assemblies||[],filter=window.dashboardFilter||'all',query=(window.dashboardSearch||'').toLowerCase(),attention=!!window.dashboardNeedsAttention,below=r=>r.web_rrp_aud!=null&&(r.margin_pct??100)<50,needs=r=>r.resend_needed||r.unpriced||r.checks.red||r.checks.amber||below(r),kpi=window.dashboardKpiFilter||'',visible=rows.filter(r=>(filter==='all'||r.type.toLowerCase()===(filter==='kits'?'kit':'assembly'))&&(`${r.code} ${r.name}`.toLowerCase().includes(query))&&(!attention||needs(r))&&(!kpi||(kpi==='below'&&below(r))||(kpi==='unpriced'&&r.unpriced)||(kpi==='issues'&&(r.checks.red||r.checks.amber))||(kpi==='resend'&&r.resend_needed))),red=rows.reduce((n,r)=>n+(r.checks.red||0),0),amber=rows.reduce((n,r)=>n+(r.checks.amber||0),0),unpriced=rows.filter(r=>r.unpriced).length,belowCount=rows.filter(below).length,resend=rows.filter(r=>r.resend_needed).length,pricedParts=(partData.rows||[]).filter(r=>!r.unpriced).length;
const cards=[['Products',rows.length,'all'],['Parts priced',`${pricedParts}/${(partData.rows||[]).length}`,'parts'],['Below target',belowCount,'below'],['Unpriced',unpriced,'unpriced'],['BOM Check',`${red} red · ${amber} amber`,'issues'],['Resend needed',resend,'resend']];
$('#app').innerHTML=`<h2>DASHBOARD</h2><div class="kpis">${cards.map(([label,value,key])=>`<button class="card dashboard-kpi ${kpi===key?'active':''}" data-action="dashboard-kpi-filter" data-filter="${key}"><small>${label}</small><h3>${value}</h3></button>`).join('')}</div><div class="toolbar"><button data-action="open-bom-check">BOM Check Review</button><input class="field" data-action="dashboard-search" placeholder="Search products" value="${esc(window.dashboardSearch||'')}"><div class="tabs">${[['all','All'],['assemblies','Assemblies'],['kits','Kits']].map(([key,label])=>`<button class="${filter===key?'active':''}" data-action="dashboard-filter" data-filter="${key}">${label}</button>`).join('')}</div><label><input type="checkbox" data-action="dashboard-attention" ${attention?'checked':''}> Needs attention</label><label>Destination <select class="field" data-action="dashboard-destination">${['AU','US','EU'].map(code=>`<option ${code===destination?'selected':''}>${code}</option>`).join('')}</select></label></div><div class="scroll"><table><thead><tr><th>Product</th><th>BOM rev</th><th>DWG / pack rev</th><th>Alignment</th><th>Landed USD</th><th>Landed AUD</th><th>Web RRP AUD</th><th>Margin</th><th>Gap vs figure</th><th>Issues</th><th>Last sent / resend</th></tr></thead><tbody>${visible.map(r=>`<tr data-action="open-assembly" data-code="${esc(r.code)}"><td><div class="part-code">${imageMarkup(r)} <span><b>${esc(r.code)}</b><br>${esc(r.name||'')}</span></div></td><td>${esc(r.revision||'—')}</td><td>${r.type==='KIT'?'n/a':`${esc(r.drawing_rev||'—')} / ${esc(r.pack_rev||'—')}`}</td><td><span class="status-pill ${r.status==='green'?'status-green':'status-red'}">${r.status==='cycle'?'CYCLE':r.status==='green'?'ALIGNED':'CHECK'}</span></td><td><button data-action="open-cost-flow-row" data-code="${esc(r.code)}" data-scope="${r.type==='KIT'?'kit':'assembly'}">${r.landed_usd==null?'Unpriced':fmt(r.landed_usd)}</button>${r.type==='ASSEMBLY'&&r.gap_pct!=null?`<small> · BOM ${fmt(r.bom_rollup_usd)}</small>`:''}</td><td>${r.landed_aud==null?'—':fmt(r.landed_aud)}</td><td>${r.web_rrp_aud==null?'<span class="muted">Not sold separately</span>':fmt(r.web_rrp_aud)}</td><td>${r.web_rrp_aud==null?'—':`<span class="margin-chip ${below(r)?'below':''}">${fmt(r.margin_pct)}%</span>`}</td><td>${r.gap_pct==null?'—':fmt(r.gap_pct)+'%'}</td><td><span class="status-pill status-red">${r.checks.red||0} red</span> <span class="status-pill status-amber">${r.checks.amber||0} amber</span></td><td>${r.last_issue?`${esc(r.last_issue.ts||'')} · ${r.resend_needed?'<b class="severity-red">RESEND</b>':'sent'}`:'Never issued'}</td></tr>`).join('')||'<tr><td colspan="11" class="muted">No products match.</td></tr>'}</tbody></table></div>`}
dashboardView=dashboardViewV5;costDashboardView=costDashboardViewV4;costingView=costFlowViewV4;
async function costDashboardViewV5(){const kind=window.costDashboardKind||'part',destination=window.costDashboardDestination||'AU',groupBy=window.costDashboardGroup||'',below=!!window.costDashboardBelow,unpriced=!!window.costDashboardUnpriced,query=new URLSearchParams({kind,destination,group_by:groupBy,below_target:below?'1':'0',unpriced:unpriced?'1':'0'}),data=await api('cost-dashboard?'+query),rows=data.rows||[],sort=window.costDashboardSort||'code',dir=window.costDashboardDirection||1,fields=[['po_value_usd','PO value USD'],['landed_usd','Total landed USD'],['landed_aud','Landed AUD'],['rrp_aud','Calc RRP AUD'],['web_rrp_aud','Web RRP AUD (catalogue)'],['sheet_web_rrp_aud','Sheet RRP AUD'],['retained_margin_pct','Margin %'],['tier1_margin_pct','Tier 1'],['tier2_margin_pct','Tier 2']];rows.sort((a,b)=>((typeof a[sort]==='number'&&typeof b[sort]==='number')?a[sort]-b[sort]:String(a[sort]??'').localeCompare(String(b[sort]??'')))*dir);const labels=[...new Set(rows.flatMap(row=>row.contributions.map(item=>item.label)))],colors=['#2876b8','#48a16b','#ddaa3a','#8a6bc1','#d57b53','#4a9da0'],columns=3+fields.length+(kind==='assembly'?3:0)+1;let last='';const body=rows.map(row=>{const group=groupBy?(row[groupBy]||'Unassigned'):'';let groupRow=group&&group!==last?`<tr><th colspan="${columns}">${esc(group)}</th></tr>`:'';last=group;const total=row.contributions.reduce((sum,item)=>sum+Math.max(0,Number(item.usd)||0),0)||1,bar=row.contributions.map((item,index)=>Number(item.usd)>0?`<span title="${esc(item.label)} · USD ${fmt(item.usd)}" style="width:${Math.max(1,item.usd/total*100)}%;background:${colors[index%colors.length]}"></span>`:'').join(''),money=value=>value==null?'<span class="muted">—</span>':fmt(value),margin=value=>row.web_rrp_aud==null?'<span class="muted">Not sold separately</span>':value==null?'—':fmt(value)+'%';return `${groupRow}<tr data-action="open-cost-flow-row" data-code="${esc(row.code)}" data-scope="${kind}"><td>${imageMarkup(row,'cost-thumb')}</td><td>${esc(row.code)}</td><td>${esc(row.description)}${row.catalogue_price_differs?'<br><span class="status-pill status-amber">catalogue price differs from sheet</span>':''}</td>${kind==='assembly'?`<td>${money(row.china_price_usd)}</td><td>${row.bom_rollup_unpriced?'<span class="muted">No BOM</span>':money(row.bom_rollup_usd)}</td><td>${money(row.your_figure_usd)}</td>`:''}${fields.map(([field])=>`<td>${field.includes('margin')?margin(row[field]):field==='web_rrp_aud'&&row[field]==null?'<span class="muted">Not sold separately</span>':money(row[field])}</td>`).join('')}<td><div class="cost-dash-bar">${bar}</div></td></tr>`}).join('');$('#app').innerHTML=`<h2>COST DASHBOARD</h2><div class="tabs">${[['part','Parts'],['assembly','Assemblies'],['kit','Kits']].map(([key,label])=>`<button class="${kind===key?'active':''}" data-action="cost-dashboard-kind" data-kind="${key}">${label}</button>`).join('')}</div><div class="toolbar"><label>Destination <select class="field" data-action="cost-dashboard-destination">${['AU','US','EU'].map(value=>`<option ${destination===value?'selected':''}>${value}</option>`).join('')}</select></label><label>Group by <select class="field" data-action="cost-dashboard-group"><option value="">None</option><option value="classification" ${groupBy==='classification'?'selected':''}>Classification</option><option value="supplier" ${groupBy==='supplier'?'selected':''}>Supplier</option></select></label><label><input type="checkbox" data-action="cost-dashboard-below" ${below?'checked':''}> Below target</label><label><input type="checkbox" data-action="cost-dashboard-unpriced" ${unpriced?'checked':''}> Unpriced</label></div><div class="contribution-legend">${labels.map((label,index)=>`<span style="--legend:${colors[index%colors.length]}">${esc(label)}</span>`).join('')}</div><div class="scroll"><table class="cost-dashboard-table"><thead><tr><th>Image</th>${kind==='assembly'?'<th>Code</th><th>Description</th><th>China price</th><th>BOM roll-up</th><th>Your figure</th>':''}${fields.map(([field,label])=>`<th data-action="sort-cost-dashboard" data-sort="${field}">${label}</th>`).join('')}${kind==='part'||kind==='kit'?'<th data-action="sort-cost-dashboard" data-sort="code">Code</th><th>Description</th>':''}<th>Contributions</th></tr></thead><tbody>${body||`<tr><td colspan="${columns}" class="muted">No products match these filters.</td></tr>`}</tbody></table></div>`}
costDashboardView=costDashboardViewV5;
const costDashboardViewLayoutBase=costDashboardView;
costDashboardView=async function(){await costDashboardViewLayoutBase();const kind=window.costDashboardKind||'part',row=document.querySelector('.cost-dashboard-table thead tr');if(!row)return;if(kind!=='assembly'&&row.cells.length>=11){row.insertBefore(row.cells[9],row.cells[1]);row.insertBefore(row.cells[10],row.cells[2])}const sortable={'Code':'code','Description':'description','China price':'china_price_usd','BOM roll-up':'bom_rollup_usd','Your figure':'your_figure_usd','PO value USD':'po_value_usd','Total landed USD':'landed_usd','Landed AUD':'landed_aud','Calc RRP AUD':'rrp_aud','Web RRP AUD':'web_rrp_aud','Margin %':'retained_margin_pct','Tier 1':'tier1_margin_pct','Tier 2':'tier2_margin_pct'};row.querySelectorAll('th').forEach(cell=>{const field=sortable[cell.textContent.trim()];if(field){cell.dataset.action='sort-cost-dashboard';cell.dataset.sort=field}})};
const costFlowV4Base=costingView;costingView=async function(){await costFlowV4Base();if(!window.costFlowBlocks)return;const data=await api('costing'),rates=Object.fromEntries((data.fx_usd||[]).map(row=>[row.currency,row.usd_per_unit]));window.costFlowFx=rates;document.querySelectorAll('.flow-card-v4[data-cost-block]').forEach(card=>{const block=window.costFlowBlocks[Number(card.dataset.costBlock)];if(block?.type!=='fx')return;const currency=block.params?.from||'CNY';card.querySelector('.flow-rate-v4').innerHTML=`<input class="field" type="number" step="0.0001" data-action="cost-flow-fx" data-currency="${esc(currency)}" value="${esc(rates[currency]??'')}"><small>USD per ${esc(currency)}</small>`})};
const costFlowOriginFxBase=costingView;costingView=async function(){await costFlowOriginFxBase();if(!window.costFlowBlocks)return;const product=window.costProducts?.find(row=>row.code===window.costCode)||{},origin=String(product.origin||'CN').toUpperCase(),currency=origin==='CN'?'CNY':String(product.origin_currency||'').toUpperCase();document.querySelectorAll('.flow-card-v4[data-cost-block]').forEach(card=>{const block=window.costFlowBlocks[Number(card.dataset.costBlock)];if(block?.type!=='fx')return;const host=card.querySelector('.flow-rate-v4');if(!currency){host.innerHTML='<small class="muted">Set origin currency to edit FX.</small>';return}host.innerHTML=`<input class="field" type="number" step="0.0001" data-action="cost-flow-fx" data-currency="${esc(currency)}" value="${esc(window.costFlowFx?.[currency]??'')}"><small>USD per ${esc(currency)}</small>`})};
document.addEventListener('change',event=>{const el=event.target.closest('[data-action="cost-flow-fx"]');if(!el)return;event.stopImmediatePropagation();api('fx-usd',json('POST',{currency:el.dataset.currency,usd_per_unit:el.value})).then(costingView).catch(error)},true);
function renderCostProductList(){const host=$('#cost-product-list');if(host)host.innerHTML=''}
async function partsViewV4(){const [data,costs]=await Promise.all([api('parts?q='+encodeURIComponent(window.partSearch||'')),api('cost-dashboard?kind=part')]),costByCode=new Map(costs.rows.map(r=>[r.code,r])),rows=data.parts.filter(p=>!/^ASM-|^KIT-/i.test(p.key)).map(p=>({...p,...(costByCode.get(p.key)||{})})),sort=window.partSort||'part_number',dir=window.partSortDirection||1;rows.sort((a,b)=>((typeof a[sort]==='number'&&typeof b[sort]==='number')?a[sort]-b[sort]:String(a[sort]??'').localeCompare(String(b[sort]??'')))*dir);const showMaterial=rows.some(p=>p.material),showCurrency=rows.some(p=>p.currency);
$('#app').innerHTML=`<h2>PARTS</h2><div class="toolbar"><input class="field" data-action="part-search" placeholder="Search parts…" value="${esc(window.partSearch||'')}"><span class="muted">${rows.length} parts</span></div><div class="scroll"><table><thead><tr><th>Image</th>${[['part_number','Part number'],['g_number','G-number'],['description','Description'],['supplier','Supplier'],['exw_cny','EXW CNY'],['landed_usd','Total landed USD'],['rrp_usd','RRP USD'],['web_rrp_aud','Web RRP AUD'],['retained_margin_pct','Margin %'],['used_in_count','Used-in count']].map(([f,n])=>`<th data-action="sort-parts" data-sort="${f}">${n}</th>`).join('')}${showMaterial?'<th>Material</th>':''}${showCurrency?'<th>Currency</th>':''}</tr></thead><tbody>${rows.map(p=>`<tr data-action="open-cost-flow-row" data-code="${esc(p.code||p.key)}" data-scope="part"><td>${imageMarkup({...p,code:p.key,image_code:p.key})}</td><td>${esc(p.part_number||p.key)}</td><td>${esc(p.g_number||'')}</td><td>${esc(p.description||'')}</td><td>${esc(p.supplier||'')}</td><td>${fmt(p.exw_cny)}</td><td>${fmt(p.landed_usd)}</td><td>${fmt(p.rrp_usd)}</td><td>${p.web_rrp_aud==null?'<span class="muted">Not sold separately</span>':fmt(p.retained_margin_pct)+'%'}</td><td>${p.used_in_count||0}</td>${showMaterial?`<td>${esc(p.material||'')}</td>`:''}${showCurrency?`<td>${esc(p.currency||'')}</td>`:''}</tr>`).join('')}</tbody></table></div>`}
async function assembliesViewV4(){const d=await api('assemblies'),filter=window.assemblyListFilter||'all',query=(window.assemblyListSearch||'').toLowerCase(),rows=(d.assemblies||[]).filter(a=>(filter==='all'||a.type.toLowerCase()===(filter==='kits'?'kit':'assembly'))&&(`${a.code} ${a.name}`.toLowerCase().includes(query))),kind=filter==='kits'?'kit':'assembly',cost=await api(`cost-dashboard?kind=${kind}`),map=new Map(cost.rows.map(r=>[r.code,r])),sort=window.assemblySort||'code',dir=window.assemblySortDirection||1;rows.sort((a,b)=>((Number(map.get(a.code)?.[sort])||0)-(Number(map.get(b.code)?.[sort])||0))*dir||a.code.localeCompare(b.code));
$('#app').innerHTML=`<h2>ASSEMBLIES</h2><div class="toolbar"><div class="tabs">${[['all','All'],['assemblies','Assemblies'],['kits','Kits']].map(([k,n])=>`<button class="${filter===k?'active':''}" data-action="assembly-list-filter" data-filter="${k}">${n}</button>`).join('')}</div><input class="field" data-action="assembly-list-search" value="${esc(window.assemblyListSearch||'')}" placeholder="Search assemblies and kits"></div><div class="scroll"><table><thead><tr><th>Product</th><th>Revision</th><th>Lines</th><th data-action="sort-assemblies" data-sort="landed_usd">Landed USD</th><th data-action="sort-assemblies" data-sort="retained_margin_pct">Margin %</th><th data-action="sort-assemblies" data-sort="issue_count">Issues</th><th>China price / BOM</th></tr></thead><tbody>${rows.map(a=>{const c=map.get(a.code)||{};return `<tr><td><div class="part-code">${imageMarkup({...a,code:a.code,image_code:a.code})}<button data-action="open-assembly" data-code="${esc(a.code)}"><b>${esc(a.code)}</b></button></div><span>${esc(a.name||'')}</span></td><td>${esc(a.revision||'—')}</td><td>${a.line_count||0}</td><td>${c.unpriced&&!(c.landed_usd>0)?'<span class="muted">No BOM</span>':fmt(c.landed_usd)}</td><td>${c.web_rrp_aud==null?'<span class="muted">Not sold separately</span>':fmt(c.retained_margin_pct)+'%'}</td><td><span class="status-pill status-red">${c.issue_count||0}</span></td><td>${fmt(c.china_price_usd)} / ${c.bom_rollup_unpriced?'No BOM':fmt(c.bom_rollup_usd)}</td></tr>`}).join('')}</tbody></table></div>`}
async function orderViewV4(){const d=await api('assemblies'),filter=window.orderFilter||'all',search=(window.asmFilter||'').toLowerCase(),rows=d.assemblies.filter(a=>a.active&&(filter==='all'||a.type.toLowerCase()===(filter==='kits'?'kit':'assembly'))&&(`${a.code} ${a.name}`.toLowerCase().includes(search))),destination='AU',productCards=rows.map(a=>`<article class="order-card ${order[a.code]?'selected':''}">${order[a.code]?`<span class="qty-badge">${order[a.code]}</span>`:''}${imageMarkup({...a,code:a.code,image_code:a.code},'order-photo')}<div class="order-code">${esc(a.code)}</div><div class="order-name">${esc(a.name||'')}</div><div class="muted">${esc(a.revision||'No revision')} · ${esc(a.drawing_ref||'')}</div><div class="qty"><button data-action="adjust-qty" data-code="${esc(a.code)}" data-delta="-1">−</button><input class="field sm" data-action="set-qty" data-code="${esc(a.code)}" type="number" min="0" value="${order[a.code]||0}"><button data-action="adjust-qty" data-code="${esc(a.code)}" data-delta="1">+</button></div></article>`).join('');
$('#app').innerHTML=`<h2>ORDER</h2><div class="toolbar"><input class="field" data-action="order-search" placeholder="Search…" value="${esc(window.asmFilter||'')}"><div class="tabs">${[['all','All'],['assemblies','Assemblies'],['kits','Kits']].map(([k,n])=>`<button class="${filter===k?'active':''}" data-action="order-filter" data-filter="${k}">${n}</button>`).join('')}</div><label>Reference <input id="order-ref" class="field" value="${esc(window.orderRef||'Order')}"></label><label>Recipient <input id="order-recipient" class="field" value="${esc(window.recipient||'China')}"></label><label>Overage % <input id="overage" class="field sm" type="number" value="${esc(window.overage||0)}"></label></div><div class="order-layout"><div class="order-products">${productCards||'<p class="muted">No products found.</p>'}</div><aside class="card order-basket"><h3>Order basket</h3><ul>${Object.entries(order).map(([code,qty])=>`<li>${esc(code)} × ${qty}</li>`).join('')||'<li class="muted">Choose products to begin.</li>'}</ul><div id="basket-summary">Calculating…</div><div class="toolbar"><button data-action="save-order">Save</button><button data-action="load-order">Load</button><button data-action="export-order">Export Excel</button><button class="primary" data-action="download-pack">Download Order Pack</button></div></aside></div><div id="combined" class="card"><h3>Combined BOM</h3><p class="muted">Loading…</p></div>`;
await combinedViewV4();if(Object.keys(order).length){const query=new URLSearchParams({order:JSON.stringify(order),destination}),cost=await api('costing/order?'+query),summary=$('#basket-summary');if(summary)summary.innerHTML=`<p>${Object.values(order).reduce((n,x)=>n+Number(x),0)} units · ${window.combinedLineCount||0} BOM lines</p><p>Estimated landed: <b>USD ${fmt(cost.total_landed_usd)} · AUD ${fmt(cost.total_landed_aud)}</b></p>${cost.missing?.length?`<p class="muted">${cost.missing.length} missing cost inputs</p>`:''}`}}
async function combinedViewV4(){const host=$('#combined');if(!host)return;if(!Object.keys(order).length){host.innerHTML='<h3>Combined BOM</h3><p class="muted">Set quantities above to build an order.</p>';window.combinedLineCount=0;return}const d=await api('order/combined',json('POST',{order,overage:Number(window.overage||0)}));window.combinedLineCount=d.lines?.length||0;host.innerHTML=`<h3>Combined BOM · ${window.combinedLineCount} lines</h3><div class="scroll"><table><thead><tr><th>Section</th><th>Part Number</th><th>G-Number</th><th>Description</th><th>Material</th><th>Supplier</th><th>Total Qty</th><th>Used in</th><th>Ext cost AUD</th></tr></thead><tbody>${(d.lines||[]).map(x=>`<tr><td>${esc(x.section||'')}</td><td>${esc(x.part_number||x.part_number_raw||'')}</td><td>${esc(x.g_number||'')}</td><td>${esc(x.description||'')}</td><td>${esc(x.material||'')}</td><td>${esc(x.supplier||'')}</td><td>${x.qty}</td><td>${esc(x.used||'')}</td><td>${fmt(x.ext_cost)}</td></tr>`).join('')}</tbody></table></div>`}
async function bomCheckReviewV4(){const showInfo=!!window.reviewShowInfo,showAccepted=!!window.showAccepted,params=showAccepted?'?show_accepted=1':'',data=await api('bom-check'+params),all=data.findings||[],filtered=all.filter(f=>showInfo||f.severity!=='info'),type=window.checkType||'',code=window.checkCode||'',severity=window.checkSeverity||'',byType={};for(const f of filtered)byType[f.check]=(byType[f.check]||[]).concat(f);const pool=filtered.filter(f=>(!type||f.check===type)&&(!code||f.code===code)&&(!severity||f.severity===severity)),key=f=>`${f.code}|${f.item}|${f.check}|${f.message}`,done=new Set(JSON.parse(localStorage.getItem('reviewed-findings')||'[]')),current=pool[window.reviewIndex||0];window.reviewFindings=pool;window.reviewIndex=Math.min(window.reviewIndex||0,Math.max(0,pool.length-1));const grouped=Object.entries(byType).sort((a,b)=>a[0].localeCompare(b[0])).map(([t,fs])=>`<span class="review-group"><button class="${type===t?'active':''}" data-action="review-type" data-type="${esc(t)}">${esc(t.replaceAll('_',' '))} ${fs.length}</button><button data-action="accept-review-group" data-type="${esc(t)}" data-count="${fs.length}" title="Accept all in group">Accept all</button></span>`).join(''),progress=pool.filter(f=>done.has(key(f))).length;
if(!current){$('#app').innerHTML=`<h2>BOM Check · Review</h2><div class="toolbar"><label><input type="checkbox" data-action="review-show-info" ${showInfo?'checked':''}> Show info (${all.filter(f=>f.severity==='info').length})</label><label><input type="checkbox" data-action="review-show-accepted" ${showAccepted?'checked':''}> Show accepted</label><button data-action="review-all-clear">All clear</button></div><div class="review-groups">${grouped}</div><div class="card"><h3>All clear</h3><p>No findings match this filter.</p></div>`;return}
let editor='';if(current.line_id){const a=await api('assembly/'+encodeURIComponent(current.code)),line=a.bom.find(x=>Number(x.id)===Number(current.line_id));if(line)editor=`<div class="grid">${[['item','Item'],['qty','Qty'],['part_number_raw','Part number'],['description','Description'],['material','Material'],['section','Section']].map(([f,l])=>`<label>${l}<input class="field" data-review-field="${f}" data-table="bom_lines" data-rowid="${line.id}" value="${esc(line[f]??'')}"></label>`).join('')}</div>`}else if(current.part_key&&['missing_supplier','missing_register_number','missing_g_number'].includes(current.check)){const p=await api('part/'+encodeURIComponent(current.part_key)),field=current.check==='missing_supplier'?'supplier':'g_number';editor=`<label>${field==='supplier'?'Supplier':'G-number'} <input class="field" data-review-field="${field}" data-table="parts" data-rowid="${esc(current.part_key)}" value="${esc(p.part[field]||'')}"></label>`}
let fix='';if(current.check==='drawing_revision_mismatch')fix=`<button class="primary" data-action="review-set-revision" data-code="${esc(current.code)}" data-revision="${esc(current.drawing_revision||'')}">Set BOM rev to ${esc(current.drawing_revision||'?')} (from drawing)</button>`;else if(current.check==='missing_price')fix=`<button data-action="review-open-costing" data-code="${esc(current.part_key||'')}" data-scope="part">Open costing</button>`;else if(current.check==='empty_line')fix=`<button class="primary" data-action="review-delete-empty" data-line-id="${current.line_id}">Delete line</button>`;else if(current.check==='no_bom_lines')fix=`<button data-action="open-assembly" data-code="${esc(current.code)}">Open assembly</button>`;else if(!editor)fix=`<button data-action="finding-navigation" data-code="${esc(current.code)}" data-item="${esc(current.item)}" data-line-id="${current.line_id||''}" data-part-key="${esc(current.part_key||'')}">Open finding</button>`;
$('#app').innerHTML=`<h2>BOM Check · Review</h2><div class="toolbar"><label>Assembly <select class="field" data-action="review-filter-code"><option value="">All</option>${[...new Set(filtered.map(f=>f.code))].map(c=>`<option ${code===c?'selected':''}>${esc(c)}</option>`).join('')}</select></label><label>Severity <select class="field" data-action="review-filter-severity"><option value="">All</option>${['red','amber','info'].map(s=>`<option ${severity===s?'selected':''}>${s}</option>`).join('')}</select></label><label><input type="checkbox" data-action="review-show-info" ${showInfo?'checked':''}> Show info (${all.filter(f=>f.severity==='info').length})</label><label><input type="checkbox" data-action="review-show-accepted" ${showAccepted?'checked':''}> Show accepted</label><span>${progress}/${pool.length} reviewed</span></div><div class="review-progress"><span style="width:${pool.length?progress/pool.length*100:100}%"></span></div><div class="review-groups">${grouped}</div><div class="card"><div class="toolbar"><span class="status-pill status-${current.severity}">${esc(current.severity)}</span><b>${esc(current.code)} · ${esc(current.item||'Assembly')}</b><span>${window.reviewIndex+1} of ${pool.length}</span></div><h3>${esc(current.check.replaceAll('_',' '))}</h3><p>${esc(current.message)}</p>${editor}${fix}<div class="toolbar"><button data-action="review-prev">Previous</button><button data-action="review-skip">Skip</button>${current.ignored?'<span>Accepted</span>':`<button data-action="accept-finding" data-code="${esc(current.code)}" data-item="${esc(current.item)}" data-check="${esc(current.check)}" data-message="${esc(current.message)}">Accept</button>`}<button class="primary" data-action="review-fix-next">Fix &amp; Next</button><button data-action="review-next">Next</button></div></div>`}
partsView=partsViewV4;assemblyView=assembliesViewV4;orderView=orderViewV4;bomCheckView=bomCheckReviewV4;
const partsViewBaseV4=partsView;
partsView=async function(){await partsViewBaseV4();const data=await api('parts?q='+encodeURIComponent(window.partSearch||'')),parts=new Map((data.parts||[]).map(part=>[part.key,part]));document.querySelectorAll('#app tbody tr[data-code]').forEach(row=>{const part=parts.get(row.dataset.code),issues=part?.description_conflicts||[];if(!issues.length)return;const cell=row.querySelector('td:nth-child(4)');if(!cell)return;const badge=document.createElement('span');badge.className='status-pill status-amber';badge.textContent=`Description conflict: ${issues.join(' · ')}`;cell.appendChild(document.createElement('br'));cell.appendChild(badge)})};
async function assembliesViewV5(){const filter=window.assemblyListFilter||'all',query=(window.assemblyListSearch||'').toLowerCase(),[d,assemblyData,kitData]=await Promise.all([api('assemblies'),api('cost-dashboard?kind=assembly'),api('cost-dashboard?kind=kit')]),costs=new Map([...(filter==='kits'?kitData.rows:filter==='assemblies'?assemblyData.rows:[...assemblyData.rows,...kitData.rows])].map(row=>[row.code,row])),rows=(d.assemblies||[]).filter(row=>(filter==='all'||(filter==='kits'?row.type==='KIT':row.type!=='KIT'))&&`${row.code} ${row.name||''}`.toLowerCase().includes(query)),sort=window.assemblySort||'code',direction=window.assemblySortDirection||1;if(sort!=='code')rows.sort((a,b)=>{const left=costs.get(a.code)?.[sort]??0,right=costs.get(b.code)?.[sort]??0;return (typeof left==='string'?left.localeCompare(right):left-right)*direction});$('#app').innerHTML=`<h2>ASSEMBLIES</h2><div class="toolbar"><div class="tabs">${[['all','All'],['assemblies','Assemblies'],['kits','Kits']].map(([key,label])=>`<button class="${filter===key?'active':''}" data-action="assembly-list-filter" data-filter="${key}">${label}</button>`).join('')}</div><input class="field" data-action="assembly-list-search" value="${esc(window.assemblyListSearch||'')}" placeholder="Search assemblies and kits"></div><div class="scroll"><table><thead><tr><th>Product</th><th>Revision</th><th>Lines</th><th><button data-action="sort-assemblies" data-sort="landed_usd">Landed USD</button></th><th><button data-action="sort-assemblies" data-sort="retained_margin_pct">Margin %</button></th><th><button data-action="sort-assemblies" data-sort="issue_count">Issues</button></th><th>China price / BOM roll-up</th></tr></thead><tbody>${rows.map(a=>{const c=costs.get(a.code)||{},kit=a.type==='KIT';return `<tr><td><div class="part-code">${imageMarkup({...a,code:a.code,image_code:a.code})}<button data-action="open-assembly" data-code="${esc(a.code)}"><b>${esc(a.code)}</b></button></div><span>${esc(a.name||'')}</span></td><td>${esc(a.revision||'—')}</td><td>${a.line_count||0}</td><td>${c.unpriced&&!(c.landed_usd>0)?'<span class="muted">No BOM</span>':c.landed_usd==null?'—':fmt(c.landed_usd)}</td><td>${c.web_rrp_aud==null?'<span class="muted">Not sold separately</span>':fmt(c.retained_margin_pct)+'%'}</td><td><span class="status-pill status-red">${c.issue_red||0} red</span> <span class="status-pill status-amber">${c.issue_amber||0} amber</span></td><td>${kit?'<span class="muted">—</span>':`${c.china_price_usd==null?'—':fmt(c.china_price_usd)} / ${c.bom_rollup_unpriced?'No BOM':c.bom_rollup_usd==null?'—':fmt(c.bom_rollup_usd)}`}</td></tr>`}).join('')||'<tr><td colspan="7" class="muted">No assemblies or kits match.</td></tr>'}</tbody></table></div>`}
assemblyView=assembliesViewV5;
const costDashboardLocalBase=costDashboardView;costDashboardView=async function(){await costDashboardLocalBase();const kind=window.costDashboardKind||'part',destination=window.costDashboardDestination||'AU',data=await api(`cost-dashboard?kind=${kind}&destination=${destination}`),base=kind==='assembly'?6:3;for(const item of data.rows||[]){const row=[...document.querySelectorAll('.cost-dashboard-table tbody tr[data-code]')].find(x=>x.dataset.code===item.code);if(!row)continue;if(item.local_supply){for(const index of [base+1,base+2])if(row.cells[index])row.cells[index].textContent='Local supply';for(const index of [base+5,base+6,base+7])if(row.cells[index])row.cells[index].textContent='N/A';continue}if(kind==='assembly'){if(row.cells[4])row.cells[4].textContent=item.bom_rollup_no_bom?'No BOM':item.bom_rollup_unpriced?'Unpriced':item.bom_rollup_usd==null?'—':fmt(item.bom_rollup_usd)}if(item.unpriced){for(const index of kind==='assembly'?[7,8,9]:[4,5,6])if(row.cells[index])row.cells[index].textContent='Unpriced'}}};
const assemblyLocalBase=assemblyView;assemblyView=async function(){await assemblyLocalBase();for(const kind of ['assembly','kit']){const data=await api(`cost-dashboard?kind=${kind}`);for(const item of data.rows||[]){if(!item.local_supply)continue;const button=document.querySelector(`[data-action="open-assembly"][data-code="${CSS.escape(item.code)}"]`),row=button?.closest('tr');if(row){if(row.cells[3])row.cells[3].textContent='Local supply';if(row.cells[4])row.cells[4].textContent='N/A'}}}};
const partLocalBase=partsView;partsView=async function(){await partLocalBase();const data=await api('cost-dashboard?kind=part'),headers=[...document.querySelectorAll('#app thead th')].map(cell=>cell.textContent.trim()),index=headers.indexOf('Total landed USD');if(index<0)return;for(const item of data.rows||[]){if(!item.local_supply)continue;const row=[...document.querySelectorAll('#app tbody tr[data-code]')].find(x=>x.dataset.code===item.code);if(row?.cells[index])row.cells[index].textContent='Local supply'}};
const costingLocalBase=costingView;costingView=async function(){await costingLocalBase();if(!window.costCode)return;const data=await api('cost-flow?'+new URLSearchParams({code:window.costCode,scope:window.costScope||'part',destination:window.costFlowDestination||'AU'})),result=data.result;const product=window.costProducts?.find(item=>item.code===window.costCode),title=document.querySelector('.cost-flow-top> .card h3');if(product&&title)title.textContent=product.g_number||product.part_number||product.code;if(result?.local_supply){const heading=$('#app h2');if(heading)heading.insertAdjacentHTML('afterend','<p class="muted">Local supply · landed cost and margin are not applicable</p>')}if(result?.unpriced){const sell=document.querySelectorAll('.cost-side .card')[1];sell?.querySelectorAll('p').forEach((line,index)=>{const value=line.querySelector('b');if(value&&index<3)value.textContent=index<2?'Unpriced':'—'})}if(window.costScope?.startsWith('assembly')){const bomLine=[...document.querySelectorAll('.cost-side p')].find(line=>line.textContent.startsWith('BOM roll-up'));const value=bomLine?.querySelector('b');if(value)value.textContent=result?.no_bom?'No BOM':result?.unpriced?'Unpriced':fmt(result?.bom_rollup_usd??result?.landed_usd)}};
const dashboardUnpricedBase=dashboardView;dashboardView=async function(){await dashboardUnpricedBase();const data=await api('dashboard?destination='+(window.dashboardDestination||'AU'));for(const item of data.assemblies||[]){if(!item.unpriced)continue;const row=document.querySelector(`[data-action="open-assembly"][data-code="${CSS.escape(item.code)}"]`)?.closest('tr');if(!row)continue;const assembly=await api('assembly/'+encodeURIComponent(item.code)),label=(assembly.bom||[]).length?'Unpriced':'No BOM';if(row.cells[4])row.cells[4].textContent=label;if(row.cells[5])row.cells[5].textContent=label}};
const assemblyStatusBase=assemblyView;assemblyView=async function(){await assemblyStatusBase();const [data,assemblyData,kitData]=await Promise.all([api('assemblies'),api('cost-dashboard?kind=assembly'),api('cost-dashboard?kind=kit')]),costs=new Map([...(assemblyData.rows||[]),...(kitData.rows||[])].map(item=>[item.code,item]));for(const assembly of data.assemblies||[]){const row=document.querySelector(`[data-action="open-assembly"][data-code="${CSS.escape(assembly.code)}"]`)?.closest('tr'),cost=costs.get(assembly.code);if(!row||!cost||assembly.type==='KIT')continue;if(cost.unpriced&&!cost.local_supply&&row.cells[3])row.cells[3].textContent=assembly.line_count?'Unpriced':'No BOM';if(row.cells[6])row.cells[6].textContent=`${cost.china_price_usd==null?'—':fmt(cost.china_price_usd)} / ${cost.bom_rollup_no_bom?'No BOM':cost.bom_rollup_unpriced?'Unpriced':cost.bom_rollup_usd==null?'—':fmt(cost.bom_rollup_usd)}`}};
function readableEdit(x){try{const old=x.old?JSON.parse(x.old):null,newValue=x.new?JSON.parse(x.new):null;if(x.tbl==='bom_lines'&&x.field==='created'&&newValue)return `Added line ${newValue.item||x.row_id} (qty ${newValue.qty??1}, ${newValue.part_number_raw||newValue.description||'blank part'}) to ${newValue.assembly_code||''}`;if(x.tbl==='assemblies'&&x.field==='revision')return `Revision ${x.old||'—'} → ${x.new||'—'} on ${x.row_id}`;if(x.tbl==='bom_lines'&&x.field==='qty')return `Updated qty ${x.old??'—'} → ${x.new??'—'} on ${x.row_id}`;if(x.field==='deleted'&&old)return `Deleted ${x.tbl} row ${x.row_id}`;return `Updated ${x.tbl} ${x.row_id}: ${x.field} ${x.old||'—'} → ${x.new||'—'}`}catch{return `Updated ${x.tbl} ${x.row_id}: ${x.field} ${x.old||'—'} → ${x.new||'—'}`}}
async function dataViewV4(showAll=!!window.showAllRaw){window.showAllRaw=showAll;const [d,settings]=await Promise.all([api('data'+(showAll?'?show_all=1':'')),api('app-settings')]),result=window.dataActionResult;window.dataActionResult=null;const changes=(d.edits||[]).map(x=>`<div class="recent-change">${esc(x.ts)} · ${esc(readableEdit(x))} ${x.undone?'(undone)':`<button data-action="undo-edit" data-id="${x.id}">Undo</button>`}<details><summary>Raw JSON</summary><pre>${esc(JSON.stringify({old:x.old,new:x.new},null,2))}</pre></details></div>`).join('');
const unmatched=(d.unmatched_files||[]).map(f=>f.import_mode==='master_data'||f.import_mode==='cost_workbook'?`<div class="map-file-row"><span>${esc(f.filename)}</span><span class="muted">${f.import_mode==='master_data'?'Master workbook':'Cost workbook'}</span><button data-action="folder-import" data-path="${esc(f.path)}">Import this workbook</button></div>`:`<div class="map-file-row"><span>${esc(f.filename)}</span><select class="field" data-folder-path="${esc(f.path)}"><option value="">Choose assembly</option>${d.assemblies.map(a=>`<option value="${esc(a.code)}" ${a.code===f.suggested_assembly?'selected':''}>${esc(a.code)}</option>`).join('')}</select><button data-action="map-folder-file" data-path="${esc(f.path)}" data-suggested="${esc(f.suggested_assembly||'')}">Map</button><span class="muted">${f.kind==='PRODUCTION PACK'?'Production pack':'Drawing'}</span></div>`).join('');
$('#app').innerHTML=`<h2>DATA</h2>${result?`<div class="alert">${esc(JSON.stringify(result))}</div>`:''}<div class="card master-card"><h3>Master data</h3><p>One workbook import for Master, cost, starter BOM or CAD files. Review the preview before committing.</p><a class="button-link" href="/api/export/master.xlsx">Download master Excel</a><div class="toolbar"><input type="file" id="importfile" accept=".xlsx,.xlsm,.csv"><button class="primary" data-action="preview-master-upload">Preview upload</button></div><div id="cad-assembly-wrap" hidden><label>Assembly <select id="cadassembly" class="field">${d.assemblies.map(a=>`<option value="${esc(a.code)}">${esc(a.code)}</option>`).join('')}</select></label></div><div id="preview" class="preview"></div></div><div class="split"><div class="card"><h3>Catalogue images</h3><p>Preview matched products before importing a catalogue PDF, ZIP or named images.</p><input type="file" id="image-import-file" accept=".pdf,.zip,.png,.jpg,.jpeg,.webp"><button data-action="preview-images">Preview image import</button><div id="image-preview"></div></div><div class="card"><h3>Watched folders</h3><label>Images / catalogue folder <input id="images-folder" class="field" style="width:100%" value="${esc(settings.images_folder)}"></label><label>Drawings / packs folder <input id="drawings-folder" class="field" style="width:100%" value="${esc(settings.drawings_folder)}"></label><div class="toolbar"><button data-action="save-watched">Save folders</button><button data-action="refresh-watched">Scan now</button></div><p class="hint">Images are copied into the data folder. Drawings and packs are matched by product code or confirmed mapping.</p>${unmatched||'<p class="muted">No unmatched files.</p>'}</div></div><div class="card"><h3>Data folder</h3><p>Current: <code>${esc(settings.data_dir)}</code></p><label>New data folder <input id="new-data-dir" class="field" style="width:100%"></label><label><input id="copy-data-dir" type="checkbox"> Copy current data</label><button data-action="save-data-dir">Save for next restart</button><p>${esc(settings.one_pc_at_a_time)}</p></div><div class="card"><h3>Recent changes</h3>${changes||'<p class="muted">No edits yet.</p>'}</div><div class="card"><h3>Imports copied to raw/</h3>${d.raw.map(x=>`<p>${esc(x)}</p>`).join('')||'<p class="muted">None yet.</p>'}${d.raw_limited?`<button data-action="show-all-raw">Show all (${d.raw_total})</button>`:showAll?'<button data-action="show-less-raw">Show less</button>':''}</div><details class="card"><summary>Danger zone</summary><p>Type DELETE to flush all Assembly Builder data.</p><input class="field" id="flush-confirm"><button class="danger" data-action="flush-data">Flush all data</button></details>`}
dataView=dataViewV4;
async function previewMasterUpload(){
 try{
  const file=$('#importfile').files[0];
  if(!file)throw Error('Choose a workbook or CAD list');
  const form=new FormData();
  form.append('file',file);
  form.append('mode','workbook');
  if($('#cadassembly'))form.append('assembly_code',$('#cadassembly').value);
  const response=await fetch('/api/import/preview',{method:'POST',headers:{'X-PB-App':'1'},body:form});
  const data=await response.json();
  if(!response.ok)throw Error(data.error);
  window.previewId=data.preview_id;
  if(data.mode==='part_register'){
   const counts=data.counts||{};
   const rows={new_parts:data.new_parts,new_kits_assemblies:data.new_kits_assemblies,
    g_filled:data.g_filled,pb_filled:data.pb_filled,drawing_refs_filled:data.drawing_refs_filled,
    flags:data.flags,register_rows:data.rows};
   $('#preview').innerHTML=`<h4>Detected: Register_Part_Numbers workbook · ${esc(data.filename||file.name)}</h4>
    <p>${counts.new_parts||0} new parts · ${counts.new_kits_assemblies||0} new kits/assemblies ·
    ${counts.g_filled||0} G filled · ${counts.pb_filled||0} PB filled ·
    ${counts.drawing_refs_filled||0} drawing refs filled · ${counts.flags||0} flags</p>
    <details><summary>Register rows and flags</summary><pre>${esc(JSON.stringify(rows,null,2))}</pre></details>
    <button class="primary" data-action="commit-import">Commit register import</button>`;
   return;
  }
  const label={master_data:'Master workbook',cost_workbook:'Cost workbook',workbook:'Starter BOM workbook',
   cad:'CAD list',prices:'Prices'}[data.mode]||data.mode,changes=data.changes||[];
  $('#preview').innerHTML=`<h4>Detected: ${label} · ${esc(data.filename||file.name)}</h4>
   ${data.mode==='master_data'?`<p>${changes.length} changed values. Zero means this workbook matches the current master data.</p>
   <div class="scroll"><table><thead><tr><th>Table</th><th>Record</th><th>Field</th><th>Current</th><th>Upload</th></tr></thead>
   <tbody>${changes.slice(0,150).map(c=>(c.changes||[]).map(v=>`<tr><td>${esc(c.table)}</td><td>${esc(c.key)}</td>
   <td>${esc(v.field)}</td><td>${esc(v.old??'—')}</td><td>${esc(v.new??'—')}</td></tr>`).join('')).join('')}</tbody></table></div>`
   :data.mode==='cost_workbook'?`<p>${data.counts.parts} part changes · ${data.counts.assemblies} assemblies ·
   ${data.counts.kits} kits · ${data.counts.master_rows} Master rows</p><details><summary>Changed values</summary>
   <pre>${esc(JSON.stringify(changes,null,2))}</pre></details>`
   :`<p>${data.counts?.assemblies||0} assemblies · ${data.counts?.parts||0} parts ·
   ${data.counts?.lines||0} changed lines</p><details><summary>Preview changes</summary>
   <pre>${esc(JSON.stringify(data,null,2))}</pre></details>`}
   <button class="primary" data-action="commit-import">${data.mode==='master_data'?'Commit master data':'Commit import'}</button>`;
 }catch(e){error(e)}
}
async function folderImportPreview(el){try{const data=await api('folder-import/preview',json('POST',{path:el.dataset.path}));window.previewId=data.preview_id;$('#preview').innerHTML=`<h4>Detected: ${data.mode==='master_data'?'Master workbook':'Cost workbook'} · ${esc(data.filename)}</h4><p>${(data.changes||[]).length} changed records</p><details><summary>Preview changes</summary><pre>${esc(JSON.stringify(data.changes||[],null,2))}</pre></details><button class="primary" data-action="commit-import">Commit import</button>`;$('#preview').scrollIntoView({behavior:'smooth'})}catch(e){error(e)}}
async function commitImportV4(){await api('import/commit',json('POST',{preview_id:window.previewId||previewId}));window.dataActionResult={ok:true,message:'Workbook import committed'};dataView()}
async function setBOMRevision(code,revision){await api('bom-check/revision',json('POST',{code,revision}));window.reviewIndex=0;bomCheckView()}
async function acceptReviewGroup(type){const fs=(window.reviewFindings||[]),all=(await api('bom-check'+(window.showAccepted?'?show_accepted=1':''))).findings.filter(f=>f.check===type&&(window.reviewShowInfo||f.severity!=='info'));if(!confirm(`Accept all ${all.length} findings in "${type.replaceAll('_',' ')}"?`))return;await api('bom-check/ignore',json('POST',{findings:all,note:'Accepted as a group'}));bomCheckView()}
function reviewKey(f){return `${f.code}|${f.item}|${f.check}|${f.message}`}
function markReview(f){if(!f)return;const done=new Set(JSON.parse(localStorage.getItem('reviewed-findings')||'[]'));done.add(reviewKey(f));localStorage.setItem('reviewed-findings',JSON.stringify([...done]))}
reviewMove=function(delta){markReview((window.reviewFindings||[])[window.reviewIndex||0]);window.reviewIndex=Math.max(0,Math.min((window.reviewFindings||[]).length-1,(window.reviewIndex||0)+delta));bomCheckView()}
reviewFixNext=async function(){for(const field of document.querySelectorAll('[data-review-field]'))await api('field',json('POST',{table:field.dataset.table,id:field.dataset.rowid,field:field.dataset.reviewField,value:field.value}));markReview((window.reviewFindings||[])[window.reviewIndex||0]);window.reviewIndex=Math.max(0,(window.reviewIndex||0));bomCheckView()}
function flushAll(){if($('#flush-confirm')?.value==='DELETE')api('flush',json('POST',{confirm:'DELETE'})).then(()=>location.reload()).catch(error);else alert('Type DELETE to confirm.')}
previewUpload=previewMasterUpload;
document.addEventListener('error',event=>{const img=event.target;if(img?.tagName==='IMG'&&img.closest('#app')){const tile=document.createElement('span');tile.className='image-placeholder';tile.textContent='▧';img.replaceWith(tile)}},true);
document.addEventListener('input',event=>{const el=event.target;if(el.matches('[data-action="part-search"],[data-action="assembly-list-search"],[data-action="order-search"],[data-action="dashboard-search"]')){event.stopImmediatePropagation();const query=el.value.toLowerCase();const rows=el.matches('[data-action="order-search"]')?document.querySelectorAll('.order-product-card'):document.querySelectorAll('#app tbody tr');rows.forEach(row=>row.hidden=!row.textContent.toLowerCase().includes(query));window.partSearch=window.assemblyListSearch=window.asmFilter=window.dashboardSearch=el.value}},true);
document.addEventListener('click',event=>{if(event.target.matches('select[data-action="cost-dashboard-destination"],select[data-action="cost-dashboard-group"],input[data-action="cost-dashboard-below"],input[data-action="cost-dashboard-unpriced"]'))event.stopImmediatePropagation()},true);
document.addEventListener('change',event=>{const el=event.target;if(el.matches('[data-action="cost-product-input"]')){event.stopImmediatePropagation();const scope=window.costFlowScope==='assembly_bom'?'assembly':window.costFlowScope;api('cost-input',json('POST',{scope,code:window.costCode,field:el.dataset.field,value:el.value})).then(data=>{window.costInputImpact=data.where_used_impact||[];costingView()}).catch(error)}else if(el.matches('[data-action="set-qty"]')){event.stopImmediatePropagation();setQty(el.dataset.code,0,el.value)}else if(el.matches('select[data-action="cost-dashboard-destination"]')){event.stopImmediatePropagation();window.costDashboardDestination=el.value;costDashboardView()}else if(el.matches('select[data-action="cost-dashboard-group"]')){event.stopImmediatePropagation();window.costDashboardGroup=el.value;costDashboardView()}else if(el.matches('input[data-action="cost-dashboard-below"]')){event.stopImmediatePropagation();window.costDashboardBelow=el.checked;costDashboardView()}else if(el.matches('input[data-action="cost-dashboard-unpriced"]')){event.stopImmediatePropagation();window.costDashboardUnpriced=el.checked;costDashboardView()}},true);
document.addEventListener('change',event=>{const el=event.target;if(el.matches('[data-action="dashboard-destination"]')){event.stopImmediatePropagation();window.dashboardDestination=el.value;dashboardView()}else if(el.matches('[data-action="dashboard-attention"]')){event.stopImmediatePropagation();window.dashboardNeedsAttention=el.checked;dashboardView()}},true);
document.addEventListener('click',event=>{const el=event.target.closest('[data-action="dashboard-kpi-filter"]');if(!el)return;event.stopImmediatePropagation();if(el.dataset.filter==='parts'){window.costDashboardKind='part';tab='COST DASHBOARD';nav();costDashboardView();return}window.dashboardKpiFilter=el.dataset.filter==='all'?'':el.dataset.filter;dashboardView()});
document.addEventListener('input',event=>{const el=event.target;if(el.id==='cost-product-search'){window.costSearch=el.value;const host=document.querySelector('.cost-picker-strip');if(host){const query=el.value.toLowerCase();host.querySelectorAll('.cost-product-v4').forEach(card=>card.hidden=!card.textContent.toLowerCase().includes(query))}}else if(el.matches('[data-action="part-search"]')){window.partSearch=el.value;partsView()}else if(el.matches('[data-action="assembly-list-search"]')){window.assemblyListSearch=el.value;assemblyView()}else if(el.matches('[data-action="order-search"]')){window.asmFilter=el.value;orderView()}else if(el.matches('[data-action="dashboard-search"]')){window.dashboardSearch=el.value;dashboardView()}});
document.addEventListener('change',event=>{const el=event.target;if(el.matches('[data-action="cost-use-calculated"]'))api('cost-override',json('POST',{code:window.costCode,scope:window.costFlowScope,checkpoint:el.dataset.checkpoint,use_calculated:el.checked})).then(costingView).catch(error);else if(el.matches('[data-action="cost-product-input"]')){const scope=window.costFlowScope==='assembly_bom'?'assembly':window.costFlowScope;api('cost-input',json('POST',{scope,code:window.costCode,field:el.dataset.field,value:el.value})).then(costingView).catch(error)}else if(el.matches('[data-action="review-show-info"]')){window.reviewShowInfo=el.checked;window.reviewIndex=0;bomCheckView()}else if(el.matches('[data-action="review-show-accepted"]')){window.showAccepted=el.checked;bomCheckView()}else if(el.matches('[data-action="review-filter-code"]')){window.checkCode=el.value;bomCheckView()}else if(el.matches('[data-action="review-filter-severity"]')){window.checkSeverity=el.value;bomCheckView()}else if(el.matches('[data-action="set-qty"]'))setQty(el.dataset.code,0,el.value);else if(el.id==='overage'){window.overage=el.value;orderView()}else if(el.id==='order-ref')window.orderRef=el.value;else if(el.id==='order-recipient')window.recipient=el.value});
document.addEventListener('click',event=>{const el=event.target.closest('[data-action]');if(!el)return;const a=el.dataset.action;if(a==='open-cost-flow-row'){event.stopImmediatePropagation();openCost(el.dataset.code,el.dataset.scope);return}if(a==='dashboard-filter'){window.dashboardFilter=el.dataset.filter;dashboardView()}else if(a==='cost-dashboard-kind'){window.costDashboardKind=el.dataset.kind;costDashboardView()}else if(a==='cost-dashboard-destination'){window.costDashboardDestination=el.value;costDashboardView()}else if(a==='cost-dashboard-group'){window.costDashboardGroup=el.value;costDashboardView()}else if(a==='cost-dashboard-below'){window.costDashboardBelow=el.checked;costDashboardView()}else if(a==='cost-dashboard-unpriced'){window.costDashboardUnpriced=el.checked;costDashboardView()}else if(a==='sort-cost-dashboard'){window.costDashboardSort=el.dataset.sort;window.costDashboardDirection=(window.costDashboardDirection||1)*-1;costDashboardView()}else if(a==='assembly-list-filter'){window.assemblyListFilter=el.dataset.filter;assemblyView()}else if(a==='order-filter'){window.orderFilter=el.dataset.filter;orderView()}else if(a==='part-search'){window.partSearch=el.value;partsView()}else if(a==='sort-parts'){window.partSort=el.dataset.sort;window.partSortDirection=(window.partSortDirection||1)*-1;partsView()}else if(a==='sort-assemblies'){window.assemblySort=el.dataset.sort;window.assemblySortDirection=(window.assemblySortDirection||1)*-1;assemblyView()}else if(a==='review-type'){window.checkType=window.checkType===el.dataset.type?'':el.dataset.type;window.reviewIndex=0;bomCheckView()}else if(a==='accept-review-group')acceptReviewGroup(el.dataset.type).catch(error);else if(a==='review-next'||a==='review-skip')reviewMove(1);else if(a==='review-prev')reviewMove(-1);else if(a==='review-set-revision')setBOMRevision(el.dataset.code,el.dataset.revision).catch(error);else if(a==='review-delete-empty')deleteLine(el.dataset.lineId).then(bomCheckView).catch(error);else if(a==='review-open-costing')openCost(el.dataset.code,'part');else if(a==='preview-master-upload')previewMasterUpload();else if(a==='commit-import')commitImportV4();else if(a==='folder-import')folderImportPreview(el);else if(a==='preview-images')previewImagesUpload();else if(a==='save-watched')saveWatchedFolders();else if(a==='refresh-watched')refreshWatchedFolders();else if(a==='save-data-dir')saveDataDirectory();else if(a==='show-all-raw')dataView(true);else if(a==='show-less-raw')dataView(false);else if(a==='flush-data')flushAll();else if(a==='save-order')saveOrder();else if(a==='load-order')loadOrder();else if(a==='export-order')downloadOrderExcel();else if(a==='download-pack')downloadPack();else if(a==='map-folder-file'){const select=document.querySelector(`[data-folder-path="${CSS.escape(el.dataset.path)}"]`),assembly=select?.value||el.dataset.suggested;if(!assembly)return alert('Choose an assembly');api('folder-map',json('POST',{path:el.dataset.path,assembly_code:assembly})).then(refreshWatchedFolders).catch(error)}});
function start(){document.querySelector('main').style.margin='0 auto';const originalAssemblyDetail=assemblyDetail,originalPreview=previewDrawingUpdate,originalManual=manualDrawingSetup;assemblyDetail=async code=>{tab='ASSEMBLIES';nav();return originalAssemblyDetail(code)};previewDrawingUpdate=async args=>{tab='ASSEMBLIES';nav();args.approved_by=args.approved_by||localStorage.getItem('ab-approved-by')||'TG';localStorage.setItem('ab-approved-by',args.approved_by);window.dwgPreviewArgs=args;await originalPreview(args);const confirm=document.querySelector('[data-action="confirm-dwg"]');if(confirm){const form=document.createElement('section');form.className='card';form.innerHTML=`<label>Revision History summary<textarea id="dwg-summary">${esc(args.history_description||'')}</textarea></label><label>Approver initials <input id="dwg-approved" class="field" value="${esc(args.approved_by)}"></label><button data-action="refresh-dwg-preview">Update preview</button>`;confirm.parentElement.before(form)}};manualDrawingSetup=async args=>{tab='ASSEMBLIES';nav();return originalManual(args)};document.addEventListener('click',event=>{if(event.target.closest('[data-action="refresh-dwg-preview"]')){const args={...window.dwgPreviewArgs,history_description:$('#dwg-summary').value,approved_by:$('#dwg-approved').value||'TG'};localStorage.setItem('ab-approved-by',args.approved_by);previewDrawingUpdate(args).catch(error)}});setTimeout(()=>render().catch(error),0)}start();
const costOriginBase=costingView;
costingView=async function(){await costOriginBase();const code=window.costCode||'',scope=window.costScope||'part',destination=document.querySelector('[data-action="cost-flow-destination"]')?.value||document.querySelector('#cost-destination')?.value||'AU';if(!code)return;const data=await api('cost-flow?'+new URLSearchParams({code,scope,destination})),result=data.result||{},product=result.product||{},host=document.querySelector('.cost-flow-layout');if(!host)return;document.querySelector('#cost-origin-card')?.remove();const fields=['paint_hours','paint_rate_cny','paint_material_cny','paint_tools_cny'],paint=scope==='assembly'||scope==='kit'?`<h4>Painting (CNY)</h4>${fields.map(field=>`<label class="toolbar">${field.replaceAll('_',' ')}<input class="field sm" type="number" step="0.01" data-action="origin-cost-input" data-field="${field}" value="${esc(product[field]??0)}"></label>`).join('')}`:'';host.insertAdjacentHTML('afterbegin',`<section class="card" id="cost-origin-card"><h3>Origin and destination duties</h3><label class="toolbar">Origin <input class="field sm" data-action="origin-cost-input" data-field="origin" value="${esc(product.origin||'CN')}"></label><label class="toolbar">Origin currency <input class="field sm" data-action="origin-cost-input" data-field="origin_currency" value="${esc(product.origin_currency||'')}"></label><label class="toolbar">Origin cost <input class="field sm" type="number" step="0.01" data-action="origin-cost-input" data-field="origin_cost" value="${esc(product.origin_cost??'')}"></label><p class="muted">Duty: ${fmt(result.duty_pct)}% · ${esc(result.duty_source||'default')}</p><h4>Product duty overrides</h4>${['AU','US','EU'].map(dest=>{const entry=(data.product_duties||[]).find(row=>row.destination===dest);return `<label class="toolbar">${dest}<input class="field sm" type="number" min="0" step="0.01" data-action="product-duty-input" data-destination="${dest}" value="${esc(entry?.duty_pct??'')}" placeholder="Inherited"></label>`}).join('')}${paint}</section>`)}
document.addEventListener('change',event=>{const el=event.target;if(el.dataset.action==='origin-cost-input'){event.stopImmediatePropagation();const scope=window.costScope==='assembly_bom'?'assembly':window.costScope||'part';api('cost-input',json('POST',{scope,code:window.costCode,field:el.dataset.field,value:el.value})).then(costingView).catch(error)}else if(el.dataset.action==='product-duty-input'){event.stopImmediatePropagation();api('product-duty',json('POST',{product_code:window.costCode,destination:el.dataset.destination,duty_pct:el.value===''?null:el.value})).then(costingView).catch(error)}},true);
const costOriginDashboardBase=costDashboardView;
costDashboardView=async function(){await costOriginDashboardBase();const kind=window.costDashboardKind||'part',destination=window.costDashboardDestination||'AU',data=await api('cost-dashboard?'+new URLSearchParams({kind,destination}));if(data.europe_rates_unset){const heading=document.querySelector('#app h2');heading?.insertAdjacentHTML('afterend','<p class="status-pill status-amber">Europe rates not set</p>')}for(const row of data.rows||[]){const tr=[...document.querySelectorAll('.cost-dashboard-table tbody tr[data-code]')].find(item=>item.dataset.code===row.code);const cell=tr?.cells[2];if(!cell)continue;cell.insertAdjacentHTML('beforeend',`<br><small class="muted">Origin ${esc(row.origin||'CN')} · Duty ${fmt(row.duty_pct)}% (${esc(row.duty_source||'default')})</small>`)}};
if(!document.getElementById('cost-dashboard-layout-style')){const style=document.createElement('style');style.id='cost-dashboard-layout-style';style.textContent=`
.cost-dashboard-table{table-layout:fixed;width:100%;min-width:0;font-size:11px}
.cost-dashboard-table th,.cost-dashboard-table td{padding:5px 4px;white-space:normal;overflow-wrap:anywhere;line-height:1.2}
.cost-dashboard-table th[data-field="image"],.cost-dashboard-table td[data-field="image"]{width:56px}
.cost-dashboard-table th[data-field="image"]{white-space:nowrap}
.cost-dashboard-table th[data-field="code"],.cost-dashboard-table td[data-field="code"]{width:112px}
.cost-dashboard-table th[data-field="description"],.cost-dashboard-table td[data-field="description"]{width:175px}
.cost-dashboard-table th[data-field="contributions"],.cost-dashboard-table td[data-field="contributions"]{width:96px}
.cost-dashboard-table th[data-field$="_usd"],.cost-dashboard-table td[data-field$="_usd"],.cost-dashboard-table th[data-field$="_aud"],.cost-dashboard-table td[data-field$="_aud"],.cost-dashboard-table th[data-field$="_pct"],.cost-dashboard-table td[data-field$="_pct"]{text-align:right;font-variant-numeric:tabular-nums}
.cost-dashboard-table .cost-dash-extra{display:none}
.cost-dashboard-table[data-show-extra="1"] .cost-dash-extra{display:table-cell}
.cost-dashboard-table .cost-dash-bar{width:100%;min-width:70px}
.cost-dashboard-table .cost-dash-hint{display:block;margin-top:3px;font-size:10px;line-height:1.15}
`;document.head.append(style)}
async function costDashboardViewCorrected(){
 const kind=window.costDashboardKind||'part',destination=window.costDashboardDestination||'AU',groupBy=window.costDashboardGroup||'',below=!!window.costDashboardBelow,unpriced=!!window.costDashboardUnpriced,showMore=!!window.costDashboardMoreColumns;
 const query=new URLSearchParams({kind,destination,group_by:groupBy,below_target:below?'1':'0',unpriced:unpriced?'1':'0'}),data=await api('cost-dashboard?'+query),rows=data.rows||[],sort=window.costDashboardSort||'code',direction=window.costDashboardDirection||1;
 rows.sort((a,b)=>((typeof a[sort]==='number'&&typeof b[sort]==='number')?a[sort]-b[sort]:String(a[sort]??'').localeCompare(String(b[sort]??'')))*direction);
 const fields=[['po_value_usd','PO value USD'],['landed_usd','Total landed USD'],['landed_aud','Landed AUD'],['rrp_aud','Calc RRP AUD'],['web_rrp_aud','Web RRP AUD (catalogue)'],['sheet_web_rrp_aud','Sheet RRP AUD'],['retained_margin_pct','Margin %'],['tier1_margin_pct','Tier 1'],['tier2_margin_pct','Tier 2']],visible=new Set(['po_value_usd','landed_usd','landed_aud','web_rrp_aud','retained_margin_pct']),colors=['#2876b8','#48a16b','#ddaa3a','#8a6bc1','#d57b53','#4a9da0'];
 const columnSpecs=[{field:'image',label:'Image'},{field:'code',label:'Code',sort:'code'},{field:'description',label:'Description',sort:'description'},...(kind==='assembly'?[{field:'china_price_usd',label:'China price',sort:'china_price_usd',extra:true},{field:'bom_rollup_usd',label:'BOM roll-up',sort:'bom_rollup_usd',extra:true},{field:'your_figure_usd',label:'Your figure',sort:'your_figure_usd',extra:true}]:[]),...fields.map(([field,label])=>({field,label,sort:field,extra:!visible.has(field)})),{field:'contributions',label:'Contributions'}];
 const header=columnSpecs.map(column=>`<th data-field="${column.field}"${column.extra?' class="cost-dash-extra"':''}${column.sort?` data-action="sort-cost-dashboard" data-sort="${column.sort}"`:''}>${column.label}</th>`).join('');
 let lastGroup='';
 const body=rows.map(row=>{
  const group=groupBy?(row[groupBy]||'Unassigned'):'',groupRow=group&&group!==lastGroup?`<tr><th colspan="${columnSpecs.length}">${esc(group)}</th></tr>`:'';
  lastGroup=group;
  const total=(row.contributions||[]).reduce((sum,item)=>sum+Math.max(0,Number(item.usd)||0),0)||1,bar=(row.contributions||[]).map((item,index)=>Number(item.usd)>0?`<span title="${esc(item.label)} · USD ${Number(item.usd).toLocaleString('en-AU',{maximumFractionDigits:2})}" style="width:${Math.max(1,item.usd/total*100)}%;background:${colors[index%colors.length]}"></span>`:'').join('');
  const money=value=>value==null?'<span class="muted">—</span>':Number(value).toLocaleString('en-AU',{maximumFractionDigits:2}),margin=value=>row.web_rrp_aud==null?'<span class="muted">Not sold separately</span>':value==null?'<span class="muted">—</span>':Number(value).toLocaleString('en-AU',{maximumFractionDigits:1})+'%';
  const description=`${esc(row.description)}${row.catalogue_price_differs?'<span class="status-pill status-amber cost-dash-hint">catalogue price differs from sheet</span>':''}${row.au_sheet_overrides_ignored&&destination!=='AU'?'<span class="status-pill status-amber cost-dash-hint">AU sheet figure ignored</span>':''}<small class="muted cost-dash-hint">Origin ${esc(row.origin||'CN')} · Duty ${money(row.duty_pct)}% (${esc(row.duty_source||'default')})</small>`;
  const productCells=`<td data-field="image">${imageMarkup(row,'cost-thumb')}</td><td data-field="code">${esc(row.code)}</td><td data-field="description">${description}</td>`;
  const assemblyCells=kind==='assembly'?`<td data-field="china_price_usd" class="cost-dash-extra">${money(row.china_price_usd)}</td><td data-field="bom_rollup_usd" class="cost-dash-extra">${row.bom_rollup_no_bom?'<span class="muted">No BOM</span>':row.bom_rollup_unpriced?'<span class="muted">Unpriced</span>':money(row.bom_rollup_usd)}</td><td data-field="your_figure_usd" class="cost-dash-extra">${money(row.your_figure_usd)}</td>`:'';
  const valueCells=fields.map(([field])=>{const extra=visible.has(field)?'':' class="cost-dash-extra"',local= row.local_supply&&['landed_usd','landed_aud'].includes(field),unpricedCost=row.unpriced&&['landed_usd','landed_aud'].includes(field),content=local?'<span class="muted">Local supply</span>':unpricedCost?'<span class="muted">Unpriced</span>':field.includes('margin')?margin(row[field]):field==='web_rrp_aud'&&row[field]==null?'<span class="muted">Not sold separately</span>':money(row[field]);return `<td data-field="${field}"${extra}>${content}</td>`}).join('');
  const contributionCell=`<td data-field="contributions"><div class="cost-dash-bar">${bar}</div></td>`;
  return `${groupRow}<tr data-action="open-cost-flow-row" data-code="${esc(row.code)}" data-scope="${kind}">${productCells}${assemblyCells}${valueCells}${contributionCell}</tr>`
 }).join('');
 const tabs=[['part','Parts'],['assembly','Assemblies'],['kit','Kits']],columnCount=columnSpecs.length;
 $('#app').innerHTML=`<h2>COST DASHBOARD</h2>${data.europe_rates_unset?'<p class="status-pill status-amber">Europe rates not set</p>':''}<div class="tabs">${tabs.map(([key,label])=>`<button class="${kind===key?'active':''}" data-action="cost-dashboard-kind" data-kind="${key}">${label}</button>`).join('')}</div><div class="toolbar"><label>Destination <select class="field" data-action="cost-dashboard-destination">${[['AU','Australia'],['US','United States'],['EU','Europe']].map(([key,label])=>`<option value="${key}" ${destination===key?'selected':''}>${label}</option>`).join('')}</select></label><label>Group by <select class="field" data-action="cost-dashboard-group"><option value="">None</option><option value="classification" ${groupBy==='classification'?'selected':''}>Classification</option><option value="supplier" ${groupBy==='supplier'?'selected':''}>Supplier</option></select></label><label><input type="checkbox" data-action="cost-dashboard-below" ${below?'checked':''}> Below target</label><label><input type="checkbox" data-action="cost-dashboard-unpriced" ${unpriced?'checked':''}> Unpriced</label><button class="field" data-action="cost-dashboard-more">${showMore?'Fewer columns':'More columns'}</button></div><div class="scroll"><table class="cost-dashboard-table" data-show-extra="${showMore?'1':'0'}"><thead><tr>${header}</tr></thead><tbody>${body||`<tr><td colspan="${columnCount}" class="muted">No products match these filters.</td></tr>`}</tbody></table></div>`;
}
costDashboardView=costDashboardViewCorrected;
document.addEventListener('click',event=>{const el=event.target.closest('[data-action="cost-dashboard-more"]');if(!el)return;event.stopImmediatePropagation();window.costDashboardMoreColumns=!window.costDashboardMoreColumns;costDashboardView()},true);
const costFlowAuHintBase=costingView;costingView=async function(){await costFlowAuHintBase();const destination=window.costFlowDestination||'AU',product=window.costProducts?.find(row=>row.code===window.costCode);if(destination!=='AU'&&product?.au_sheet_overrides_ignored)document.querySelector('#app h2')?.insertAdjacentHTML('afterend','<p class="status-pill status-amber">AU sheet figure ignored</p>')};
</script></body></html>"""


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *_args):
        pass

    def parse_request(self):
        if not super().parse_request():
            return False
        allowed = _allowed_request_hosts(self.server)
        if not _allowed_authority(self.headers.get("Host", ""), allowed, int(self.server.server_address[1])):
            _api_json(self, {"error": "Host is not allowed"}, 403)
            return False
        return True

    def send_bytes(self, payload: bytes, filename: str, content_type: str) -> None:
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Disposition", f'attachment; filename="{filename}"')
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def send_inline(self, payload: bytes, content_type: str) -> None:
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def body(self) -> dict:
        length = int(self.headers.get("Content-Length") or 0)
        return json.loads(self.rfile.read(length) or b"{}")

    def _validate_mutation(self) -> bool:
        content_type = self.headers.get("Content-Type", "").lower()
        if not (content_type.startswith("application/json") or content_type.startswith("multipart/form-data")):
            _api_json(self, {"error": "unsupported Content-Type"}, 403)
            return False
        origin = self.headers.get("Origin")
        if origin:
            parsed_origin = urlparse(origin)
            allowed = _allowed_request_hosts(self.server)
            try:
                valid_origin = parsed_origin.scheme in ("http", "https") and \
                    _allowed_authority(parsed_origin.netloc, allowed, int(self.server.server_address[1]))
            except (ValueError, TypeError):
                valid_origin = False
            if not valid_origin:
                _api_json(self, {"error": "Origin is not allowed"}, 403)
                return False
        if self.headers.get("X-PB-App") != "1":
            _api_json(self, {"error": "missing X-PB-App header"}, 403)
            return False
        return True

    def do_PUT(self):
        if self._validate_mutation():
            _api_json(self, {"error": "method not allowed"}, 405)

    def do_DELETE(self):
        if self._validate_mutation():
            _api_json(self, {"error": "method not allowed"}, 405)

    def multipart(self):
        length = int(self.headers.get("Content-Length") or 0)
        if length > MAX_UPLOAD:
            raise ValueError(f"file too large (limit {MAX_UPLOAD // 2**20} MB)")
        raw = (f"Content-Type: {self.headers.get('Content-Type')}\r\n\r\n").encode() + self.rfile.read(length)
        message = BytesParser(policy=HTTP).parsebytes(raw)
        fields, upload = {}, None
        for part in message.iter_parts():
            filename = part.get_filename()
            if filename:
                upload = (Path(filename).name, part.get_payload(decode=True))
            else:
                fields[part.get_param("name", header="content-disposition")] = part.get_content()
        return fields, upload

    def do_GET(self):
        parsed = urlparse(self.path)
        path = parsed.path
        qs = {k: v[0] for k, v in parse_qs(parsed.query).items()}
        con = db()
        try:
            if path == "/logo.png" and LOGO.is_file():
                return self.send_bytes(LOGO.read_bytes(), "logo.png", "image/png")
            if path.startswith("/api/image/"):
                code = unquote(path[len("/api/image/"):]).strip()
                row = con.execute("SELECT * FROM images WHERE lower(code)=lower(?)", (code,)).fetchone()
                if not row:
                    part = con.execute("SELECT key,g_number FROM parts WHERE lower(key)=lower(?)",
                                       (code,)).fetchone()
                    if part and part["g_number"]:
                        row = con.execute("SELECT * FROM images WHERE lower(code)=lower(?)",
                                          (part["g_number"],)).fetchone()
                if row:
                    image_path = DATA / "images" / row["filename"]
                    if image_path.is_file():
                        content_type = {".png": "image/png", ".jpg": "image/jpeg",
                                        ".jpeg": "image/jpeg", ".webp": "image/webp"}.get(
                                            image_path.suffix.lower(), "application/octet-stream")
                        return self.send_inline(image_path.read_bytes(), content_type)
                return _api_json(self, {"error": "image not found"}, 404)
            if not path.startswith("/api/") or path == "/":
                payload = HTML.encode()
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                return self.wfile.write(payload)
            if path == "/api/dashboard":
                return _api_json(self, {"assemblies": dashboard_rows(
                    con, clean((qs.get("destination") or ["AU"])[0]).upper() or "AU")})
            if path == "/api/export/master.xlsx":
                filename = f"PB_Master_Data_{date.today().isoformat()}.xlsx"
                return self.send_bytes(master_workbook_export(con), filename,
                                       "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
            if path == "/api/bom-check":
                findings = bom_check(con, qs.get("code"), qs.get("show_accepted") == "1")
                return _api_json(self, {"findings": findings})
            drawing_page = re.fullmatch(r"/api/drawing/(\d+)/page", path)
            if drawing_page:
                file_row = con.execute("SELECT * FROM files WHERE id=?", (drawing_page.group(1),)).fetchone()
                if not file_row or not (DATA / file_row["stored_path"]).is_file():
                    return _api_json(self, {"error": "drawing file not found"}, 404)
                try:
                    module = _pymupdf()
                except RuntimeError as exc:
                    return _api_json(self, {"error": str(exc)}, 503)
                document = module.open(DATA / file_row["stored_path"])
                try:
                    page_index = max(0, min(int(number(qs.get("page"), 0) or 0), len(document) - 1))
                    page = document[page_index]
                    pixmap = page.get_pixmap(matrix=module.Matrix(1, 1), alpha=False)
                    vertical, horizontal = _page_line_segments(page)
                    return _api_json(self, {"page": page_index, "page_count": len(document),
                                            "width": page.rect.width, "height": page.rect.height,
                                            "image": base64.b64encode(pixmap.tobytes("png")).decode("ascii"),
                                            "vertical_lines": vertical, "horizontal_lines": horizontal})
                finally:
                    document.close()
            if path.startswith("/api/assembly/") and path.endswith("/drawing-table"):
                code = unquote(path[len("/api/assembly/"):-len("/drawing-table")].strip("/")).upper()
                return self.send_bytes(drawing_table_export(con, code, qs.get("format", "xlsx")),
                                       f"{code}_Rev_{_assembly_revision(con, code)}_{datetime.now():%Y-%m-%d}."
                                       f"{'csv' if qs.get('format') == 'csv' else 'xlsx'}",
                                       "text/csv" if qs.get("format") == "csv" else
                                       "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
            if path == "/api/assemblies":
                assemblies = dict_rows(con.execute(
                    """SELECT a.*,(SELECT COUNT(*) FROM bom_lines b WHERE b.assembly_code=a.code) line_count
                       FROM assemblies a ORDER BY CASE a.type WHEN 'ASSEMBLY' THEN 0 ELSE 1 END,a.code"""))
                for assembly in assemblies:
                    assembly["has_image"] = product_image_available(con, assembly["code"])
                return _api_json(self, {"assemblies": assemblies})
            if path.startswith("/api/assembly/") and path.count("/") == 3:
                code = unquote(path.split("/")[-1]).upper()
                assembly = con.execute("SELECT * FROM assemblies WHERE code=?", (code,)).fetchone()
                if not assembly:
                    return _api_json(self, {"error": "assembly not found"}, 404)
                bom = dict_rows(con.execute("""SELECT b.*,p.part_number FROM bom_lines b LEFT JOIN parts p
                                              ON p.key=b.part_key WHERE b.assembly_code=? ORDER BY b.sort,b.id""", (code,)))
                flags = dict_rows(con.execute("SELECT * FROM flags WHERE assembly_code=? AND resolved=0 ORDER BY id", (code,)))
                files = dict_rows(con.execute("SELECT * FROM files WHERE assembly_code=? ORDER BY id DESC", (code,)))
                parents = dict_rows(con.execute("SELECT DISTINCT a.code,a.name FROM bom_lines b JOIN assemblies a "
                                                "ON a.code=b.assembly_code WHERE b.part_key=? ORDER BY a.code", (code,)))
                revisions = dict_rows(con.execute("SELECT id,revision,ts,summary FROM bom_revisions WHERE assembly_code=? "
                                                  "ORDER BY id DESC", (code,)))
                cycle_error = ""
                try:
                    materials = explode_bom(con, code)
                except ValueError as exc:
                    materials, cycle_error = [], str(exc)
                material_cost = sum((cost_aud(con, row["unit_cost"], row["currency"]) or 0) * row["qty"]
                                    for row in materials)
                labour = cost_aud(con, float(assembly["labour_hours"] or 0) *
                                  float(assembly["labour_rate"] or 0), assembly["labour_currency"]) or 0
                other = sum(cost_aud(con, row["amount"], row["currency"]) or 0 for row in dict_rows(
                    con.execute("SELECT amount,currency FROM assembly_other_costs WHERE assembly_code=?", (code,))))
                return _api_json(self, {"assembly": dict(assembly), "bom": bom, "flags": flags, "files": files,
                                        "parents": parents, "revisions": revisions,
                                        "pending_changes": pending_bom_changes(con, code),
                                        "checks": bom_check(con, code),
                                        "cycle_error": cycle_error,
                                        "other_costs": dict_rows(con.execute(
                                            "SELECT * FROM assembly_other_costs WHERE assembly_code=? ORDER BY id", (code,))),
                                        "cost": {"material": material_cost, "labour": labour, "other": other}})
            if path == "/api/parts":
                query = f"%{qs.get('q', '')}%"
                rows = dict_rows(con.execute("""SELECT p.*,c.unit_cost,c.currency FROM parts p LEFT JOIN part_costs c
                    ON c.id=(SELECT id FROM part_costs pc WHERE pc.part_key=p.key ORDER BY COALESCE(pc.date,'') DESC,pc.id DESC LIMIT 1)
                    WHERE upper(p.key) NOT LIKE 'ASM-%' AND upper(p.key) NOT LIKE 'KIT-%'
                    AND (p.key LIKE ? OR p.part_number LIKE ? OR p.description LIKE ? OR p.g_number LIKE ?)
                    ORDER BY p.key LIMIT 1000""", (query, query, query, query)))
                for part in rows:
                    part["has_image"] = product_image_available(con, part["key"])
                    part["description_conflicts"] = [row["issue"] for row in con.execute(
                        """SELECT issue FROM flags WHERE resolved=0 AND issue LIKE 'Description conflict:%'
                           AND item IN (?,?) ORDER BY id""", (part.get("g_number") or "", part["key"]))]
                return _api_json(self, {"parts": rows})
            if path.startswith("/api/part/"):
                key = unquote(path[len("/api/part/"):])
                part = con.execute("SELECT * FROM parts WHERE key=?", (key,)).fetchone()
                if not part:
                    return _api_json(self, {"error": "part not found"}, 404)
                return _api_json(self, {"part": dict(part),
                    "costs": dict_rows(con.execute("SELECT * FROM part_costs WHERE part_key=? ORDER BY COALESCE(date,'') DESC,id DESC", (key,))),
                    "where_used": dict_rows(con.execute("SELECT DISTINCT a.code,a.name FROM bom_lines b JOIN assemblies a "
                        "ON a.code=b.assembly_code WHERE b.part_key=? ORDER BY a.code", (key,)))})
            if path.startswith("/api/revision/"):
                revision_id = number(path.rsplit("/", 1)[-1])
                row = con.execute("SELECT * FROM bom_revisions WHERE id=?", (revision_id,)).fetchone()
                if not row:
                    return _api_json(self, {"error": "revision snapshot not found"}, 404)
                return _api_json(self, {"revision": dict(row), "snapshot": json.loads(row["snapshot_json"])})
            if path == "/api/orders":
                return _api_json(self, {"orders": dict_rows(con.execute("SELECT * FROM orders ORDER BY id DESC"))})
            if path == "/api/data":
                edits = dict_rows(con.execute("SELECT * FROM edits ORDER BY id DESC LIMIT 100"))
                raw_all = sorted((p.name for p in RAW.iterdir() if not p.name.startswith(".preview_")),
                                 reverse=True) if RAW.is_dir() else []
                raw = raw_all if qs.get("show_all") == "1" else raw_all[:10]
                image_folder, drawing_folder = ensure_watch_folders(con)
                return _api_json(self, {"edits": edits, "raw": raw, "raw_total": len(raw_all),
                    "raw_limited": len(raw_all) > len(raw), "assemblies": dict_rows(
                    con.execute("SELECT code FROM assemblies ORDER BY code")),
                    "watch": {"images_folder": str(image_folder), "drawings_folder": str(drawing_folder)},
                    "unmatched_files": unmatched_folder_files(con)})
            if path == "/api/app-settings":
                image_folder, drawing_folder = ensure_watch_folders(con)
                return _api_json(self, {"data_dir": str(DATA), "config_path": str(CONFIG_PATH),
                                        "images_folder": str(image_folder), "drawings_folder": str(drawing_folder),
                                        "one_pc_at_a_time": "Use one PC at a time with OneDrive or network storage."})
            if path == "/api/costing":
                return _api_json(self, {"assemblies": dict_rows(con.execute("SELECT code FROM assemblies ORDER BY code")),
                                        "fx": dict_rows(con.execute("SELECT * FROM fx ORDER BY currency")),
                                        "destinations": dict_rows(con.execute("SELECT * FROM destinations ORDER BY id")),
                                        "assembly_dest": dict_rows(con.execute("SELECT * FROM assembly_dest ORDER BY assembly_code,dest_id")),
                                        "parts": dict_rows(con.execute("SELECT key,part_number,g_number,description,classification "
                                                                      "FROM parts ORDER BY key")),
                                        "settings": cost_settings(con),
                                        "destination_overrides": dict_rows(con.execute(
                                            "SELECT destination,key,value FROM destination_overrides "
                                            "ORDER BY destination,key")),
                                        "hs_duty": dict_rows(con.execute(
                                            "SELECT destination,hs_code,duty_pct FROM hs_duty "
                                            "ORDER BY destination,hs_code")),
                                        "fx_usd": dict_rows(con.execute("SELECT * FROM fx_usd ORDER BY currency"))})
            if path == "/api/cost-flow":
                code = clean(qs.get("code"))
                scope = clean(qs.get("scope")) or "part"
                destination = clean(qs.get("destination")).upper() or "AU"
                result = evaluate_cost_product(con, code, scope, destination)
                if scope == "assembly":
                    try:
                        bom_rollup = evaluate_cost_product(con, code, "assembly_bom", destination)
                    except ValueError as exc:
                        bom_rollup = {"landed_usd": None, "unpriced": True, "missing_reason": str(exc)}
                    result["china_price_usd"] = None if result.get("fallback_from_bom") else result.get("po_value_usd")
                    result["bom_rollup_usd"] = None if "No BOM" in (bom_rollup.get("missing_reason") or "") \
                        else bom_rollup.get("landed_usd")
                    result["bom_rollup_unpriced"] = bom_rollup.get("unpriced")
                    result["no_bom"] = "No BOM" in (bom_rollup.get("missing_reason") or "")
                elif scope == "assembly_bom":
                    try:
                        china = evaluate_cost_product(con, code, "assembly", destination)
                    except ValueError:
                        china = {}
                    result["china_price_usd"] = china.get("po_value_usd") if not china.get("fallback_from_bom") else None
                    result["bom_rollup_usd"] = None if "No BOM" in (result.get("missing_reason") or "") \
                        else result.get("landed_usd")
                    result["bom_rollup_unpriced"] = result.get("unpriced")
                    result["no_bom"] = "No BOM" in (result.get("missing_reason") or "")
                return _api_json(self, {"result": result,
                                        "flow": get_cost_flow(con, result.get("calculated_scope", result["scope"]),
                                                              destination),
                                        "settings": cost_settings(con, destination, result.get("origin", "CN")),
                                        "product_duties": dict_rows(con.execute(
                                            "SELECT destination,duty_pct FROM product_dest_duty "
                                            "WHERE product_code=? ORDER BY destination", (code,))),
                                        "fx": _cost_fx(con)})
            if path == "/api/cost-impact":
                key = clean(qs.get("part"))
                if not con.execute("SELECT 1 FROM parts WHERE key=?", (key,)).fetchone():
                    return _api_json(self, {"error": "part not found"}, 404)
                return _api_json(self, {"where_used": part_where_used_costs(
                    con, key, clean(qs.get("destination")).upper() or "AU")})
            if path == "/api/cost-dashboard":
                kind = clean(qs.get("kind")).lower() or "part"
                if kind not in ("part", "assembly", "kit"):
                    return _api_json(self, {"error": "kind must be part, assembly, or kit"}, 400)
                destination = clean(qs.get("destination")).upper() or "AU"
                rows = cost_dashboard_rows(con, kind, destination, qs.get("below_target") == "1",
                                           qs.get("unpriced") == "1")
                return _api_json(self, {"rows": rows, "kind": kind, "destination": destination,
                                        "europe_rates_unset": destination == "EU" and not con.execute(
                                            "SELECT 1 FROM destination_overrides WHERE destination='EU' LIMIT 1"
                                        ).fetchone(),
                                        "groups": sorted({row.get(qs.get("group_by", "")) or "Unassigned"
                                                          for row in rows}) if qs.get("group_by") in
                                        ("classification", "supplier") else []})
            if path == "/api/costing/order":
                order = json.loads(qs.get("order", "{}"))
                units = sum(max(number(quantity, 0) or 0, 0) for quantity in order.values())
                if units <= 0:
                    return _api_json(self, {"error": "order has no positive quantity"}, 400)
                destination_value = clean(qs.get("destination"))
                destination_id = number(destination_value)
                destination = con.execute("SELECT * FROM destinations WHERE id=?", (destination_id,)).fetchone() \
                    if destination_id is not None else None
                if not destination:
                    destination_name = {"AU": "Australia", "EU": "Europe", "US": "USA"}.get(
                        destination_value.upper())
                    destination = con.execute("SELECT * FROM destinations WHERE name=?",
                                              (destination_name,)).fetchone() if destination_name else None
                if not destination:
                    destination = con.execute("SELECT * FROM destinations ORDER BY id LIMIT 1").fetchone()
                if not destination:
                    return _api_json(self, {"error": "destination not found"}, 404)
                fx = {row["currency"]: row["rate_to_aud"] for row in con.execute("SELECT * FROM fx")}
                exploded_lines, other_costs, labor_by_currency = [], [], {}
                flow_total_usd, flow_missing = 0.0, []
                for code, quantity in order.items():
                    quantity = max(number(quantity, 0) or 0, 0)
                    if not quantity:
                        continue
                    assembly = con.execute("SELECT type FROM assemblies WHERE code=?", (code,)).fetchone()
                    if not assembly:
                        flow_missing.append(f"{code}: assembly not found")
                        continue
                    record = con.execute("SELECT * FROM assemblies WHERE code=?", (code,)).fetchone()
                    for line in explode_bom(con, code):
                        line = dict(line)
                        line["qty"] = (number(line.get("qty"), 0) or 0) * quantity / units
                        exploded_lines.append(line)
                    labor_amount = (number(record["labour_hours"], 0) or 0) * \
                        (number(record["labour_rate"], 0) or 0) * quantity / units
                    if labor_amount:
                        currency = clean(record["labour_currency"] or "AUD").upper()
                        labor_by_currency[currency] = labor_by_currency.get(currency, 0) + labor_amount
                    for cost in dict_rows(con.execute(
                            "SELECT name,amount,currency FROM assembly_other_costs WHERE assembly_code=?", (code,))):
                        other_costs.append({**cost, "amount": (number(cost.get("amount"), 0) or 0) * quantity / units})
                    scope = "kit" if clean(assembly["type"]).upper() == "KIT" else "assembly"
                    try:
                        flow_result = evaluate_cost_product(con, code, scope, "AU")
                    except ValueError as exc:
                        flow_missing.append(f"{code}: {exc}")
                        continue
                    if flow_result.get("local_supply"):
                        continue
                    if flow_result["landed_usd"] is None or flow_result["unpriced"]:
                        flow_missing.append(f"{code}: {flow_result['missing_reason']}")
                    else:
                        flow_total_usd += quantity * flow_result["landed_usd"]
                if len(labor_by_currency) == 1:
                    labor_currency, labor_rate = next(iter(labor_by_currency.items()))
                    labor_hours, labor_amount = 1, labor_rate
                else:
                    labor_hours, labor_amount, labor_currency = 0, 0, "AUD"
                    other_costs.extend({"name": "Labour", "amount": amount, "currency": currency}
                                       for currency, amount in labor_by_currency.items())
                result = landed_cost(exploded_lines=exploded_lines, fx=fx,
                                     fx_buffer_pct=float(destination["fx_buffer_pct"] or 0),
                                     labour_hours=labor_hours, labour_rate=labor_amount,
                                     labour_currency=labor_currency, other_costs=other_costs,
                                     destination=dict(destination), units=units)
                result["order_total"] = result["lines"]["landed"] * units
                missing = flow_missing + [f"{line.get('part_key') or '(unknown)'}: {line['missing_reason']}"
                                          for line in result["missing_prices"]]
                usd_fx = _cost_fx(con)
                return _api_json(self, {"units": units, "total_landed_usd": flow_total_usd
                                        if not flow_missing else None,
                                        "total_landed_aud": flow_total_usd / (usd_fx.get("AUD") or 1)
                                        if not flow_missing else None, "missing": missing, "result": result})
            match = re.fullmatch(r"/api/costing/(.+)", path)
            if match:
                code = unquote(match.group(1)).upper()
                assembly = con.execute("SELECT * FROM assemblies WHERE code=?", (code,)).fetchone()
                if not assembly:
                    return _api_json(self, {"error": "assembly not found"}, 404)
                dest_id = number(qs.get("destination"))
                destination = con.execute("SELECT * FROM destinations WHERE id=?",
                                           (dest_id,)).fetchone() if dest_id else con.execute(
                                               "SELECT * FROM destinations ORDER BY id LIMIT 1").fetchone()
                if not destination:
                    return _api_json(self, {"error": "destination not found"}, 404)
                fx = {row["currency"]: row["rate_to_aud"] for row in con.execute("SELECT * FROM fx")}
                association = con.execute("SELECT * FROM assembly_dest WHERE assembly_code=? AND dest_id=?",
                                          (code, destination["id"])).fetchone()
                costs = dict_rows(con.execute("SELECT * FROM assembly_other_costs WHERE assembly_code=?", (code,)))
                result = landed_cost(exploded_lines=explode_bom(con, code), fx=fx,
                                     fx_buffer_pct=destination["fx_buffer_pct"] or 0,
                                     labour_hours=assembly["labour_hours"] or 0, labour_rate=assembly["labour_rate"] or 0,
                                     labour_currency=assembly["labour_currency"] or "AUD", other_costs=costs,
                                     destination=dict(destination), units=number(qs.get("units"), 1),
                                     duty_pct_override=association["duty_pct_override"] if association else None,
                                     current_sell_price=association["current_sell_price"] if association else None)
                return _api_json(self, {"result": result, "destination": dict(destination)})
            if path.startswith("/api/files/"):
                ident = number(path.rsplit("/", 1)[-1])
                row = con.execute("SELECT * FROM files WHERE id=?", (ident,)).fetchone()
                if row and (DATA / row["stored_path"]).is_file():
                    return self.send_bytes((DATA / row["stored_path"]).read_bytes(), Path(row["filename"]).name,
                                           "application/octet-stream")
                return _api_json(self, {"error": "file not found"}, 404)
            return _api_json(self, {"error": "not found"}, 404)
        except Exception as exc:
            return _api_json(self, {"error": f"{type(exc).__name__}: {exc}"},
                             400 if isinstance(exc, ValueError) else 500)
        finally:
            con.close()

    def do_POST(self):
        if not self._validate_mutation():
            return
        parsed = urlparse(self.path)
        path = parsed.path
        con = db()
        try:
            if path in ("/api/import/preview", "/api/files", "/api/fusion/compare", "/api/images/import"):
                fields, upload = self.multipart()
                if not upload:
                    return _api_json(self, {"error": "no file uploaded"}, 400)
                name, content = upload
                suffix = Path(name).suffix.lower()
                if path == "/api/images/import":
                    try:
                        return _api_json(self, preview_image_upload(name, content, con))
                    except (ValueError, zipfile.BadZipFile) as exc:
                        return _api_json(self, {"error": str(exc)}, 400)
                if path == "/api/fusion/compare":
                    code = clean(fields.get("assembly_code")).upper()
                    if not con.execute("SELECT 1 FROM assemblies WHERE code=?", (code,)).fetchone():
                        return _api_json(self, {"error": "choose an existing assembly first"}, 400)
                    return _api_json(self, {"differences": fusion_compare(con, code, name, content)})
                if path == "/api/files":
                    code = clean(fields.get("assembly_code")).upper()
                    kind = clean(fields.get("kind")) or "Other"
                    if not con.execute("SELECT 1 FROM assemblies WHERE code=?", (code,)).fetchone():
                        return _api_json(self, {"error": "choose an existing assembly first"}, 400)
                    folder = FILES / re.sub(r"[^A-Za-z0-9_.-]", "_", code)
                    folder.mkdir(parents=True, exist_ok=True)
                    stored = folder / f"{uuid.uuid4().hex[:8]}_{name}"
                    stored.write_bytes(content)
                    sha = hashlib.sha256(content).hexdigest()
                    cur = con.execute("INSERT INTO files(assembly_code,kind,filename,stored_path,revision,uploaded,sha256) "
                                      "VALUES(?,?,?,?,?,?,?)", (code, kind, name, str(stored.relative_to(DATA)),
                                      con.execute("SELECT revision FROM assemblies WHERE code=?", (code,)).fetchone()[0],
                                      now(), sha))
                    con.commit()
                    return _api_json(self, {"ok": True, "id": cur.lastrowid})
                if suffix not in (".xlsx", ".xlsm", ".csv"):
                    return _api_json(self, {"error": "Choose an .xlsx, .xlsm, or .csv file."}, 400)
                DATA.mkdir(parents=True, exist_ok=True)
                temp = DATA / f".preview_{uuid.uuid4().hex}{suffix}"
                temp.write_bytes(content)
                mode = detect_import_mode(temp, clean(fields.get("mode")) or "workbook")
                if mode == "prices":
                    result = preview_prices(temp, con)
                    result["filename"] = name
                    PREVIEWS[result["preview_id"]]["path"] = str(temp)
                    PREVIEWS[result["preview_id"]]["filename"] = name
                    return _api_json(self, result)
                if mode == "part_register":
                    result = preview_register_workbook(temp, con)
                    result["filename"] = name
                    PREVIEWS[result["preview_id"]]["filename"] = name
                    return _api_json(self, result)
                if mode == "cost_workbook":
                    result = preview_cost_workbook(temp, con)
                    result["filename"] = name
                    PREVIEWS[result["preview_id"]]["filename"] = name
                    return _api_json(self, result)
                if mode == "master_data":
                    result = preview_master_workbook(temp, con)
                    result["filename"] = name
                    PREVIEWS[result["preview_id"]]["filename"] = name
                    return _api_json(self, result)
                result = preview_import(temp, con, mode, clean(fields.get("assembly_code")))
                result["filename"] = name
                PREVIEWS[result["preview_id"]]["path"] = str(temp)
                PREVIEWS[result["preview_id"]]["filename"] = name
                return _api_json(self, result)
            body = self.body()
            if path == "/api/images/commit":
                return _api_json(self, commit_image_upload(clean(body.get("preview_id")), con))
            if path == "/api/app-settings":
                updated = {}
                for key in ("images_folder", "drawings_folder"):
                    if key in body:
                        folder = str(Path(clean(body[key])).expanduser().resolve())
                        Path(folder).mkdir(parents=True, exist_ok=True)
                        con.execute("""INSERT INTO settings(key,value) VALUES(?,?)
                            ON CONFLICT(key) DO UPDATE SET value=excluded.value""", (key, folder))
                        updated[key] = folder
                data_dir = None
                if body.get("data_dir"):
                    data_dir = write_data_dir_config(body["data_dir"], bool(body.get("copy_current")))
                con.commit()
                images_folder, drawings_folder = ensure_watch_folders(con)
                return _api_json(self, {"ok": True, "data_dir": data_dir or str(DATA),
                                        "images_folder": str(images_folder),
                                        "drawings_folder": str(drawings_folder),
                                        "restart_required": bool(data_dir), "updated": updated})
            if path == "/api/folders/refresh":
                try:
                    return _api_json(self, scan_watched_folders(con))
                except RuntimeError as exc:
                    return _api_json(self, {"error": str(exc)}, 503)
            if path == "/api/folder-import/preview":
                source = Path(clean(body.get("path"))).expanduser().resolve()
                scanned = con.execute("SELECT result FROM folder_scan WHERE path=?", (str(source),)).fetchone()
                try:
                    scan_result = json.loads(scanned["result"] or "{}") if scanned else {}
                except ValueError:
                    scan_result = {}
                image_folder, drawing_folder = ensure_watch_folders(con)
                if not scanned or not scan_result.get("unmatched") or not source.is_file() or \
                        source.parent != image_folder.resolve() and image_folder.resolve() not in source.parents and \
                        source.parent != drawing_folder.resolve() and drawing_folder.resolve() not in source.parents:
                    return _api_json(self, {"error": "File is not an unmatched watched-folder workbook."}, 400)
                if source.suffix.lower() not in (".xlsx", ".xlsm"):
                    return _api_json(self, {"error": "Only Excel workbooks can be imported here."}, 400)
                temp = DATA / f".preview_{uuid.uuid4().hex}{source.suffix.lower()}"
                shutil.copy2(source, temp)
                try:
                    mode = detect_import_mode(temp, "workbook")
                    if mode == "master_data":
                        result = preview_master_workbook(temp, con)
                    elif mode == "cost_workbook":
                        result = preview_cost_workbook(temp, con)
                    else:
                        return _api_json(self, {"error": "This is not a Master or cost workbook."}, 400)
                    result["filename"] = source.name
                    PREVIEWS[result["preview_id"]]["filename"] = source.name
                    return _api_json(self, result)
                finally:
                    temp.unlink(missing_ok=True)
            if path == "/api/folder-map":
                file_path = Path(clean(body.get("path"))).expanduser()
                code = clean(body.get("assembly_code")).upper()
                if not file_path.name or not con.execute("SELECT 1 FROM assemblies WHERE code=?", (code,)).fetchone():
                    return _api_json(self, {"error": "Choose a file and a valid assembly."}, 400)
                con.execute("""INSERT INTO folder_mappings(stem,assembly_code) VALUES(?,?)
                    ON CONFLICT(stem) DO UPDATE SET assembly_code=excluded.assembly_code""",
                            (file_path.stem, code))
                con.execute("DELETE FROM folder_scan WHERE path=?", (str(file_path.resolve()),))
                con.commit()
                return _api_json(self, {"ok": True, "assembly_code": code})
            if path == "/api/drawings/preview":
                code = clean(body.get("code")).upper()
                assembly = con.execute("SELECT revision FROM assemblies WHERE code=?", (code,)).fetchone()
                if not assembly:
                    return _api_json(self, {"error": "assembly not found"}, 404)
                pending = pending_bom_changes(con, code)
                revision = clean(body.get("revision")) or next_revision(assembly["revision"])
                if pending["count"] and revision == clean(assembly["revision"]):
                    return _api_json(self, {"error": "BOM changes are pending; choose a new revision before updating the drawing."}, 400)
                try:
                    result = update_drawing_pdf(con, code, int(number(body.get("file_id"), 0) or 0), revision,
                                                body.get("manual_table"), bool(body.get("highlight_changed")),
                                                clean(body.get("history_description")), clean(body.get("approved_by")))
                except RuntimeError as exc:
                    return _api_json(self, {"error": str(exc)}, 503)
                token = uuid.uuid4().hex
                file_row = con.execute("SELECT filename FROM files WHERE id=?", (body.get("file_id"),)).fetchone()
                DWG_PREVIEWS[token] = {"code": code, "file_id": body.get("file_id"), "revision": revision,
                                       "pdf": result["pdf"], "metadata": result["metadata"],
                                       "warnings": result["warnings"], "bom_hash": assembly_bom_hash(con, code),
                                       "description": clean(body.get("history_description")),
                                       "original_filename": file_row["filename"] if file_row else "Drawing.pdf"}
                return _api_json(self, {"token": token, "revision": revision,
                                        "before_png": result["before_png"], "after_png": result["after_png"],
                                        "warnings": result["warnings"]})
            if path == "/api/drawings/confirm":
                token = clean(body.get("token"))
                preview = DWG_PREVIEWS.get(token)
                if not preview:
                    return _api_json(self, {"error": "drawing preview expired; generate it again"}, 404)
                if assembly_bom_hash(con, preview["code"]) != preview["bom_hash"]:
                    return _api_json(self, {"error": "BOM changed during preview; generate a new drawing preview."}, 409)
                assembly = con.execute("SELECT revision FROM assemblies WHERE code=?", (preview["code"],)).fetchone()
                if not assembly:
                    return _api_json(self, {"error": "assembly not found"}, 404)
                revision = preview["revision"]
                pending = pending_bom_changes(con, preview["code"])
                if clean(assembly["revision"]) != revision:
                    record_edit(con, "assemblies", preview["code"], "revision", assembly["revision"], revision)
                    con.execute("UPDATE assemblies SET revision=? WHERE code=?", (revision, preview["code"]))
                    write_snapshot(con, preview["code"], revision,
                                   pending["summary"] or f"Drawing update to Rev {revision}")
                folder = FILES / re.sub(r"[^A-Za-z0-9_.-]", "_", preview["code"])
                folder.mkdir(parents=True, exist_ok=True)
                original = Path(preview["original_filename"]).stem
                base = re.sub(r"\s+REV(?:ISION)?\s+.*$", "", original, flags=re.IGNORECASE).strip() or original
                safe_revision = re.sub(r"[^A-Za-z0-9_.-]+", "_", revision).strip("._") or "Unrevised"
                filename = f"{base} REV {safe_revision}.pdf"
                stored = folder / f"{uuid.uuid4().hex[:8]}_{filename}"
                stored.write_bytes(preview["pdf"])
                sha = hashlib.sha256(preview["pdf"]).hexdigest()
                cursor = con.execute("INSERT INTO files(assembly_code,kind,filename,stored_path,revision,uploaded,sha256) "
                                     "VALUES(?,?,?,?,?,?,?)",
                                     (preview["code"], "Drawing", filename, str(stored.relative_to(DATA)),
                                      revision, now(), sha))
                for table in preview["metadata"]:
                    geometry = table["geometry"]
                    con.execute("INSERT OR REPLACE INTO dwg_tables(file_id,page,x0,y0,x1,y1,header_rows,columns_json,revhist_json) "
                                "VALUES(?,?,?,?,?,?,?,?,?)",
                                (cursor.lastrowid, table["page"], *geometry["bbox"],
                                 int(geometry.get("header_index", 0)) + 1,
                                 json.dumps(geometry, ensure_ascii=False),
                                 json.dumps(table.get("revhist", {}), ensure_ascii=False)))
                con.commit()
                DWG_PREVIEWS.pop(token, None)
                return _api_json(self, {"ok": True, "file_id": cursor.lastrowid,
                                        "filename": filename, "revision": revision,
                                        "warnings": preview["warnings"]})
            if path == "/api/import/commit":
                pending = PREVIEWS.get(body["preview_id"], {})
                source = pending.get("path")
                result = commit_master_workbook(body["preview_id"], con) if pending.get("mode") == "master_data" \
                    else commit_cost_workbook(body["preview_id"], con) if pending.get("mode") == "cost_workbook" \
                    else commit_register_workbook(body["preview_id"], con) if pending.get("mode") == "part_register" \
                    else commit_import(body["preview_id"], body.get("assemblies"), con)
                if source and Path(source).name.startswith(".preview_"):
                    Path(source).unlink(missing_ok=True)
                return _api_json(self, result)
            if path == "/api/prices/commit":
                pending = PREVIEWS.get(body["preview_id"], {})
                source = pending.get("path")
                result = commit_prices(body["preview_id"], con)
                if source and Path(source).name.startswith(".preview_"):
                    Path(source).unlink(missing_ok=True)
                return _api_json(self, result)
            if path == "/api/cost-flow":
                scope = clean(body.get("scope")).lower()
                destination = clean(body.get("destination")).upper()
                blocks = body.get("blocks")
                valid_types = {"exw", "paint", "markup", "fx", "labour", "packaging", "tooling", "freight_kg",
                               "pct_of", "checkpoint", "children", "kit_labour", "fixed", "multiply"}
                if scope not in ("part", "kit", "assembly", "assembly_bom") or \
                        destination not in ("AU", "US", "EU") or \
                        not isinstance(blocks, list) or any(not isinstance(block, dict) or
                        block.get("type") not in valid_types or not isinstance(block.get("params", {}), dict)
                        for block in blocks):
                    return _api_json(self, {"error": "invalid flow"}, 400)
                normalized = [{"id": clean(block.get("id")) or uuid.uuid4().hex[:10],
                               "type": block["type"], "label": clean(block.get("label")) or block["type"],
                               "enabled": bool(block.get("enabled", True)), "params": block.get("params", {})}
                              for block in blocks]
                con.execute("""INSERT INTO cost_flows(scope,destination,blocks_json,updated) VALUES(?,?,?,?)
                    ON CONFLICT(scope,destination) DO UPDATE SET blocks_json=excluded.blocks_json,updated=excluded.updated""",
                            (scope, destination, json.dumps(normalized), now()))
                con.commit()
                return _api_json(self, {"ok": True, "flow": normalized})
            if path == "/api/cost-override":
                code = clean(body.get("code")).upper()
                scope = clean(body.get("scope")).lower()
                checkpoint = clean(body.get("checkpoint"))
                if checkpoint not in ("PO value", "Landed", "Total landed") or scope not in \
                        ("part", "kit", "assembly", "assembly_bom"):
                    return _api_json(self, {"error": "invalid checkpoint override"}, 400)
                if scope == "part":
                    exists = con.execute("SELECT 1 FROM parts WHERE key=?", (body.get("code"),)).fetchone()
                    product_scope = "part"
                else:
                    row = con.execute("SELECT type FROM assemblies WHERE code=?", (code,)).fetchone()
                    exists = row
                    product_scope = "kit" if row and clean(row["type"]).upper() == "KIT" else "assembly"
                if not exists:
                    return _api_json(self, {"error": "product not found"}, 404)
                con.execute("""INSERT INTO cost_override_choices(product_scope,product_code,checkpoint,use_calculated)
                    VALUES(?,?,?,?) ON CONFLICT(product_scope,product_code,checkpoint)
                    DO UPDATE SET use_calculated=excluded.use_calculated""",
                    (product_scope, body.get("code"), checkpoint, int(bool(body.get("use_calculated")))))
                con.commit()
                return _api_json(self, {"ok": True})
            if path == "/api/cost-setting":
                key = clean(body.get("key"))
                if key not in COST_SETTINGS_DEFAULTS:
                    return _api_json(self, {"error": "setting is not editable"}, 400)
                destination = clean(body.get("destination")).upper()
                origin = clean(body.get("origin")).upper()
                value = clean(body.get("value"))
                if key != "approver_initials" and number(value) is None:
                    return _api_json(self, {"error": "setting value must be numeric"}, 400)
                if destination:
                    if origin:
                        if destination not in ("AU", "US", "EU"):
                            return _api_json(self, {"error": "unknown destination"}, 400)
                        destination = f"{origin}>{destination}"
                    elif ">" in destination:
                        route_origin, route_destination = destination.rsplit(">", 1)
                        if not route_origin or route_destination not in ("AU", "US", "EU"):
                            return _api_json(self, {"error": "unknown destination route"}, 400)
                    elif destination not in ("AU", "US", "EU"):
                        return _api_json(self, {"error": "unknown destination"}, 400)
                    con.execute("INSERT INTO destination_overrides(destination,key,value) VALUES(?,?,?) "
                                "ON CONFLICT(destination,key) DO UPDATE SET value=excluded.value",
                                (destination, key, value))
                else:
                    con.execute("INSERT INTO cost_settings(key,value) VALUES(?,?) "
                                "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, value))
                con.commit()
                return _api_json(self, {"ok": True})
            if path == "/api/hs-duty":
                destination = clean(body.get("destination")).upper()
                hs_code = clean(body.get("hs_code"))
                duty_pct = number(body.get("duty_pct"))
                if destination not in ("AU", "US", "EU") or not hs_code or duty_pct is None or duty_pct < 0:
                    return _api_json(self, {"error": "destination, HS code, and non-negative duty are required"}, 400)
                con.execute("""INSERT INTO hs_duty(destination,hs_code,duty_pct) VALUES(?,?,?)
                    ON CONFLICT(destination,hs_code) DO UPDATE SET duty_pct=excluded.duty_pct""",
                    (destination, hs_code, duty_pct))
                con.commit()
                return _api_json(self, {"ok": True})
            if path == "/api/product-duty":
                product_code = clean(body.get("product_code"))
                destination = clean(body.get("destination")).upper()
                duty_pct = number(body.get("duty_pct"))
                exists = con.execute("SELECT 1 FROM parts WHERE key=?", (product_code,)).fetchone() or \
                    con.execute("SELECT 1 FROM assemblies WHERE code=?", (product_code,)).fetchone()
                if not exists or destination not in ("AU", "US", "EU"):
                    return _api_json(self, {"error": "product or destination not found"}, 404)
                if duty_pct is None:
                    con.execute("DELETE FROM product_dest_duty WHERE product_code=? AND destination=?",
                                (product_code, destination))
                elif duty_pct < 0:
                    return _api_json(self, {"error": "duty must be non-negative"}, 400)
                else:
                    con.execute("""INSERT INTO product_dest_duty(product_code,destination,duty_pct) VALUES(?,?,?)
                        ON CONFLICT(product_code,destination) DO UPDATE SET duty_pct=excluded.duty_pct""",
                        (product_code, destination, duty_pct))
                con.commit()
                return _api_json(self, {"ok": True})
            if path == "/api/fx-usd":
                currency = clean(body.get("currency")).upper()
                rate = number(body.get("usd_per_unit"))
                if not re.fullmatch(r"[A-Z]{3}", currency) or rate is None or rate < 0:
                    return _api_json(self, {"error": "invalid USD FX rate"}, 400)
                con.execute("""INSERT INTO fx_usd(currency,usd_per_unit,updated) VALUES(?,?,?)
                    ON CONFLICT(currency) DO UPDATE SET usd_per_unit=excluded.usd_per_unit,
                    updated=excluded.updated""", (currency, rate, now()))
                con.commit()
                return _api_json(self, {"ok": True})
            if path == "/api/cost-input":
                scope = clean(body.get("scope")).lower()
                code, field = clean(body.get("code")), clean(body.get("field"))
                if scope == "part":
                    table, key_column = "parts", "key"
                    allowed = {"exw_cny", "tool_cny", "moq", "labour_hours", "packaging_usd", "weight_kg",
                               "hs_code", "duty_exempt", "web_rrp_aud", "po_value_usd_override",
                               "landed_usd_override", "landed_checkpoint_usd_override", "cost_notes",
                               "tool_usd_override", "tool_unit_usd_override", "markup_cny_override",
                               "exw_usd_override", "freight_usd_override", "origin", "origin_currency",
                               "origin_cost"}
                elif scope in ("kit", "assembly"):
                    table, key_column = "assemblies", "code"
                    allowed = {"labour_cny", "packaging_usd", "weight_kg", "hs_code", "web_rrp_aud",
                               "reference_landed_usd", "labour_hours", "origin", "origin_currency",
                               "origin_cost", "paint_hours", "paint_rate_cny", "paint_material_cny",
                               "paint_tools_cny"}
                else:
                    return _api_json(self, {"error": "invalid costing scope"}, 400)
                if field not in allowed:
                    return _api_json(self, {"error": "cost input is not editable"}, 400)
                value = body.get("value")
                numeric = {"exw_cny", "tool_cny", "moq", "labour_hours", "packaging_usd", "weight_kg",
                           "duty_exempt", "web_rrp_aud", "po_value_usd_override", "landed_usd_override",
                           "landed_checkpoint_usd_override", "labour_cny", "reference_landed_usd",
                           "tool_usd_override", "tool_unit_usd_override", "markup_cny_override",
                           "exw_usd_override", "freight_usd_override", "origin_cost", "paint_hours",
                           "paint_rate_cny", "paint_material_cny", "paint_tools_cny"}
                if field in numeric:
                    value = number(value) if clean(value) else None
                elif field in ("origin", "origin_currency"):
                    value = clean(value).upper()
                if not con.execute(f"SELECT 1 FROM {table} WHERE {key_column}=?", (code,)).fetchone():
                    return _api_json(self, {"error": "product not found"}, 404)
                before = {}
                if scope == "part":
                    before = {row["code"]: row.get("landed_usd") for row in
                              part_where_used_costs(con, code, "AU")}
                con.execute(f"UPDATE {table} SET {field}=? WHERE {key_column}=?", (value, code))
                impacts = []
                if scope == "part":
                    for row in part_where_used_costs(con, code, "AU"):
                        previous, current = before.get(row["code"]), row.get("landed_usd")
                        impacts.append({**row, "previous_landed_usd": previous,
                                        "delta_usd": current - previous
                                        if current is not None and previous is not None else None})
                con.commit()
                return _api_json(self, {"ok": True, "where_used_impact": impacts})
            if path == "/api/partsfinder/preview":
                result = import_partsfinder(body["path"], con)
                return _api_json(self, result)
            if path == "/api/part-cost":
                key = clean(body.get("part_key"))
                if not con.execute("SELECT 1 FROM parts WHERE key=?", (key,)).fetchone():
                    return _api_json(self, {"error": "part not found"}, 404)
                cur = insert_part_cost(con, key, number(body.get("unit_cost"), 0),
                                       clean(body.get("currency")).upper() or "AUD",
                                       clean(body.get("supplier")), number(body.get("moq")),
                                       body.get("date"), "Manual", clean(body.get("note")))
                after = con.execute("SELECT * FROM part_costs WHERE id=?", (cur.lastrowid,)).fetchone()
                record_snapshot_edit(con, "part_costs", cur.lastrowid, "created", None, after)
                con.commit()
                return _api_json(self, {"ok": True, "id": cur.lastrowid})
            match = re.fullmatch(r"/api/part-cost/(\d+)/delete", path)
            if match:
                row = con.execute("SELECT * FROM part_costs WHERE id=?", (match.group(1),)).fetchone()
                if row:
                    record_edit(con, "part_costs", row["id"], "deleted", json.dumps(dict(row)), None)
                    con.execute("DELETE FROM part_costs WHERE id=?", (match.group(1),))
                con.commit()
                return _api_json(self, {"ok": True})
            if path == "/api/order/combined":
                order = {clean(k).upper(): number(v, 0) for k, v in body.get("order", {}).items()}
                combined, total, missing, per_assembly, assembly_totals, assembly_meta, missing_details = \
                    {}, 0.0, set(), {}, {}, {}, {}
                for code, order_qty in order.items():
                    assembly = con.execute("SELECT revision FROM assemblies WHERE code=?", (code,)).fetchone()
                    if assembly:
                        assembly_meta[code] = {"revision": assembly["revision"],
                                               "bom_hash": assembly_bom_hash(con, code),
                                               "quantity": order_qty}
                    for line in explode_bom(con, code):
                        qty = line["qty"] * order_qty
                        row = combined.setdefault(line["part_key"], {"part_key": line["part_key"], "line": line,
                            "qty": 0, "used": []})
                        row["qty"] += qty
                        row["used"].append(f"{code} {line['qty']:g}×{order_qty:g}={line['qty'] * order_qty:g}")
                        per_assembly.setdefault(code, []).append({**line, "qty": hardware_qty(
                            qty, line["part_key"], line.get("classification"), number(body.get("overage"), 0) or 0),
                            "used": f"{code} {line['qty']:g}×{order_qty:g}={qty:g}"})
                lines = []
                for row in combined.values():
                    line = row["line"]
                    part = con.execute("SELECT classification FROM parts WHERE key=?", (row["part_key"],)).fetchone()
                    row["qty"] = hardware_qty(row["qty"], row["part_key"],
                                              part["classification"] if part else None,
                                              number(body.get("overage"), 0) or 0)
                    cost = line["unit_cost"]
                    currency = clean(line["currency"]).upper() or "AUD"
                    rate = con.execute("SELECT rate_to_aud FROM fx WHERE currency=?", (currency,)).fetchone()
                    unit_aud = (cost * float(rate[0]) if cost is not None and rate and
                                (currency == "AUD" or float(rate[0] or 0)) else None)
                    extension = row["qty"] * unit_aud if unit_aud is not None else None
                    if extension is None:
                        missing.add(row["part_key"])
                        reason = f"No price for {row['part_key']}" if cost is None else f"No FX rate for {currency}"
                        missing_details[row["part_key"]] = reason
                    else:
                        total += extension
                    lines.append({"section": line["section"], "part_number": line["part_number"],
                                  "g_number": line["g_number"], "description": line["description"],
                                  "material": line["material"], "supplier": line["supplier"],
                                  "qty": row["qty"], "used": "; ".join(row["used"]),
                                  "unit_cost_aud": unit_aud, "ext_cost": extension})
                for code, rows in per_assembly.items():
                    assembly_totals[code] = 0.0
                    for row in rows:
                        row["unit_cost_aud"] = cost_aud(con, row["unit_cost"], row["currency"])
                        row["ext_cost"] = (row["qty"] * row["unit_cost_aud"]
                                           if row["unit_cost_aud"] is not None else None)
                        if row["ext_cost"] is None:
                            currency = clean(row["currency"]).upper() or "AUD"
                            row["missing_reason"] = "No price recorded" if row["unit_cost"] is None else \
                                f"No FX rate for {currency}"
                        if row["ext_cost"] is not None:
                            assembly_totals[code] += row["ext_cost"]
                lines.sort(key=lambda x: (x["section"] or "BUILD", x["part_number"] or "", x["description"] or ""))
                return _api_json(self, {"lines": lines, "per_assembly": per_assembly,
                                        "assembly_totals": assembly_totals,
                                        "assembly_meta": assembly_meta, "total": total, "missing": len(missing),
                                        "missing_detail": [{"part_key": key, "reason": reason}
                                                           for key, reason in sorted(missing_details.items())]})
            if path == "/api/bom-check/ignore":
                findings = body.get("findings")
                if not isinstance(findings, list):
                    findings = [body]
                if not findings or any(not isinstance(finding, dict) for finding in findings):
                    return _api_json(self, {"error": "code, check, and message are required"}, 400)
                accepted = accept_bom_findings(con, findings, clean(body.get("note")))
                if not accepted:
                    return _api_json(self, {"error": "no valid findings to accept"}, 400)
                con.commit()
                return _api_json(self, {"ok": True, "accepted": accepted})
            if path == "/api/bom-check/revision":
                code = clean(body.get("code")).upper()
                revision = clean(body.get("revision")).upper()
                if not con.execute("SELECT 1 FROM assemblies WHERE code=?", (code,)).fetchone() or not revision:
                    return _api_json(self, {"error": "assembly and drawing revision are required"}, 400)
                previous = set_bom_revision_from_drawing(con, code, revision)
                con.commit()
                return _api_json(self, {"ok": True, "previous": previous, "revision": revision})
            if path == "/api/bom-check/unignore":
                con.execute('DELETE FROM check_ignores WHERE code=? AND item=? AND "check"=? AND message=?',
                            (clean(body.get("code")).upper(), clean(body.get("item")),
                             clean(body.get("check")), clean(body.get("message"))))
                con.commit()
                return _api_json(self, {"ok": True})
            if path == "/api/orders":
                ref = clean(body.get("ref"))
                cur = con.execute("INSERT INTO orders(ref,created,lines_json,notes) VALUES(?,?,?,?)",
                                  (ref, now(), json.dumps(body.get("order", {})), clean(body.get("notes"))))
                con.commit()
                return _api_json(self, {"ok": True, "id": cur.lastrowid})
            if path == "/api/data/export":
                return self.send_bytes(workbook_export(con), "AssemblyBuilder.xlsx",
                                       "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
            if path == "/api/order/export":
                order = body.get("order", {})
                ref = clean(body.get("ref")) or "Order"
                recipient = clean(body.get("recipient")) or "China"
                payload = order_workbook(con, order, number(body.get("overage"), 0) or 0, ref, recipient)
                record_issues(con, order, ref, recipient)
                safe_ref = re.sub(r"[^A-Za-z0-9_-]+", "_", ref).strip("_") or "Order"
                return self.send_bytes(payload, f"PB-Order_{safe_ref}_{datetime.now():%Y-%m-%d}.xlsx",
                                       "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
            if path == "/api/order/pack":
                order = body.get("order", {})
                ref = clean(body.get("ref")) or "Order"
                recipient = clean(body.get("recipient")) or "China"
                overage = number(body.get("overage"), 0) or 0
                payload = order_pack(con, order, ref, overage, recipient)
                record_issues(con, order, ref, recipient)
                safe_ref = re.sub(r"[^A-Za-z0-9_-]+", "_", ref).strip("_") or "Order"
                return self.send_bytes(payload, f"PB-Order_{safe_ref}_{datetime.now():%Y-%m-%d}.zip",
                                       "application/zip")
            if path == "/api/field":
                table, rowid, field, value = body.get("table"), body.get("id"), body.get("field"), body.get("value")
                allowed = {"assemblies": {"name", "type", "revision", "drawing_ref", "notes", "labour_hours",
                    "labour_rate", "labour_currency", "active"},
                    "bom_lines": {"item", "qty", "part_number_raw", "description", "material", "section", "notes",
                                  "sort"},
                    "part_costs": {"unit_cost", "currency", "supplier", "moq", "note"},
                    "assembly_other_costs": {"name", "amount", "currency"},
                    "parts": {"part_number", "g_number", "description", "material", "classification", "supplier",
                              "supplier_type", "hs_code", "weight_kg", "suggested_code", "notes"}}
                if table not in allowed or field not in allowed[table]:
                    return _api_json(self, {"error": "field is not editable"}, 400)
                col = "code" if table == "assemblies" else "key" if table == "parts" else "id"
                row = con.execute(f"SELECT * FROM {table} WHERE {col}=?", (rowid,)).fetchone()
                if not row:
                    return _api_json(self, {"error": "record not found"}, 404)
                old = row[field]
                if field in ("qty", "labour_hours", "labour_rate", "weight_kg", "unit_cost", "moq", "amount"):
                    value = number(value, 0)
                if table == "parts" and field in ("part_number", "description"):
                    part_number = value if field == "part_number" else row["part_number"]
                    description = value if field == "description" else row["description"]
                    new_key = part_key(part_number, description)
                    if new_key != row["key"]:
                        collision = con.execute("SELECT 1 FROM parts WHERE key=?", (new_key,)).fetchone()
                        if collision:
                            issue = f"Part key change from {row['key']} to {new_key} conflicts with an existing part."
                            for used in con.execute("SELECT DISTINCT assembly_code FROM bom_lines WHERE part_key=?",
                                                    (row["key"],)):
                                con.execute("INSERT INTO flags(assembly_code,item,issue) VALUES(?,?,?)",
                                            (used["assembly_code"], row["key"], issue))
                            con.commit()
                            return _api_json(self, {"error": issue}, 409)
                        record_edit(con, table, new_key, field, old, value)
                        con.execute(f"UPDATE parts SET key=?,{field}=?,updated=? WHERE key=?",
                                    (new_key, value, now(), row["key"]))
                        if field == "part_number":
                            con.execute("UPDATE bom_lines SET part_key=?,part_number_raw=? WHERE part_key=?",
                                        (new_key, part_number, row["key"]))
                        else:
                            con.execute("UPDATE bom_lines SET part_key=? WHERE part_key=?", (new_key, row["key"]))
                        con.execute("UPDATE part_costs SET part_key=? WHERE part_key=?", (new_key, row["key"]))
                        con.commit()
                        return _api_json(self, {"ok": True, "key": new_key, "key_changed": True})
                if table == "bom_lines" and field in ("part_number_raw", "description"):
                    pn = value if field == "part_number_raw" else row["part_number_raw"]
                    desc = value if field == "description" else row["description"]
                    new_key = part_key(pn, desc)
                    if field == "part_number_raw":
                        resolved_key = upsert_bom_part(con, row["assembly_code"],
                                                       {**dict(row), "part_number_raw": pn, "description": desc},
                                                       new_key)
                        con.execute("UPDATE bom_lines SET part_number_raw=?,part_key=? WHERE id=?",
                                    (value, resolved_key, rowid))
                        after = con.execute("SELECT * FROM bom_lines WHERE id=?", (rowid,)).fetchone()
                        record_snapshot_edit(con, table, rowid, field, old, after)
                        con.commit()
                        return _api_json(self, {"ok": True})
                if table not in ("bom_lines", "part_costs", "assembly_other_costs"):
                    record_edit(con, table, rowid, field, old, value)
                con.execute(f"UPDATE {table} SET {field}=? WHERE {col}=?", (value, rowid))
                if table == "bom_lines" and field == "description":
                    new_key = part_key(row["part_number_raw"], value)
                    resolved_key = upsert_bom_part(con, row["assembly_code"],
                                                   {**dict(row), "description": value}, new_key)
                    con.execute("UPDATE bom_lines SET part_key=? WHERE id=?", (resolved_key, rowid))
                if table in ("bom_lines", "part_costs", "assembly_other_costs"):
                    after = con.execute(f"SELECT * FROM {table} WHERE {col}=?", (rowid,)).fetchone()
                    record_snapshot_edit(con, table, rowid, field, old, after)
                if table == "parts":
                    con.execute("UPDATE parts SET updated=? WHERE key=?", (now(), rowid))
                con.commit()
                return _api_json(self, {"ok": True, "key": rowid})
            if path == "/api/assembly":
                code = clean(body.get("code")).upper()
                if not code:
                    return _api_json(self, {"error": "assembly code is required"}, 400)
                con.execute("INSERT INTO assemblies(code,name,type,revision,drawing_ref,notes) VALUES(?,?,?,?,?,?)",
                            (code, clean(body.get("name")) or code, clean(body.get("type")).upper() or "ASSEMBLY",
                             clean(body.get("revision")), clean(body.get("drawing_ref")), clean(body.get("notes"))))
                record_edit(con, "assemblies", code, "created", None, code)
                write_snapshot(con, code, summary="Assembly created")
                con.commit()
                return _api_json(self, {"ok": True})
            match = re.fullmatch(r"/api/assembly/([^/]+)/bump", path)
            if match:
                code = unquote(match.group(1)).upper()
                row = con.execute("SELECT revision FROM assemblies WHERE code=?", (code,)).fetchone()
                if not row:
                    return _api_json(self, {"error": "assembly not found"}, 404)
                current = clean(row["revision"])
                revision = next_revision(current)
                record_edit(con, "assemblies", code, "revision", row["revision"], revision)
                con.execute("UPDATE assemblies SET revision=? WHERE code=?", (revision, code))
                write_snapshot(con, code, revision, clean(body.get("summary")) or "Revision bumped")
                con.commit()
                return _api_json(self, {"ok": True, "revision": revision})
            match = re.fullmatch(r"/api/assembly/([^/]+)/duplicate", path)
            if match:
                oldcode, newcode = unquote(match.group(1)).upper(), clean(body.get("code")).upper()
                old = con.execute("SELECT * FROM assemblies WHERE code=?", (oldcode,)).fetchone()
                if not old or not newcode:
                    return _api_json(self, {"error": "source assembly and new code are required"}, 400)
                con.execute("INSERT INTO assemblies(code,name,type,revision,drawing_ref,notes,labour_hours,labour_rate,labour_currency) "
                            "VALUES(?,?,?,?,?,?,?,?,?)", (newcode, old["name"] + " variant", old["type"], old["revision"],
                            old["drawing_ref"], old["notes"], old["labour_hours"], old["labour_rate"], old["labour_currency"]))
                record_edit(con, "assemblies", newcode, "created", None, oldcode)
                for row in con.execute("SELECT * FROM bom_lines WHERE assembly_code=?", (oldcode,)).fetchall():
                    con.execute("INSERT INTO bom_lines(assembly_code,item,qty,part_key,part_number_raw,description,material,section,notes,sort) "
                                "VALUES(?,?,?,?,?,?,?,?,?,?)", (newcode, row["item"], row["qty"], row["part_key"],
                                row["part_number_raw"], row["description"], row["material"], row["section"], row["notes"], row["sort"]))
                write_snapshot(con, newcode, summary=f"Duplicated from {oldcode}")
                con.commit()
                return _api_json(self, {"ok": True})
            if path == "/api/bom/line":
                code = clean(body.get("assembly_code")).upper()
                cur = con.execute("INSERT INTO bom_lines(assembly_code,item,qty,section,sort) VALUES(?,?,?,?,?)",
                                  (code, clean(body.get("item")), number(body.get("qty"), 1), "BUILD",
                                   con.execute("SELECT COALESCE(MAX(sort),-1)+1 FROM bom_lines WHERE assembly_code=?",
                                               (code,)).fetchone()[0]))
                after = con.execute("SELECT * FROM bom_lines WHERE id=?", (cur.lastrowid,)).fetchone()
                record_snapshot_edit(con, "bom_lines", cur.lastrowid, "created", None, after)
                con.commit()
                return _api_json(self, {"ok": True, "id": cur.lastrowid})
            if path == "/api/other-cost":
                code = clean(body.get("assembly_code")).upper()
                cur = con.execute("INSERT INTO assembly_other_costs(assembly_code,name,amount,currency) VALUES(?,?,?,?)",
                                  (code, clean(body.get("name")), number(body.get("amount"), 0),
                                   clean(body.get("currency")).upper() or "AUD"))
                after = con.execute("SELECT * FROM assembly_other_costs WHERE id=?", (cur.lastrowid,)).fetchone()
                record_snapshot_edit(con, "assembly_other_costs", cur.lastrowid, "created", None, after)
                con.commit()
                return _api_json(self, {"ok": True, "id": cur.lastrowid})
            match = re.fullmatch(r"/api/other-cost/(\d+)/delete", path)
            if match:
                row = con.execute("SELECT * FROM assembly_other_costs WHERE id=?", (match.group(1),)).fetchone()
                if row:
                    record_edit(con, "assembly_other_costs", row["id"], "deleted", json.dumps(dict(row)), None)
                    con.execute("DELETE FROM assembly_other_costs WHERE id=?", (row["id"],))
                    con.commit()
                return _api_json(self, {"ok": True})
            match = re.fullmatch(r"/api/bom/(\d+)/delete", path)
            if match:
                row = con.execute("SELECT * FROM bom_lines WHERE id=?", (match.group(1),)).fetchone()
                if row:
                    record_edit(con, "bom_lines", row["id"], "deleted", json.dumps(dict(row)), None)
                    con.execute("DELETE FROM bom_lines WHERE id=?", (row["id"],))
                    con.commit()
                return _api_json(self, {"ok": True})
            match = re.fullmatch(r"/api/bom/(\d+)/move", path)
            if match:
                line = con.execute("SELECT * FROM bom_lines WHERE id=?", (match.group(1),)).fetchone()
                if line:
                    rows = con.execute("SELECT id,sort FROM bom_lines WHERE assembly_code=? ORDER BY sort,id",
                                        (line["assembly_code"],)).fetchall()
                    order = [dict(row) for row in rows]
                    current_index = next(i for i, row in enumerate(order) if row["id"] == line["id"])
                    target_index = min(max(current_index + int(number(body.get("delta"), 0) or 0), 0),
                                       len(order) - 1)
                    if target_index != current_index:
                        first, second = order[current_index], order[target_index]
                        con.execute("UPDATE bom_lines SET sort=? WHERE id=?", (second["sort"], first["id"]))
                        con.execute("UPDATE bom_lines SET sort=? WHERE id=?", (first["sort"], second["id"]))
                        first_after = con.execute("SELECT * FROM bom_lines WHERE id=?", (first["id"],)).fetchone()
                        second_after = con.execute("SELECT * FROM bom_lines WHERE id=?", (second["id"],)).fetchone()
                        record_snapshot_edit(con, "bom_lines", first["id"], "sort", first["sort"], first_after)
                        record_snapshot_edit(con, "bom_lines", second["id"], "sort", second["sort"], second_after)
                    con.commit()
                return _api_json(self, {"ok": True})
            match = re.fullmatch(r"/api/flag/(\d+)/resolve", path)
            if match:
                con.execute("UPDATE flags SET resolved=1,resolved_note=? WHERE id=?",
                            (clean(body.get("note")), match.group(1)))
                con.commit()
                return _api_json(self, {"ok": True})
            match = re.fullmatch(r"/api/files/(\d+)/delete", path)
            if match:
                row = con.execute("SELECT stored_path FROM files WHERE id=?", (match.group(1),)).fetchone()
                if row:
                    (DATA / row["stored_path"]).unlink(missing_ok=True)
                    con.execute("DELETE FROM dwg_tables WHERE file_id=?", (match.group(1),))
                    con.execute("DELETE FROM files WHERE id=?", (match.group(1),))
                    con.commit()
                return _api_json(self, {"ok": True})
            if path == "/api/fx":
                currency = clean(body.get("currency")).upper()
                if not currency:
                    return _api_json(self, {"error": "currency is required"}, 400)
                rate = 1 if currency == "AUD" else number(body.get("rate_to_aud"), 0)
                con.execute("INSERT INTO fx(currency,rate_to_aud,date) VALUES(?,?,?) ON CONFLICT(currency) "
                            "DO UPDATE SET rate_to_aud=excluded.rate_to_aud,date=excluded.date",
                            (currency, rate, clean(body.get("date"))))
                con.commit()
                return _api_json(self, {"ok": True})
            if path == "/api/assembly-dest":
                code, destination_id = clean(body.get("assembly_code")).upper(), number(body.get("dest_id"))
                if not con.execute("SELECT 1 FROM assemblies WHERE code=?", (code,)).fetchone():
                    return _api_json(self, {"error": "assembly not found"}, 404)
                fields = {"duty_pct_override", "hs_code", "current_sell_price"}
                allowed = fields | {"assembly_code", "dest_id"}
                if any(key not in allowed for key in body):
                    return _api_json(self, {"error": "unknown assembly destination field"}, 400)
                con.execute("INSERT OR IGNORE INTO assembly_dest(assembly_code,dest_id) VALUES(?,?)",
                            (code, destination_id))
                values = {k: (number(v) if k != "hs_code" else v) for k, v in body.items() if k in fields}
                if values:
                    con.execute(f"UPDATE assembly_dest SET {','.join(f'{k}=?' for k in values)} "
                                "WHERE assembly_code=? AND dest_id=?", (*values.values(), code, destination_id))
                con.commit()
                return _api_json(self, {"ok": True})
            if path == "/api/destination":
                con.execute("INSERT INTO destinations(name,currency,customs_basis) VALUES(?,?,?)",
                            (clean(body.get("name")) or "Destination", clean(body.get("currency")) or "AUD",
                             clean(body.get("customs_basis")) or "FOB"))
                con.commit()
                return _api_json(self, {"ok": True})
            match = re.fullmatch(r"/api/destination/(\d+)", path)
            if match:
                allowed = {"name", "currency", "freight_per_unit", "freight_per_shipment", "insurance_pct",
                    "customs_basis", "duty_pct", "fees_per_shipment", "local_delivery_per_unit", "gst_vat_pct",
                    "gst_recoverable", "contingency_pct", "fx_buffer_pct", "target_margin_pct"}
                if any(key not in allowed for key in body):
                    return _api_json(self, {"error": "unknown destination field"}, 400)
                values = {k: (number(v, 0) if k not in ("name", "currency", "customs_basis") else v)
                          for k, v in body.items()}
                con.execute(f"UPDATE destinations SET {','.join(f'{k}=?' for k in values)} WHERE id=?",
                            (*values.values(), match.group(1)))
                con.commit()
                return _api_json(self, {"ok": True})
            match = re.fullmatch(r"/api/edits/(\d+)/undo", path)
            if match:
                edit = con.execute("SELECT * FROM edits WHERE id=? AND undone=0", (match.group(1),)).fetchone()
                if not edit:
                    return _api_json(self, {"error": "edit not found or already undone"}, 404)
                table, keycol = edit["tbl"], "code" if edit["tbl"] == "assemblies" else "key" if edit["tbl"] == "parts" else "id"
                snapshot_tables = {"part_costs", "bom_lines", "assembly_other_costs"}
                if table in snapshot_tables:
                    current = con.execute(f"SELECT * FROM {table} WHERE {keycol}=?", (edit["row_id"],)).fetchone()
                    if edit["field"] == "deleted":
                        if current:
                            return _api_json(self, {"error": "row changed since; undo not possible"}, 409)
                    else:
                        try:
                            expected = json.loads(edit["new"])
                        except (TypeError, json.JSONDecodeError):
                            expected = None
                        if not current or not isinstance(expected, dict) or any(
                                key not in current.keys() or current[key] != value
                                for key, value in expected.items()):
                            return _api_json(self, {"error": "row changed since; undo not possible"}, 409)
                if table == "parts" and edit["field"] in ("part_number", "description"):
                    row = con.execute("SELECT * FROM parts WHERE key=?", (edit["row_id"],)).fetchone()
                    if row:
                        con.execute(f"UPDATE parts SET {edit['field']}=?,updated=? WHERE key=?",
                                    (edit["old"], now(), edit["row_id"]))
                        changed = con.execute("SELECT * FROM parts WHERE key=?", (edit["row_id"],)).fetchone()
                        new_key = part_key(changed["part_number"], changed["description"])
                        if new_key != edit["row_id"]:
                            con.execute("UPDATE parts SET key=? WHERE key=?", (new_key, edit["row_id"]))
                            con.execute("UPDATE bom_lines SET part_key=? WHERE part_key=?",
                                        (new_key, edit["row_id"]))
                            con.execute("UPDATE part_costs SET part_key=? WHERE part_key=?",
                                        (new_key, edit["row_id"]))
                elif table in ("assemblies", "parts", "bom_lines", "part_costs", "assembly_other_costs") \
                        and edit["field"] not in ("created", "deleted"):
                    con.execute(f"UPDATE {table} SET {edit['field']}=? WHERE {keycol}=?",
                                (edit["old"], edit["row_id"]))
                elif table == "bom_lines" and edit["field"] == "deleted":
                    values = json.loads(edit["old"])
                    cols = list(values)
                    con.execute(f"INSERT INTO bom_lines({','.join(cols)}) VALUES({','.join('?' for _ in cols)})",
                                [values[k] for k in cols])
                elif table == "bom_lines" and edit["field"] == "created":
                    con.execute("DELETE FROM bom_lines WHERE id=?", (edit["row_id"],))
                elif table == "assemblies" and edit["field"] == "created":
                    con.execute("DELETE FROM bom_lines WHERE assembly_code=?", (edit["row_id"],))
                    con.execute("DELETE FROM assembly_other_costs WHERE assembly_code=?", (edit["row_id"],))
                    con.execute("DELETE FROM bom_revisions WHERE assembly_code=?", (edit["row_id"],))
                    con.execute("DELETE FROM flags WHERE assembly_code=?", (edit["row_id"],))
                    con.execute("DELETE FROM assemblies WHERE code=?", (edit["row_id"],))
                elif table == "assembly_other_costs" and edit["field"] == "created":
                    con.execute("DELETE FROM assembly_other_costs WHERE id=?", (edit["row_id"],))
                elif table == "assembly_other_costs" and edit["field"] == "deleted":
                    values = json.loads(edit["old"])
                    cols = list(values)
                    con.execute(f"INSERT INTO assembly_other_costs({','.join(cols)}) VALUES({','.join('?' for _ in cols)})",
                                [values[k] for k in cols])
                elif table == "part_costs" and edit["field"] == "created":
                    con.execute("DELETE FROM part_costs WHERE id=?", (edit["row_id"],))
                elif table == "part_costs" and edit["field"] == "deleted":
                    values = json.loads(edit["old"])
                    cols = list(values)
                    con.execute(f"INSERT INTO part_costs({','.join(cols)}) VALUES({','.join('?' for _ in cols)})",
                                [values[k] for k in cols])
                if table == "bom_lines" and edit["field"] in ("part_number_raw", "description"):
                    row = con.execute("SELECT part_number_raw,description FROM bom_lines WHERE id=?",
                                      (edit["row_id"],)).fetchone()
                    if row:
                        con.execute("UPDATE bom_lines SET part_key=? WHERE id=?",
                                    (part_key(row["part_number_raw"], row["description"]), edit["row_id"]))
                con.execute("UPDATE edits SET undone=1 WHERE id=?", (edit["id"],))
                con.commit()
                return _api_json(self, {"ok": True})
            if path == "/api/flush":
                if body.get("confirm") != "DELETE":
                    return _api_json(self, {"error": "type DELETE to confirm"}, 400)
                for table in ("part_costs", "parts", "assemblies", "assembly_other_costs", "bom_lines",
                              "bom_revisions", "edits", "files", "flags", "orders", "assembly_dest",
                              "issues", "dwg_tables", "check_ignores"):
                    con.execute(f"DELETE FROM {table}")
                con.execute("DELETE FROM fx WHERE currency!='AUD'")
                con.execute("DELETE FROM destinations")
                for name, basis in (("Australia", "FOB"), ("Europe", "CIF"), ("USA", "FOB")):
                    con.execute("INSERT INTO destinations(name,currency,customs_basis) VALUES(?,?,?)",
                                (name, "AUD", basis))
                con.commit()
                if RAW.exists():
                    shutil.rmtree(RAW)
                if FILES.exists():
                    shutil.rmtree(FILES)
                if EXPORTS.exists():
                    shutil.rmtree(EXPORTS)
                for temp in DATA.glob(".preview_*"):
                    temp.unlink(missing_ok=True)
                PREVIEWS.clear()
                DWG_PREVIEWS.clear()
                return _api_json(self, {"ok": True})
            return _api_json(self, {"error": "not found"}, 404)
        except (ValueError, KeyError, json.JSONDecodeError) as exc:
            return _api_json(self, {"error": str(exc)}, 400)
        except Exception as exc:
            return _api_json(self, {"error": f"{type(exc).__name__}: {exc}"}, 500)
        finally:
            con.close()


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="PartsBender Assembly Builder")
    parser.add_argument("--host", default="127.0.0.1", help="Bind address (0.0.0.0 shares on the LAN)")
    parser.add_argument("--no-browser", action="store_true", help="Do not open a browser automatically")
    parser.add_argument("--port", type=int, default=PORT)
    args = parser.parse_args(argv)
    for folder in (DATA, RAW, FILES, EXPORTS, IMAGES):
        folder.mkdir(parents=True, exist_ok=True)
    con = db()
    scan_watched_folders(con)
    con.close()
    server = ThreadingHTTPServer((args.host, args.port), Handler)
    url = f"http://127.0.0.1:{args.port}/"
    print(f"PB Assembly Builder\n  data folder: {DATA}\n  open {url}  (Ctrl+C to stop)", flush=True)
    if not args.no_browser:
        threading.Timer(0.8, lambda: webbrowser.open(url)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
