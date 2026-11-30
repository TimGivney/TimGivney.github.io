#!/usr/bin/env python3
"""PartsBender Assembly Builder — a local BOM purchasing and costing tool."""
from __future__ import annotations

import argparse
import base64
import csv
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
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter


PORT = int(os.environ.get("ASSEMBLYBUILDER_PORT", "8766"))
MAX_UPLOAD = 200 * 2**20
BASE = Path(sys.executable).resolve().parent if getattr(sys, "frozen", False) else Path(__file__).resolve().parent
RES = Path(getattr(sys, "_MEIPASS", BASE))
LOGO = RES / "logo.png"
if not LOGO.exists():
    LOGO = BASE.parent / "partsfinder" / "logo.png"
DEFAULT_DATA_NAME = "AssemblyBuilder_data" if getattr(sys, "frozen", False) and sys.platform != "win32" \
    else "AssemblyBuilder"
DATA = Path(os.environ.get("ASSEMBLYBUILDER_DATA_DIR", str(BASE / DEFAULT_DATA_NAME))).expanduser()
DB_PATH = DATA / "assemblies.db"
RAW = DATA / "raw"
FILES = DATA / "files"
EXPORTS = DATA / "exports"
PREVIEWS: dict[str, dict] = {}
DWG_PREVIEWS: dict[str, dict] = {}


def configure_data_dir(path: str | Path) -> None:
    """Set a data folder explicitly (used by tests and portable deployments)."""
    global DATA, DB_PATH, RAW, FILES, EXPORTS
    DATA = Path(path)
    DB_PATH = DATA / "assemblies.db"
    RAW = DATA / "raw"
    FILES = DATA / "files"
    EXPORTS = DATA / "exports"


SCHEMA = """
CREATE TABLE IF NOT EXISTS parts (
 key TEXT PRIMARY KEY, part_number TEXT, g_number TEXT, description TEXT, material TEXT,
 classification TEXT, supplier TEXT, supplier_type TEXT, hs_code TEXT, weight_kg REAL,
 suggested_code TEXT, notes TEXT, updated TEXT);
CREATE TABLE IF NOT EXISTS part_costs (
 id INTEGER PRIMARY KEY, part_key TEXT, unit_cost REAL, currency TEXT, supplier TEXT,
 moq REAL, date TEXT, source TEXT, note TEXT, quote_date_raw TEXT);
CREATE TABLE IF NOT EXISTS assemblies (
 code TEXT PRIMARY KEY, name TEXT, type TEXT NOT NULL DEFAULT 'ASSEMBLY', revision TEXT,
 drawing_ref TEXT, notes TEXT, labour_hours REAL DEFAULT 0, labour_rate REAL DEFAULT 0,
 labour_currency TEXT DEFAULT 'AUD', active INTEGER DEFAULT 1);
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
"""


def db(path: str | Path | None = None) -> sqlite3.Connection:
    folder = Path(path).parent if path else DATA
    folder.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(path or DB_PATH, check_same_thread=False)
    con.row_factory = sqlite3.Row
    con.executescript(SCHEMA)
    # Additive upgrades for databases created by earlier Assembly Builder versions.
    additions = {
        "parts": {"suggested_code": "TEXT", "updated": "TEXT"},
        "part_costs": {"quote_date_raw": "TEXT"},
        "assemblies": {"labour_hours": "REAL DEFAULT 0", "labour_rate": "REAL DEFAULT 0",
                       "labour_currency": "TEXT DEFAULT 'AUD'", "active": "INTEGER DEFAULT 1"},
        "bom_lines": {"section": "TEXT DEFAULT 'BUILD'", "notes": "TEXT", "sort": "INTEGER DEFAULT 0"},
        "destinations": {"fx_buffer_pct": "REAL DEFAULT 0", "target_margin_pct": "REAL DEFAULT 0"},
        "issues": {"drawing_file_id": "INTEGER", "drawing_sha256": "TEXT",
                   "pack_file_id": "INTEGER", "pack_sha256": "TEXT"},
    }
    for table, columns in additions.items():
        present = {row[1] for row in con.execute(f"PRAGMA table_info({table})")}
        for column, declaration in columns.items():
            if column not in present:
                con.execute(f"ALTER TABLE {table} ADD COLUMN {column} {declaration}")
    for row in con.execute("SELECT id,date,quote_date_raw FROM part_costs"):
        normalized = parse_date(row["date"])
        if normalized and normalized != row["date"]:
            con.execute("UPDATE part_costs SET quote_date_raw=COALESCE(quote_date_raw,date),date=? WHERE id=?",
                        (normalized, row["id"]))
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
    con.commit()
    return con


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
    PREVIEWS[preview_id] = {"path": str(path), "parsed": parsed, "result": result, "mode": mode}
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


def upsert_bom_part(con: sqlite3.Connection, assembly_code: str, line: dict, key: str) -> None:
    if not key or con.execute("SELECT 1 FROM assemblies WHERE code=?", (key,)).fetchone():
        return
    existing = con.execute("SELECT description FROM parts WHERE key=?", (key,)).fetchone()
    if existing:
        return
    upsert_part(con, {"key": key, "part_number": line.get("part_number_raw"), "g_number": "",
                      "description": clean(line.get("description")), "material": line.get("material"), "classification": "",
                      "supplier": "", "supplier_type": "", "hs_code": "", "weight_kg": None,
                      "suggested_code": "", "notes": ""})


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
    raw_path = None
    source = Path(pending["path"])
    if source.exists():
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
            for line in parsed["bom"][code]:
                key = line["part_key"]
                if key in (set(parsed["assemblies"]) | set(parsed["bom"])) or \
                        con.execute("SELECT 1 FROM assemblies WHERE code=?", (key,)).fetchone():
                    continue
                upsert_bom_part(con, code, line, key)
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
    if source.is_file() and source.suffix.lower() in (".xlsx", ".xlsm", ".csv"):
        RAW.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, RAW / f"{datetime.now():%Y%m%d-%H%M%S}_{pending.get('filename', source.name)}")
    con.commit()
    PREVIEWS.pop(preview_id, None)
    return {"ok": True, "imported": len(prices)}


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


def latest_file_revision(con: sqlite3.Connection, code: str, kind: str) -> dict | None:
    row = con.execute("""SELECT * FROM files WHERE assembly_code=?
                         AND upper(replace(kind,'_',' '))=?
                         ORDER BY COALESCE(uploaded,'') DESC,id DESC LIMIT 1""",
                      (code, kind.upper().replace("_", " "))).fetchone()
    if not row:
        return None
    result = dict(row)
    if kind.upper().replace("_", " ") == "DRAWING":
        result["revision"] = _drawing_revision(result)
    return result


def _drawing_revision(file_row: dict) -> str:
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


def bom_check(con: sqlite3.Connection, code: str | None = None, show_accepted: bool = False) -> list[dict]:
    assemblies = {row["code"]: dict(row) for row in con.execute("SELECT * FROM assemblies")}
    lines = dict_rows(con.execute("""SELECT b.*,p.g_number,p.suggested_code,p.supplier,p.description AS master_description
                                     FROM bom_lines b LEFT JOIN parts p ON p.key=b.part_key
                                     ORDER BY b.assembly_code,b.sort,b.id"""))
    lines_by_code: dict[str, list[dict]] = {}
    for line in lines:
        lines_by_code.setdefault(line["assembly_code"], []).append(line)
    findings: list[dict] = []

    def add(assembly_code, item, line_id, part_key_value, severity, check, message):
        findings.append({"code": assembly_code, "item": clean(item), "line_id": line_id,
                         "part_key": part_key_value, "severity": severity, "check": check, "message": message})

    cycles = _cycle_edges(con)
    shared: dict[str, list[dict]] = {}
    for line in lines:
        key = line.get("part_key")
        if key and line.get("description"):
            shared.setdefault(key, []).append(line)

    for assembly_code, assembly in assemblies.items():
        assembly_lines = lines_by_code.get(assembly_code, [])
        by_item: dict[str, list[dict]] = {}
        for line in assembly_lines:
            item = clean(line.get("item"))
            by_item.setdefault(item, []).append(line)
            if line.get("qty") is None or float(line["qty"]) <= 0:
                add(assembly_code, item, line["id"], line.get("part_key"), "red", "invalid_quantity",
                    f"Quantity must be greater than zero; found {line.get('qty')!r}.")
            if line["id"] in cycles:
                add(assembly_code, item, line["id"], line.get("part_key"), "red", "subassembly_cycle",
                    f"Subassembly cycle detected: {cycles[line['id']]}.")
            key = line.get("part_key") or ""
            if key and key not in assemblies and not key.startswith("HW:"):
                if not clean(line.get("g_number")):
                    add(assembly_code, item, line["id"], key, "amber", "missing_register_number",
                        f"{key} is not in the Register (G-Number is blank).")
            if key.startswith("HW:") and not clean(line.get("suggested_code")) and not clean(line.get("g_number")):
                add(assembly_code, item, line["id"], key, "info", "hardware_without_code",
                    "Hardware has no suggested code or G-Number.")
            price = latest_cost(con, key) if key else None
            if key and price is None:
                add(assembly_code, item, line["id"], key, "info", "missing_price", "No price is recorded.")
            elif price:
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
            add(assembly_code, flag["item"], None, None, "amber", "unresolved_flag", clean(flag["issue"]))
        is_kit = clean(assembly.get("type")).upper() == "KIT"
        drawing = latest_file_revision(con, assembly_code, "DRAWING")
        pack = latest_file_revision(con, assembly_code, "PRODUCTION PACK")
        revision = clean(assembly.get("revision"))
        if not is_kit:
            if not drawing:
                add(assembly_code, "", None, None, "amber", "missing_drawing", "No DRAWING file is attached.")
            elif clean(drawing.get("revision")) != revision:
                add(assembly_code, "", None, None, "red", "drawing_revision_mismatch",
                    f"BOM revision {revision or '(blank)'} differs from drawing revision "
                    f"{clean(drawing.get('revision')) or '(blank)'}.")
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


def dashboard_rows(con: sqlite3.Connection) -> list[dict]:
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
        result.append({"code": code, "name": assembly["name"], "type": assembly["type"],
                       "revision": revision, "drawing_rev": drawing_rev or None, "pack_rev": pack_rev or None,
                       "status": status, "pending": pending, "checks": counts, "missing_prices": missing_prices,
                       "last_issue": dict(last_issue) if last_issue else None, "resend_needed": resend,
                       "bom_hash": bom_hash, "cycle_error": cycle_error})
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
</style></head><body><header><img src="/logo.png" alt=""><div><h1>PB Assembly Builder</h1><small>Local BOM purchasing · costing · revision control</small></div><span class="spacer"></span><button onclick="toggleTheme()">☼ Theme</button></header><div class="layout"><nav id="nav"></nav><main id="app">Loading…</main></div><script>
const $=s=>document.querySelector(s), esc=s=>String(s??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
let tab='DASHBOARD',order=JSON.parse(localStorage.getItem('ab-order')||'{}'),currentAssembly='',previewId='',pricePreview='';
async function api(path,opts={}){if(opts.method&&opts.method!=='GET')opts.headers={...opts.headers,'X-PB-App':'1'};const r=await fetch('/api/'+path,opts);let d;if((r.headers.get('content-type')||'').includes('json'))d=await r.json();else d=await r.blob();if(!r.ok)throw Error(d.error||r.statusText);return d}
function json(method,obj){return {method,headers:{'Content-Type':'application/json','X-PB-App':'1'},body:JSON.stringify(obj)}}
function nav(){const tabs=['DASHBOARD','ORDER','BOM-CHECK','ASSEMBLIES','PARTS','COSTING','DATA'];$('#nav').innerHTML=tabs.map(x=>`<button class="tab ${x===tab?'active':''}" data-action="go" data-tab="${x}">${x==='BOM-CHECK'?'BOM CHECK':x}</button>`).join('')}
function go(t){tab=t;nav();render().catch(error)}
function error(e){$('#app').insertAdjacentHTML('afterbegin',`<div class="alert">${esc(e.message||e)}</div>`)}
function toggleTheme(){document.documentElement.dataset.theme=document.documentElement.dataset.theme==='dark'?'':'dark';localStorage.setItem('ab-theme',document.documentElement.dataset.theme)}
if(localStorage.getItem('ab-theme'))document.documentElement.dataset.theme=localStorage.getItem('ab-theme');
function fmt(v){return v==null?'—':Number(v).toFixed(2)}
async function render(){nav();if(tab==='DASHBOARD')return dashboardView();if(tab==='ORDER')return orderView();if(tab==='BOM-CHECK')return bomCheckView();if(tab==='ASSEMBLIES')return assemblyView();if(tab==='PARTS')return partsView();if(tab==='COSTING')return costingView();return dataView()}
async function dashboardView(){const d=await api('dashboard');$('#app').innerHTML=`<h2>DASHBOARD</h2><div class="toolbar"><button data-action="open-bom-check">Open BOM Check</button></div><div class="scroll"><table><thead><tr><th>Assembly / Kit</th><th>BOM rev</th><th>Drawing rev</th><th>Production pack rev</th><th>Alignment</th><th>Pending changes</th><th>BOM Check</th><th>Missing prices</th><th>Last issued</th><th>Resend</th></tr></thead><tbody>${d.assemblies.map(a=>`<tr><td><button data-action="open-assembly" data-code="${esc(a.code)}">${esc(a.code)}</button><br>${esc(a.name||'')}</td><td>${esc(a.revision||'—')}</td><td>${esc(a.drawing_rev||'—')}</td><td>${esc(a.pack_rev||'—')}</td><td><span class="status-pill status-${a.status==='green'?'green':'red'}">${a.status==='cycle'?'CYCLE':a.status==='green'?'ALIGNED':'NOT ALIGNED'}</span></td><td>${a.pending.count?`<button data-action="filter-check" data-code="${esc(a.code)}">${a.pending.count} changes since Rev ${esc(a.pending.revision||'—')}</button>`:'None'}</td><td>${['red','amber','info'].map(level=>`<button data-action="filter-check" data-code="${esc(a.code)}" data-severity="${level}">${level}: ${a.checks[level]||0}</button>`).join(' ')}</td><td><button data-action="filter-check" data-code="${esc(a.code)}" data-check="missing_price">${a.missing_prices}</button></td><td>${a.last_issue?`Rev ${esc(a.last_issue.revision||'—')} · ${esc(a.last_issue.ts)} · ${esc(a.last_issue.recipient||'')}`:'Never issued'}</td><td>${a.resend_needed?'<span class="status-pill status-red">RESEND NEEDED</span>':'—'}</td></tr>`).join('')||'<tr><td colspan="10" class="muted">No active assemblies. Import a workbook in DATA.</td></tr>'}</tbody></table></div>`}
async function bomCheckView(){const showAccepted=!!window.showAccepted,query=showAccepted?'?show_accepted=1':'',d=await api('bom-check'+query),findings=d.findings||[],codes=[...new Set(findings.map(x=>x.code))],checks=[...new Set(findings.map(x=>x.check))],severity=window.checkSeverity||'',check=window.checkType||'',code=window.checkCode||'';const visible=findings.filter(x=>(!severity||x.severity===severity)&&(!check||x.check===check)&&(!code||x.code===code));$('#app').innerHTML=`<h2>BOM Check</h2><div class="toolbar"><label>Assembly <select class="field" onchange="window.checkCode=this.value;bomCheckView()"><option value="">All</option>${codes.map(x=>`<option value="${esc(x)}" ${x===code?'selected':''}>${esc(x)}</option>`).join('')}</select></label><label>Severity <select class="field" onchange="window.checkSeverity=this.value;bomCheckView()"><option value="">All</option>${['red','amber','info'].map(x=>`<option ${x===severity?'selected':''}>${x}</option>`).join('')}</select></label><label>Check <select class="field" onchange="window.checkType=this.value;bomCheckView()"><option value="">All</option>${checks.map(x=>`<option value="${esc(x)}" ${x===check?'selected':''}>${esc(x.replaceAll('_',' '))}</option>`).join('')}</select></label><label><input type="checkbox" ${showAccepted?'checked':''} onchange="window.showAccepted=this.checked;bomCheckView()"> Show accepted</label></div><div class="scroll"><table><thead><tr><th>Severity</th><th>Assembly / item</th><th>Check</th><th>Finding</th><th>Action</th></tr></thead><tbody>${visible.map(f=>`<tr><td><span class="status-pill status-${f.severity}">${esc(f.severity)}</span></td><td><button data-action="finding-navigation" data-code="${esc(f.code)}" data-item="${esc(f.item)}" data-line-id="${f.line_id??''}" data-part-key="${esc(f.part_key||'')}">${esc(f.code)} · ${esc(f.item||'Assembly')}</button></td><td>${esc(f.check.replaceAll('_',' '))}</td><td>${esc(f.message)}</td><td>${f.ignored?`<button data-action="unaccept-finding" data-code="${esc(f.code)}" data-item="${esc(f.item)}" data-check="${esc(f.check)}" data-message="${esc(f.message)}">Unaccept</button>`:`<button data-action="accept-finding" data-code="${esc(f.code)}" data-item="${esc(f.item)}" data-check="${esc(f.check)}" data-message="${esc(f.message)}">Accept</button>`}</td></tr>`).join('')||'<tr><td colspan="5" class="muted">No findings match these filters.</td></tr>'}</tbody></table></div>`}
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
async function showLanded(code){const d=await api('costing/'+encodeURIComponent(code)+'?units='+($('#units')?.value||1)+'&destination='+$('#cost-destination').value);showCostResult(`Landed cost · ${code}`,d)}
async function showOrderCost(){const units=$('#order-units').checked?Object.values(order).reduce((a,b)=>a+Number(b),0):Number($('#units').value);const query=new URLSearchParams({order:JSON.stringify(order),units,destination:$('#cost-destination').value});const d=await api('costing/order?'+query.toString());showCostResult('Current order landed cost',d)}
async function saveAssemblyDest(code){await api('assembly-dest',json('POST',{assembly_code:code,dest_id:Number($('#cost-destination').value),duty_pct_override:$('#duty-override').value===''?null:Number($('#duty-override').value),hs_code:$('#hs-code').value,current_sell_price:$('#sell-price').value===''?null:Number($('#sell-price').value)}))}
function showCostResult(title,d){const missingText=d.result.missing_prices.map(x=>`${x.part_key||x.part_number||'Part'}: ${x.missing_reason}`).map(esc).join('<br>');$('#costresult').innerHTML=`<div class="card"><h3>${esc(title)}</h3><div class="scroll"><table><tr><th>Build-up line</th><th>AUD</th></tr>${Object.entries(d.result.lines).map(([k,v])=>`<tr><td>${esc(k.replaceAll('_',' '))}</td><td>${fmt(v)}</td></tr>`).join('')}</table></div>${d.result.units!==undefined?`<p>Per-unit landed cost: <b>AUD ${fmt(d.result.lines.landed)}</b> · Order total (${d.result.units} units): <b>AUD ${fmt(d.result.order_total)}</b></p>`:''}<p>${d.result.missing_prices.length} missing part prices · ${d.result.lines.landed_in_dest_currency==null?'No FX rate for destination currency':`Destination currency value: ${fmt(d.result.lines.landed_in_dest_currency)} ${esc(d.destination.currency)}`}</p>${missingText?`<div class="alert">${missingText}</div>`:''}</div>`}
async function saveFx(c,v){await api('fx',json('POST',{currency:c,rate_to_aud:Number(v)}))}
async function saveDest(id,k,v){await api('destination/'+id,json('POST',{[k]:v}))}
async function addFx(){const c=prompt('Currency code');if(c)await api('fx',json('POST',{currency:c.toUpperCase(),rate_to_aud:0}))}
async function addDestination(){const n=prompt('Destination name');if(n)await api('destination',json('POST',{name:n}))}
async function dataView(){const d=await api('data');$('#app').innerHTML=`<h2>DATA</h2><div class="split"><div class="card"><h3>Import workbook / CAD list</h3><p class="hint">Import always previews before committing. Empty database by default.</p><input type="file" id="importfile" accept=".xlsx,.xlsm,.csv"><div class="toolbar"><select id="importmode" class="field"><option value="workbook">Workbook</option><option value="cad">CAD parts list</option><option value="prices">Prices</option></select><select id="cadassembly" class="field">${d.assemblies.map(a=>`<option>${esc(a.code)}</option>`).join('')}</select><button class="primary" onclick="previewUpload()">Preview import</button></div><div id="preview" class="preview"></div></div><div class="card"><h3>Import prices from PartsFinder</h3><input id="pfpath" class="field" placeholder="Path to partsfinder.db" style="width:100%"><button onclick="previewPF()">Preview matched prices</button><div id="pfpreview"></div><h3>Export / safety</h3><button onclick="download('AssemblyBuilder.xlsx','data/export')">Export full workbook</button><p><button onclick="flushAll()">Flush all data</button></p></div></div><div class="card"><h3>Check Fusion BOM against master</h3><p>Read-only comparison. Differences are labelled “Fusion is out of date here”.</p><input type="file" id="fusion-file" accept=".xlsx,.xlsm,.csv"><select id="fusion-assembly" class="field">${d.assemblies.map(a=>`<option value="${esc(a.code)}">${esc(a.code)}</option>`).join('')}</select><button onclick="checkFusion()">Compare to master</button><div id="fusion-result"></div></div><div class="card"><h3>Recent changes · undo</h3>${d.edits.map(x=>`<p>${esc(x.ts)} · ${esc(x.tbl)} ${esc(x.row_id)}.${esc(x.field)}: ${esc(x.old)} → ${esc(x.new)} ${x.undone?'(undone)':`<button data-action="undo-edit" data-id="${x.id}">Undo</button>`}</p>`).join('')||'<p class="muted">No edits yet.</p>'}</div><div class="card"><h3>Imports copied to raw/</h3>${d.raw.map(x=>`<p>${esc(x)}</p>`).join('')||'<p class="muted">None yet.</p>'}</div>`}
async function checkFusion(){const file=$('#fusion-file').files[0];if(!file)throw Error('Choose a Fusion export first');const form=new FormData();form.append('file',file);form.append('assembly_code',$('#fusion-assembly').value);const r=await fetch('/api/fusion/compare',{method:'POST',headers:{'X-PB-App':'1'},body:form}),d=await r.json();if(!r.ok)throw Error(d.error);$('#fusion-result').innerHTML=`<h4>Fusion is out of date here</h4>${d.differences.length?`<pre>${esc(JSON.stringify(d.differences,null,2))}</pre>`:'<p class="muted">No differences found.</p>'}`}
async function previewUpload(){try{const file=$('#importfile').files[0];if(!file)throw Error('Choose a file first');const fd=new FormData();fd.append('file',file);fd.append('mode',$('#importmode').value);fd.append('assembly_code',$('#cadassembly').value);const r=await fetch('/api/import/preview',{method:'POST',headers:{'X-PB-App':'1'},body:fd});const d=await r.json();if(!r.ok)throw Error(d.error);if(d.mode==='prices'){pricePreview=d.preview_id;$('#preview').innerHTML=`Matched ${d.matched} prices; ${d.unmatched} unmatched.<button onclick="commitPrices()">Commit prices</button>`;return}previewId=d.preview_id;$('#preview').innerHTML=`<h4>Preview: ${esc(d.filename)}</h4><p>${d.counts.assemblies} assemblies · ${d.counts.parts} new/changed parts · ${d.counts.lines} changed lines · ${d.counts.prices} new prices · ${d.counts.flags} new flags</p>${d.assemblies.map(a=>`<label><input type="checkbox" checked value="${esc(a.code)}"><b>${esc(a.code)}</b> ${a.new_assembly?'New assembly':'Existing'}: +${a.added.length} added · −${a.removed.length} removed · ~${a.changed.length} changed; ${a.line_count} lines</label><details><summary>Line-level differences</summary><pre>${esc(JSON.stringify({added:a.added,removed:a.removed,changed:a.changed},null,2))}</pre></details>`).join('')}<details><summary>Part changes and new flags</summary><pre>${esc(JSON.stringify({parts:d.parts,flags:d.flags},null,2))}</pre></details><button class="primary" onclick="commitImport()">Commit selected</button>`}catch(e){error(e)}}
async function commitImport(){const selected=[...$('#preview').querySelectorAll('input:checked')].map(x=>x.value);await api('import/commit',json('POST',{preview_id:previewId,assemblies:selected}));dataView()}
async function commitPrices(){await api('prices/commit',json('POST',{preview_id:pricePreview}));dataView()}
async function previewPF(){const d=await api('partsfinder/preview',json('POST',{path:$('#pfpath').value}));pricePreview=d.preview_id;$('#pfpreview').innerHTML=`<p>${d.matched} matched prices found.</p><button onclick="commitPrices()">Import matched prices</button>`}
async function flushAll(){if(prompt('Type FLUSH to delete all Assembly Builder data')==='FLUSH'){await api('flush',json('POST',{confirm:'FLUSH'}));location.reload()}}
async function undo(id){await api('edits/'+id+'/undo',json('POST',{}));dataView()}
function start(){document.querySelector('main').style.margin='0 auto';const originalAssemblyDetail=assemblyDetail,originalPreview=previewDrawingUpdate,originalManual=manualDrawingSetup;assemblyDetail=async code=>{tab='ASSEMBLIES';nav();return originalAssemblyDetail(code)};previewDrawingUpdate=async args=>{tab='ASSEMBLIES';nav();args.approved_by=args.approved_by||localStorage.getItem('ab-approved-by')||'TG';localStorage.setItem('ab-approved-by',args.approved_by);window.dwgPreviewArgs=args;await originalPreview(args);const confirm=document.querySelector('[data-action="confirm-dwg"]');if(confirm){const form=document.createElement('section');form.className='card';form.innerHTML=`<label>Revision History summary<textarea id="dwg-summary">${esc(args.history_description||'')}</textarea></label><label>Approver initials <input id="dwg-approved" class="field" value="${esc(args.approved_by)}"></label><button data-action="refresh-dwg-preview">Update preview</button>`;confirm.parentElement.before(form)}};manualDrawingSetup=async args=>{tab='ASSEMBLIES';nav();return originalManual(args)};document.addEventListener('click',event=>{if(event.target.closest('[data-action="refresh-dwg-preview"]')){const args={...window.dwgPreviewArgs,history_description:$('#dwg-summary').value,approved_by:$('#dwg-approved').value||'TG'};localStorage.setItem('ab-approved-by',args.approved_by);previewDrawingUpdate(args).catch(error)}});render().catch(error)}start();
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
            if not path.startswith("/api/") or path == "/":
                payload = HTML.encode()
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                return self.wfile.write(payload)
            if path == "/api/dashboard":
                return _api_json(self, {"assemblies": dashboard_rows(con)})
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
                return _api_json(self, {"assemblies": dict_rows(con.execute(
                    """SELECT a.*,(SELECT COUNT(*) FROM bom_lines b WHERE b.assembly_code=a.code) line_count
                       FROM assemblies a ORDER BY CASE a.type WHEN 'ASSEMBLY' THEN 0 ELSE 1 END,a.code"""))})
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
                    WHERE p.key LIKE ? OR p.part_number LIKE ? OR p.description LIKE ? OR p.g_number LIKE ?
                    ORDER BY p.key LIMIT 1000""", (query, query, query, query)))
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
                raw = sorted(p.name for p in RAW.iterdir()) if RAW.is_dir() else []
                return _api_json(self, {"edits": edits, "raw": raw, "assemblies": dict_rows(
                    con.execute("SELECT code FROM assemblies ORDER BY code"))})
            if path == "/api/costing":
                return _api_json(self, {"assemblies": dict_rows(con.execute("SELECT code FROM assemblies ORDER BY code")),
                                        "fx": dict_rows(con.execute("SELECT * FROM fx ORDER BY currency")),
                                        "destinations": dict_rows(con.execute("SELECT * FROM destinations ORDER BY id")),
                                        "assembly_dest": dict_rows(con.execute("SELECT * FROM assembly_dest ORDER BY assembly_code,dest_id"))})
            if path == "/api/costing/order":
                order = json.loads(qs.get("order", "{}"))
                units = sum(max(number(quantity, 0) or 0, 0) for quantity in order.values())
                if units <= 0:
                    return _api_json(self, {"error": "order has no positive quantity"}, 400)
                destination_id = number(qs.get("destination"))
                destination = con.execute("SELECT * FROM destinations WHERE id=?", (destination_id,)).fetchone() \
                    if destination_id else con.execute("SELECT * FROM destinations ORDER BY id LIMIT 1").fetchone()
                if not destination:
                    return _api_json(self, {"error": "destination not found"}, 404)
                fx = {row["currency"]: row["rate_to_aud"] for row in con.execute("SELECT * FROM fx")}
                fx_buffer_pct = destination["fx_buffer_pct"] or 0
                lines, labour, other = [], 0.0, []
                for code, quantity in order.items():
                    assembly = con.execute("SELECT * FROM assemblies WHERE code=?", (code,)).fetchone()
                    if not assembly:
                        continue
                    quantity = number(quantity, 0) or 0
                    lines.extend([{**line, "qty": line["qty"] * quantity} for line in explode_bom(con, code)])
                    labour_currency = (assembly["labour_currency"] or "AUD").upper()
                    labour += (assembly["labour_hours"] or 0) * (assembly["labour_rate"] or 0) * \
                        (fx.get(labour_currency, 0) or 0) * \
                        (1 + fx_buffer_pct / 100 if labour_currency != "AUD" else 1) * quantity
                    other.extend([{**row, "amount": (row["amount"] or 0) * quantity} for row in dict_rows(
                        con.execute("SELECT * FROM assembly_other_costs WHERE assembly_code=?", (code,)))])
                per_unit_lines = [{**line, "qty": line["qty"] / units} for line in lines]
                per_unit_other = [{**row, "amount": (row["amount"] or 0) / units} for row in other]
                result = landed_cost(exploded_lines=per_unit_lines, fx=fx, fx_buffer_pct=fx_buffer_pct,
                                     labour_hours=1, labour_rate=labour / units, labour_currency="AUD",
                                     other_costs=per_unit_other, destination=dict(destination), units=units)
                result["order_total"] = result["lines"]["landed"] * units
                result["units"] = units
                return _api_json(self, {"result": result, "destination": dict(destination)})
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
            if path in ("/api/import/preview", "/api/files", "/api/fusion/compare"):
                fields, upload = self.multipart()
                if not upload:
                    return _api_json(self, {"error": "no file uploaded"}, 400)
                name, content = upload
                suffix = Path(name).suffix.lower()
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
                mode = clean(fields.get("mode")) or "workbook"
                if mode == "prices":
                    result = preview_prices(temp, con)
                    result["filename"] = name
                    PREVIEWS[result["preview_id"]]["path"] = str(temp)
                    PREVIEWS[result["preview_id"]]["filename"] = name
                    return _api_json(self, result)
                result = preview_import(temp, con, mode, clean(fields.get("assembly_code")))
                result["filename"] = name
                PREVIEWS[result["preview_id"]]["path"] = str(temp)
                PREVIEWS[result["preview_id"]]["filename"] = name
                return _api_json(self, result)
            body = self.body()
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
                result = commit_import(body["preview_id"], body.get("assemblies"), con)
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
                code, item = clean(body.get("code")).upper(), clean(body.get("item"))
                check, message = clean(body.get("check")), clean(body.get("message"))
                if not code or not check or not message:
                    return _api_json(self, {"error": "code, check, and message are required"}, 400)
                con.execute('DELETE FROM check_ignores WHERE code=? AND item=? AND "check"=? AND message=?',
                            (code, item, check, message))
                con.execute('INSERT INTO check_ignores(code,item,"check",message,note,ts) VALUES(?,?,?,?,?,?)',
                            (code, item, check, message, clean(body.get("note")), now()))
                con.commit()
                return _api_json(self, {"ok": True})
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
                    value_for_key = new_key
                    if field == "part_number_raw":
                        con.execute("UPDATE bom_lines SET part_number_raw=?,part_key=? WHERE id=?",
                                    (value, value_for_key, rowid))
                        upsert_bom_part(con, row["assembly_code"],
                                        {**dict(row), "part_number_raw": pn, "description": desc}, new_key)
                        after = con.execute("SELECT * FROM bom_lines WHERE id=?", (rowid,)).fetchone()
                        record_snapshot_edit(con, table, rowid, field, old, after)
                        con.commit()
                        return _api_json(self, {"ok": True})
                if table not in ("bom_lines", "part_costs", "assembly_other_costs"):
                    record_edit(con, table, rowid, field, old, value)
                con.execute(f"UPDATE {table} SET {field}=? WHERE {col}=?", (value, rowid))
                if table == "bom_lines" and field == "description":
                    new_key = part_key(row["part_number_raw"], value)
                    con.execute("UPDATE bom_lines SET part_key=? WHERE id=?", (new_key, rowid))
                    upsert_bom_part(con, row["assembly_code"],
                                    {**dict(row), "description": value}, new_key)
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
                if body.get("confirm") != "FLUSH":
                    return _api_json(self, {"error": "type FLUSH to confirm"}, 400)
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
    for folder in (DATA, RAW, FILES, EXPORTS):
        folder.mkdir(parents=True, exist_ok=True)
    con = db()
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
