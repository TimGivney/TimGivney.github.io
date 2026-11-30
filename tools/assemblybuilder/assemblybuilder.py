#!/usr/bin/env python3
"""PartsBender Assembly Builder — a local BOM purchasing and costing tool."""
from __future__ import annotations

import argparse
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
import sqlite3
import sys
import tempfile
import threading
import uuid
import webbrowser
import zipfile
from datetime import datetime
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
 moq REAL, date TEXT, source TEXT, note TEXT);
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
        "assemblies": {"labour_hours": "REAL DEFAULT 0", "labour_rate": "REAL DEFAULT 0",
                       "labour_currency": "TEXT DEFAULT 'AUD'", "active": "INTEGER DEFAULT 1"},
        "bom_lines": {"section": "TEXT DEFAULT 'BUILD'", "notes": "TEXT", "sort": "INTEGER DEFAULT 0"},
        "destinations": {"fx_buffer_pct": "REAL DEFAULT 0", "target_margin_pct": "REAL DEFAULT 0"},
    }
    for table, columns in additions.items():
        present = {row[1] for row in con.execute(f"PRAGMA table_info({table})")}
        for column, declaration in columns.items():
            if column not in present:
                con.execute(f"ALTER TABLE {table} ADD COLUMN {column} {declaration}")
    con.executescript("""CREATE INDEX IF NOT EXISTS ix_bom_assembly ON bom_lines(assembly_code,sort,id);
                         CREATE INDEX IF NOT EXISTS ix_bom_part ON bom_lines(part_key);
                         CREATE INDEX IF NOT EXISTS ix_cost_part ON part_costs(part_key);
                         CREATE INDEX IF NOT EXISTS ix_flag_assembly ON flags(assembly_code,resolved);""")
    con.execute("INSERT OR IGNORE INTO fx(currency, rate_to_aud, date) VALUES('AUD', 1, '')")
    if con.execute("SELECT COUNT(*) FROM destinations").fetchone()[0] == 0:
        for name, basis in (("Australia", "FOB"), ("Europe", "CIF"), ("USA", "FOB")):
            con.execute("INSERT INTO destinations(name, currency, customs_basis) VALUES(?, 'AUD', ?)",
                        (name, basis))
    con.commit()
    return con


def now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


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


def latest_cost(con: sqlite3.Connection, key: str):
    return con.execute("SELECT * FROM part_costs WHERE part_key=? ORDER BY COALESCE(date,'' ) DESC,id DESC LIMIT 1",
                       (key,)).fetchone()


def cost_aud(con: sqlite3.Connection, amount: float | None, currency: str | None) -> float | None:
    if amount is None:
        return None
    row = con.execute("SELECT rate_to_aud FROM fx WHERE currency=?", ((currency or "AUD").upper(),)).fetchone()
    return float(amount) * (float(row[0]) if row else 0)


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
        if cost is None:
            missing.append(line)
            continue
        material += float(line.get("qty") or 0) * conv(float(cost), line.get("currency") or "AUD")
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
    return row[idx] if idx is not None and idx < len(row) else None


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
                    parsed["prices"].append({"part_key": entry["key"], "unit_cost": price,
                                             "currency": clean(_value(row, h, "currency")).upper() or "AUD",
                                             "supplier": entry["supplier"], "moq": None,
                                             "date": clean(_value(row, h, "cost date")), "source": "Workbook", "note": ""})
        elif low == "flags":
            i, h = _sheet_data(rows, ("assembly code", "item", "issue"))
            if i is not None:
                for row in rows[i + 1:]:
                    code, issue = clean(_value(row, h, "assembly code")).upper(), clean(_value(row, h, "issue"))
                    if code and issue:
                        parsed["flags"].append({"assembly_code": code, "item": clean(_value(row, h, "item")), "issue": issue})
    return parsed


def _existing_bom(con: sqlite3.Connection, code: str) -> list[dict]:
    return dict_rows(con.execute("SELECT item,qty,part_key,part_number_raw,description,material,section,notes "
                                 "FROM bom_lines WHERE assembly_code=? ORDER BY sort,id", (code,)))


def _line_match(line: dict) -> str:
    return clean(line.get("item")) or clean(line.get("part_key"))


def preview_import(path: str | Path, con: sqlite3.Connection, mode: str = "workbook",
                   assembly_code: str = "") -> dict:
    parsed = parse_import(path, mode, assembly_code)
    descriptions: dict[str, set[str]] = {}
    for lines in parsed["bom"].values():
        for line in lines:
            if line["part_key"] and line["description"]:
                descriptions.setdefault(line["part_key"], set()).add(normalize_description(line["description"]))
    for part in parsed["parts"]:
        if part["description"]:
            descriptions.setdefault(part["key"], set()).add(normalize_description(part["description"]))
    for key, values in descriptions.items():
        existing = con.execute("SELECT description FROM parts WHERE key=?", (key,)).fetchone()
        if existing and existing["description"]:
            values.add(normalize_description(existing["description"]))
        if len(values) < 2:
            continue
        issue = f"Conflicting descriptions for shared part {key}: " + " | ".join(sorted(values))
        for code, lines in parsed["bom"].items():
            if any(line["part_key"] == key for line in lines):
                parsed["flags"].append({"assembly_code": code, "item": key, "issue": issue})
    new_prices = []
    for price in parsed["prices"]:
        existing = con.execute("""SELECT 1 FROM part_costs WHERE part_key=? AND unit_cost=?
                                  AND upper(COALESCE(currency,'AUD'))=? AND COALESCE(supplier,'')=?
                                  AND COALESCE(date,'')=? LIMIT 1""",
                               (price["part_key"], price["unit_cost"], price["currency"].upper(),
                                price["supplier"], price["date"])).fetchone()
        if not existing:
            new_prices.append(price)
    parsed["prices"] = new_prices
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
    preview_id = uuid.uuid4().hex
    result = {"preview_id": preview_id, "mode": mode, "filename": Path(path).name, "assemblies": diffs,
              "parts": part_diffs, "new_prices": len(parsed["prices"]), "flags": parsed["flags"],
              "counts": {"assemblies": len(diffs), "parts": len(part_diffs), "prices": len(parsed["prices"]),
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
    description = clean(line.get("description"))
    existing = con.execute("SELECT description FROM parts WHERE key=?", (key,)).fetchone()
    if existing and existing["description"] and description and \
            normalize_description(existing["description"]) != normalize_description(description):
        issue = f"Conflicting descriptions for shared part {key}: {existing['description']} | {description}"
        if not con.execute("SELECT 1 FROM flags WHERE assembly_code=? AND item=? AND issue=? AND resolved=0",
                           (assembly_code, key, issue)).fetchone():
            con.execute("INSERT INTO flags(assembly_code,item,issue) VALUES(?,?,?)",
                        (assembly_code, key, issue))
        description = ""
    upsert_part(con, {"key": key, "part_number": line.get("part_number_raw"), "g_number": "",
                      "description": description, "material": line.get("material"), "classification": "",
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
        if code in selected_set or selected is None:
            for part in parsed["parts"]:
                existing = con.execute("SELECT description FROM parts WHERE key=?", (part["key"],)).fetchone()
                if existing and existing["description"] and part["description"] and \
                        normalize_description(existing["description"]) != normalize_description(part["description"]):
                    part = {**part, "description": ""}
                upsert_part(con, part)
        if code in parsed["bom"]:
            for line in parsed["bom"][code]:
                key = line["part_key"]
                if key in (set(parsed["assemblies"]) | set(parsed["bom"])) or \
                        con.execute("SELECT 1 FROM assemblies WHERE code=?", (key,)).fetchone():
                    continue
                existing = con.execute("SELECT description FROM parts WHERE key=?", (key,)).fetchone()
                description = line["description"]
                if existing and existing["description"] and description and \
                        normalize_description(existing["description"]) != normalize_description(description):
                    description = ""
                upsert_part(con, {"key": key, "part_number": line["part_number_raw"],
                                  "g_number": "", "description": description, "material": line["material"],
                                  "classification": "", "supplier": "", "supplier_type": "", "hs_code": "",
                                  "weight_kg": None, "suggested_code": "", "notes": ""})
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
    if not codes:
        # Parts/price-only imports do not require an assembly selection.
        for part in parsed["parts"]:
            upsert_part(con, part)
    allowed = selected_set if selected_set is not None else set(codes)
    for price in parsed["prices"]:
        if not allowed or price.get("assembly_code") in allowed or price.get("part_key"):
            if con.execute("SELECT 1 FROM parts WHERE key=?", (price["part_key"],)).fetchone():
                con.execute("INSERT INTO part_costs(part_key,unit_cost,currency,supplier,moq,date,source,note) "
                            "VALUES(?,?,?,?,?,?,?,?)", tuple(price.get(k) for k in
                            ("part_key", "unit_cost", "currency", "supplier", "moq", "date", "source", "note")))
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
            records.append({"part_number": pn, "part_key": part_key(pn, desc), "unit_cost": cost,
                            "currency": clean(_value(row, h, "currency")).upper() or "AUD",
                            "supplier": clean(_value(row, h, "supplier")),
                            "date": clean(_value(row, h, "date")), "moq": number(_value(row, h, "moq")),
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
            matches.append({"part_key": key, "unit_cost": row["value"],
                            "currency": row["currency"] if "currency" in columns else "AUD",
                            "supplier": row["oem"] if "oem" in columns else "",
                            "moq": None, "date": row["date"] if "date" in columns else "",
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
        if con.execute("SELECT 1 FROM parts WHERE key=?", (price["part_key"],)).fetchone():
            con.execute("INSERT INTO part_costs(part_key,unit_cost,currency,supplier,moq,date,source,note) "
                        "VALUES(?,?,?,?,?,?,?,?)", tuple(price.get(k) for k in
                        ("part_key", "unit_cost", "currency", "supplier", "moq", "date", "source", "note")))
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
    for row in con.execute("""SELECT b.assembly_code,b.item,b.qty,COALESCE(p.part_number,b.part_number_raw),
                              COALESCE(p.description,b.description),COALESCE(p.material,b.material),b.section,b.notes
                              FROM bom_lines b LEFT JOIN parts p ON p.key=b.part_key ORDER BY b.assembly_code,b.sort,b.id"""):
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
    wb.save(output)
    return output.getvalue()


def order_workbook(con: sqlite3.Connection, order: dict[str, float], overage_pct: float = 0) -> bytes:
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Order"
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
        sheet.freeze_panes = "A2"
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
    wb.save(output)
    return output.getvalue()


def order_pack(con: sqlite3.Connection, order: dict[str, float], ref: str, overage_pct: float = 0) -> bytes:
    ref = re.sub(r"[^A-Za-z0-9_-]+", "_", ref).strip("_") or "Order"
    output = io.BytesIO()
    included = []
    open_flags = []
    with zipfile.ZipFile(output, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr(f"{ref}/BOM_{ref}.xlsx", order_workbook(con, order, overage_pct))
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
                stored = DATA / file["stored_path"]
                if stored.is_file():
                    archive.write(stored, f"{folder}/{Path(file['filename']).name}")
                    included.append(f"{code}: {file['filename']}")
            open_flags.extend(dict_rows(con.execute("SELECT item,issue FROM flags WHERE resolved=0 AND assembly_code=?",
                                                    (code,))))
        text = ["Assembly Builder Order Pack", f"Reference: {ref}", "", "Included attached files:"]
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


def _api_json(handler: BaseHTTPRequestHandler, obj, status=200) -> None:
    payload = json.dumps(obj, ensure_ascii=False, default=str).encode()
    handler.send_response(status)
    handler.send_header("Content-Type", "application/json; charset=utf-8")
    handler.send_header("Content-Length", str(len(payload)))
    handler.end_headers()
    handler.wfile.write(payload)


HTML = r"""<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>PartsBender Assembly Builder</title><style>
:root{--bg:#f4f6f8;--panel:#fff;--ink:#202a34;--muted:#687786;--edge:#d9e0e6;--blue:#145ea8;--gold:#d6a537;--hover:#edf4fb}
[data-theme=dark]{--bg:#141b22;--panel:#1e2933;--ink:#e8edf2;--muted:#a0acb8;--edge:#374552;--blue:#78b9f5;--gold:#e4bd5a;--hover:#263847}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--ink);font:14px system-ui,Segoe UI,sans-serif}header{background:var(--panel);border-bottom:1px solid var(--edge);padding:12px 22px;display:flex;align-items:center;gap:14px;position:sticky;top:0;z-index:5}header img{width:42px;height:42px;object-fit:contain}header h1{font-size:18px;margin:0}header small{color:var(--muted)}header .spacer{flex:1}button,input,select,textarea{font:inherit;color:inherit}button{cursor:pointer;border:1px solid var(--edge);background:var(--panel);border-radius:6px;padding:7px 10px}button:hover,.tab:hover{border-color:var(--blue);color:var(--blue)}button.primary{background:var(--blue);border-color:var(--blue);color:white}.layout{display:flex;min-height:calc(100vh - 67px)}nav{width:190px;padding:16px 10px;background:var(--panel);border-right:1px solid var(--edge)}.tab{display:block;width:100%;text-align:left;border:0;background:transparent;padding:11px;border-radius:6px;color:var(--muted);font-weight:650}.tab.active{background:var(--hover);color:var(--blue)}main{flex:1;padding:24px;max-width:1500px;margin:auto;width:100%}.toolbar{display:flex;gap:9px;flex-wrap:wrap;align-items:center;margin:12px 0}.card{background:var(--panel);border:1px solid var(--edge);border-radius:9px;padding:16px;margin:12px 0;box-shadow:0 2px 8px #1736530a}.grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(240px,1fr));gap:12px}.tile{position:relative;border:1px solid var(--edge);background:var(--panel);border-radius:9px;padding:15px}.tile h3{margin:0 0 5px;color:var(--blue)}.tile .qty{display:flex;align-items:center;gap:8px;margin-top:12px}.qty input{width:60px;text-align:center}.field{border:1px solid var(--edge);border-radius:5px;background:var(--panel);padding:7px}.field.sm{width:90px}input[type=number]{max-width:120px}table{width:100%;border-collapse:collapse;background:var(--panel);font-size:13px}th,td{padding:8px;border-bottom:1px solid var(--edge);text-align:left;vertical-align:top}th{color:var(--muted);font-size:11px;text-transform:uppercase;position:sticky;top:0;background:var(--panel)}.scroll{overflow:auto;max-height:65vh}.muted{color:var(--muted)}.money{font-variant-numeric:tabular-nums}.section{color:var(--blue);font-weight:700;padding-top:18px}.alert{border-left:4px solid #c67b20;background:#fff6e8;padding:10px;margin:10px 0}.split{display:grid;grid-template-columns:1fr 1fr;gap:16px}.pill{border-radius:99px;background:var(--hover);padding:3px 8px;font-size:11px}.actions{display:flex;gap:6px;flex-wrap:wrap}.preview label{display:flex;gap:8px;padding:6px;border-bottom:1px solid var(--edge)}textarea{min-height:70px;width:100%}.hide{display:none}.tabs{display:flex;gap:4px;flex-wrap:wrap}.hint{font-size:12px;color:var(--muted)}a{color:var(--blue)}@media(max-width:700px){.layout{display:block}nav{width:auto;display:flex;overflow:auto;border-right:0;border-bottom:1px solid var(--edge)}nav .tab{width:auto;white-space:nowrap}main{padding:14px}.split{grid-template-columns:1fr}}
@media print{header,nav,.toolbar,.actions,button{display:none!important}.layout{display:block}main{padding:0;max-width:none}.card{box-shadow:none}}
</style></head><body><header><img src="/logo.png" alt=""><div><h1>PB Assembly Builder</h1><small>Local BOM purchasing · costing · revision control</small></div><span class="spacer"></span><button onclick="toggleTheme()">☼ Theme</button></header><div class="layout"><nav id="nav"></nav><main id="app">Loading…</main></div><script>
const $=s=>document.querySelector(s), esc=s=>String(s??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
let tab='ORDER',order=JSON.parse(localStorage.getItem('ab-order')||'{}'),currentAssembly='',previewId='',pricePreview='';
async function api(path,opts={}){const r=await fetch('/api/'+path,opts);let d;if((r.headers.get('content-type')||'').includes('json'))d=await r.json();else d=await r.blob();if(!r.ok)throw Error(d.error||r.statusText);return d}
function json(method,obj){return {method,headers:{'Content-Type':'application/json'},body:JSON.stringify(obj)}}
function nav(){const tabs=['ORDER','ASSEMBLIES','PARTS','COSTING','DATA'];$('#nav').innerHTML=tabs.map(x=>`<button class="tab ${x===tab?'active':''}" onclick="go('${x}')">${x}</button>`).join('')}
function go(t){tab=t;nav();render().catch(error)}
function error(e){$('#app').insertAdjacentHTML('afterbegin',`<div class="alert">${esc(e.message||e)}</div>`)}
function toggleTheme(){document.documentElement.dataset.theme=document.documentElement.dataset.theme==='dark'?'':'dark';localStorage.setItem('ab-theme',document.documentElement.dataset.theme)}
if(localStorage.getItem('ab-theme'))document.documentElement.dataset.theme=localStorage.getItem('ab-theme');
function fmt(v){return v==null?'—':Number(v).toFixed(2)}
async function render(){nav();if(tab==='ORDER')return orderView();if(tab==='ASSEMBLIES')return assemblyView();if(tab==='PARTS')return partsView();if(tab==='COSTING')return costingView();return dataView()}
function persistOrder(){localStorage.setItem('ab-order',JSON.stringify(order))}
async function orderView(){const d=await api('assemblies'),assemblies=d.assemblies,filter=window.asmFilter||'';
let grouped=['ASSEMBLY','KIT'].map(type=>assemblies.filter(a=>a.type===type&&a.active&&(`${a.code} ${a.name}`).toLowerCase().includes(filter.toLowerCase())));
$('#app').innerHTML=`<h2>ORDER</h2><div class="toolbar"><input class="field" placeholder="Search assemblies…" value="${esc(filter)}" oninput="window.asmFilter=this.value;orderView()"><label>Hardware overage % <input id="overage" class="field sm" type="number" min="0" value="${window.overage||0}" onchange="window.overage=this.value;orderView()"></label><button onclick="saveOrder()">Save order</button><button onclick="loadOrder()">Load order</button><button onclick="download('order.xlsx','order/export',{order,overage:Number(window.overage||0)})">Export Excel</button><button onclick="window.print()">Print</button><button class="primary" onclick="downloadPack()">Download Order Pack (.zip)</button></div>
${grouped.map((rows,i)=>`<h3>${i?'Kits':'Assemblies'}</h3><div class="grid">${rows.map(a=>`<article class="tile"><h3>${esc(a.code)}</h3><div>${esc(a.name||'')}</div><div class="muted">${esc(a.revision||'No revision')} · ${esc(a.drawing_ref||'')}</div><div class="qty"><button onclick="setQty('${esc(a.code)}',-1)">−</button><input class="field" type="number" min="0" value="${order[a.code]||0}" onchange="setQty('${esc(a.code)}',0,this.value)"><button onclick="setQty('${esc(a.code)}',1)">+</button><button onclick="showAssembly('${esc(a.code)}')">Details</button></div></article>`).join('')||'<p class="muted">No assemblies yet. Import a workbook in DATA.</p>'}</div>`).join('')}
<div id="combined" class="card"><h3>Combined BOM</h3><p class="muted">Loading…</p></div>`;combinedView()}
function setQty(code,delta,val){let n=val===undefined?(Number(order[code]||0)+delta):Number(val);if(n>0)order[code]=n;else delete order[code];persistOrder();orderView()}
async function combinedView(){const codes=Object.keys(order);if(!codes.length){$('#combined').innerHTML='<h3>Combined BOM</h3><p class="muted">Set quantities above to build an order.</p>';return}
const d=await api('order/combined',json('POST',{order,overage:Number(window.overage||0)}));const table=rows=>`<div class="scroll"><table><thead><tr><th>Section</th><th>Part Number</th><th>G-Number</th><th>Description</th><th>Material</th><th>Supplier</th><th>Total Qty</th><th>Used in</th><th>Unit cost AUD</th><th>Ext cost AUD</th></tr></thead><tbody>${rows.map(x=>`<tr><td>${esc(x.section)}</td><td>${esc(x.part_number||x.part_number_raw||'')}</td><td>${esc(x.g_number||'')}</td><td>${esc(x.description||'')}</td><td>${esc(x.material||'')}</td><td>${esc(x.supplier||'')}</td><td>${x.qty}</td><td>${esc(x.used||'')}</td><td>${fmt(x.unit_cost_aud??x.unit_cost)}</td><td>${fmt(x.ext_cost)}</td></tr>`).join('')}</tbody></table></div>`;
$('#combined').innerHTML=`<h3>Combined BOM</h3><div class="toolbar"><button onclick="window.perAssembly=!window.perAssembly;combinedView()">${window.perAssembly?'Show combined BOM':'Per-assembly view'}</button></div>${d.missing?`<div class="alert">${d.missing} parts have no price</div>`:''}<p>Order material total: <b>AUD ${fmt(d.total)}</b>${Object.entries(d.assembly_totals||{}).map(([code,total])=>` · ${esc(code)}: AUD ${fmt(total)}`).join('')}</p>${window.perAssembly?Object.entries(d.per_assembly).map(([code,rows])=>`<h4>${esc(code)}</h4>${table(rows)}`).join(''):table(d.lines)}`}
async function saveOrder(){const ref=prompt('Order reference');if(!ref)return;await api('orders',json('POST',{ref,order,notes:''}));alert('Order saved')}
async function loadOrder(){const d=await api('orders');const found=prompt('Saved order ref:\\n'+d.orders.map(x=>x.ref).join('\\n'));const o=d.orders.find(x=>x.ref===found);if(o){order=JSON.parse(o.lines_json);persistOrder();orderView()}}
async function download(name,path,obj){const r=await fetch('/api/'+path,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(obj||{})});if(!r.ok)return error(await r.json());const blob=await r.blob(),a=document.createElement('a');a.href=URL.createObjectURL(blob);a.download=name;a.click();URL.revokeObjectURL(a.href)}
function downloadPack(){const ref=prompt('Order reference for pack')||'Order';download(ref+'.zip','order/pack',{order,ref})}
async function assemblyView(){const d=await api('assemblies');let selected=window.assemblySearch||'';if(currentAssembly){return assemblyDetail(currentAssembly)}$('#app').innerHTML=`<h2>ASSEMBLIES</h2><div class="toolbar"><input class="field" placeholder="Search…" value="${esc(selected)}" oninput="window.assemblySearch=this.value;assemblyView()"><button class="primary" onclick="newAssembly()">New assembly</button></div><div class="scroll"><table><tr><th>Code</th><th>Name</th><th>Type</th><th>Revision</th><th>Lines</th></tr>${d.assemblies.filter(x=>(`${x.code} ${x.name}`).toLowerCase().includes(selected.toLowerCase())).map(x=>`<tr onclick="showAssembly('${esc(x.code)}')"><td><a>${esc(x.code)}</a></td><td>${esc(x.name||'')}</td><td>${esc(x.type)}</td><td>${esc(x.revision||'')}</td><td>${x.line_count}</td></tr>`).join('')}</table></div>`}
function showAssembly(code){currentAssembly=code;tab='ASSEMBLIES';nav();assemblyView()}
async function assemblyDetail(code){const d=await api('assembly/'+encodeURIComponent(code)),a=d.assembly;$('#app').innerHTML=`<div class="toolbar"><button onclick="currentAssembly='';assemblyView()">← Assemblies</button><button onclick="duplicateAssembly('${esc(code)}')">Duplicate</button><button onclick="bumpRevision('${esc(code)}')">Bump revision</button><button onclick="addBomLine('${esc(code)}')">Add BOM line</button></div><h2>${esc(code)} — ${esc(a.name||'')}</h2><div class="split"><div class="card"><h3>Assembly details</h3>${[['name','Name'],['type','Type'],['revision','Revision'],['drawing_ref','Drawing ref'],['notes','Notes'],['labour_hours','Labour hours'],['labour_rate','Labour rate'],['labour_currency','Labour currency']].map(([k,label])=>`<label>${label}<input class="field" value="${esc(a[k]||'')}" onchange="saveField('assemblies','${esc(code)}','${k}',this.value)"></label><br>`).join('')}</div><div class="card"><h3>Cost roll-up</h3><p>Material: AUD ${fmt(d.cost.material)} · Labour: AUD ${fmt(d.cost.labour)} · Other: AUD ${fmt(d.cost.other)}</p><p>Open flags: ${d.flags.length}</p><h4>Other costs</h4>${d.other_costs.map(c=>`<p>${esc(c.name)} · ${fmt(c.amount)} ${esc(c.currency)} <button onclick="deleteOtherCost(${c.id})">Delete</button></p>`).join('')}<button onclick="addOtherCost('${esc(code)}')">Add consumable / other cost</button><h4>Files</h4><input type="file" id="file-upload"><select id="file-kind" class="field"><option>Drawing</option><option>Production pack</option><option>Test sheet</option><option>Flow chart</option><option>Other</option></select><button onclick="uploadFile('${esc(code)}')">Attach file</button>${d.files.map(f=>`<p><a href="/api/files/${f.id}">${esc(f.filename)}</a> · ${esc(f.kind)} <button onclick="deleteFile(${f.id})">Delete</button></p>`).join('')}</div></div>
<h3>BOM</h3><div class="scroll"><table><tr><th>Item</th><th>Qty</th><th>Part Number</th><th>Description</th><th>Material</th><th>Section</th><th>Notes</th><th>Order</th><th></th></tr>${d.bom.map(x=>`<tr>${['item','qty','part_number_raw','description','material','section','notes'].map(k=>`<td><input class="field" value="${esc(x[k]??'')}" onchange="saveField('bom_lines','${x.id}','${k}',this.value)"></td>`).join('')}<td><button onclick="moveLine(${x.id},-1)">↑</button><button onclick="moveLine(${x.id},1)">↓</button></td><td><button onclick="deleteLine(${x.id})">×</button></td></tr>`).join('')}</table></div>
<h3>Revision history</h3><div class="toolbar"><select id="revA" class="field">${d.revisions.map(r=>`<option value="${r.id}">${esc(r.revision||'—')} · ${esc(r.ts)}</option>`).join('')}</select><select id="revB" class="field">${d.revisions.map(r=>`<option value="${r.id}">${esc(r.revision||'—')} · ${esc(r.ts)}</option>`).join('')}</select><button onclick="compareRevisions()">Compare snapshots</button></div>${d.revisions.map(r=>`<p>Rev ${esc(r.revision||'—')} · ${esc(r.ts)} · ${esc(r.summary)} <button onclick="viewRevision(${r.id})">View snapshot</button></p>`).join('')||'<p class="muted">No snapshots yet.</p>'}<div id="revision-view"></div><h3>Where used</h3><p>${d.parents.map(x=>esc(x.code)).join(', ')||'Not used as a sub-assembly'}</p>${d.flags.map(f=>`<div class="alert">${esc(f.item)}: ${esc(f.issue)} <button onclick="resolveFlag(${f.id})">Resolve</button></div>`).join('')}`}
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
async function bumpRevision(code){const summary=prompt('Revision change summary');if(summary===null)return;await api('assembly/'+encodeURIComponent(code)+'/bump',json('POST',{summary}));assemblyDetail(code)}
async function newAssembly(){const code=prompt('Assembly code');if(!code)return;await api('assembly',json('POST',{code,name:code,type:'ASSEMBLY'}));currentAssembly=code;assemblyDetail(code)}
async function duplicateAssembly(code){const next=prompt('New assembly code');if(next){await api('assembly/'+encodeURIComponent(code)+'/duplicate',json('POST',{code:next}));currentAssembly=next;assemblyDetail(next)}}
async function resolveFlag(id){const note=prompt('Resolution note')||'';await api('flag/'+id+'/resolve',json('POST',{note}));assemblyDetail(currentAssembly)}
async function uploadFile(code,droppedFile){const file=droppedFile||$('#file-upload').files[0];if(!file)return;const fd=new FormData();fd.append('file',file);fd.append('assembly_code',code);fd.append('kind',$('#file-kind').value);await fetch('/api/files',{method:'POST',body:fd});assemblyDetail(code)}
async function deleteFile(id){await api('files/'+id+'/delete',json('POST',{}));assemblyDetail(currentAssembly)}
async function partsView(){const d=await api('parts?q='+encodeURIComponent(window.partSearch||''));$('#app').innerHTML=`<h2>PARTS</h2><div class="toolbar"><input class="field" placeholder="Search parts…" value="${esc(window.partSearch||'')}" oninput="window.partSearch=this.value;partsView()"></div><div class="scroll"><table><tr><th>Part Number / Key</th><th>G-Number</th><th>Description</th><th>Material</th><th>Supplier</th><th>Current cost</th><th>Currency</th></tr>${d.parts.map(p=>`<tr onclick="partDetail('${esc(p.key)}')"><td><a>${esc(p.part_number||p.key)}</a></td><td>${esc(p.g_number||'')}</td><td>${esc(p.description||'')}</td><td>${esc(p.material||'')}</td><td>${esc(p.supplier||'')}</td><td>${fmt(p.unit_cost)}</td><td>${esc(p.currency||'')}</td></tr>`).join('')}</table></div>`}
async function partDetail(key){const d=await api('part/'+encodeURIComponent(key)),p=d.part;$('#app').innerHTML=`<div class="toolbar"><button onclick="partsView()">← Parts</button></div><h2>${esc(p.part_number||p.key)} — ${esc(p.description||'')}</h2><div class="grid">${[['part_number','Part number'],['g_number','G-Number'],['description','Description'],['material','Material'],['classification','Classification'],['supplier_type','Supplier type'],['supplier','Supplier'],['suggested_code','Suggested code'],['hs_code','HS code'],['weight_kg','Weight kg'],['notes','Notes']].map(([k,l])=>`<label>${l}<input class="field" value="${esc(p[k]||'')}" onchange="saveField('parts','${esc(key)}','${k}',this.value)"></label>`).join('')}</div><h3>Price history</h3><div class="toolbar"><input id="pcost" class="field" type="number" placeholder="Unit cost"><input id="pcur" class="field" value="AUD" placeholder="Currency"><input id="psupplier" class="field" placeholder="Supplier"><input id="pdate" class="field" placeholder="Date"><input id="pmoq" class="field" placeholder="MOQ"><button onclick="addPartCost('${esc(key)}')">Add price</button></div>${d.costs.map(c=>`<p>${fmt(c.unit_cost)} ${esc(c.currency)} · ${esc(c.date)} · ${esc(c.supplier)} · ${esc(c.source)} <button onclick="deletePartCost(${c.id},'${esc(key)}')">Delete</button></p>`).join('')||'<p class="muted">No price history.</p>'}<h3>Where used</h3><p>${d.where_used.map(x=>esc(x.code)).join(', ')||'Not used'}</p>`}
async function addPartCost(key){await api('part-cost',json('POST',{part_key:key,unit_cost:Number($('#pcost').value),currency:$('#pcur').value,supplier:$('#psupplier').value,date:$('#pdate').value,moq:$('#pmoq').value}));partDetail(key)}
async function deletePartCost(id,key){await api('part-cost/'+id+'/delete',json('POST',{}));partDetail(key)}
async function costingView(){const d=await api('costing'),code=window.costAssembly||d.assemblies[0]?.code||'',destId=Number(window.costDestination||d.destinations[0]?.id),assignment=d.assembly_dest.find(x=>x.assembly_code===code&&x.dest_id===destId)||{};$('#app').innerHTML=`<h2>COSTING</h2><div class="toolbar"><label>Assembly <select class="field" onchange="window.costAssembly=this.value;costingView()">${d.assemblies.map(a=>`<option ${a.code===code?'selected':''}>${esc(a.code)}</option>`).join('')}</select></label><label>Destination <select id="cost-destination" class="field" onchange="window.costDestination=this.value;costingView()">${d.destinations.map(x=>`<option value="${x.id}" ${x.id===destId?'selected':''}>${esc(x.name)}</option>`).join('')}</select></label><label>Units per shipment <input id="units" class="field sm" type="number" value="1"></label><label><input id="order-units" type="checkbox"> Use current order quantity</label><button onclick="showLanded('${esc(code)}')">Calculate assembly</button><button onclick="showOrderCost()">Cost current order</button></div><div class="toolbar"><label>Duty override % <input id="duty-override" class="field sm" value="${esc(assignment.duty_pct_override??'')}"></label><label>HS code <input id="hs-code" class="field sm" value="${esc(assignment.hs_code||'')}"></label><label>Current sell price AUD <input id="sell-price" class="field sm" value="${esc(assignment.current_sell_price??'')}"></label><button onclick="saveAssemblyDest('${esc(code)}')">Save assembly destination</button></div><div id="costresult"></div><div class="split"><div class="card"><h3>FX rates to AUD</h3><button onclick="addFx()">Add currency</button>${d.fx.map(f=>`<p>${esc(f.currency)} <input class="field sm" type="number" step="0.0001" value="${f.rate_to_aud}" ${f.currency==='AUD'?'disabled':''} onchange="saveFx('${esc(f.currency)}',this.value)"></p>`).join('')}</div><div class="card"><h3>Destinations</h3>${d.destinations.map(x=>`<details><summary>${esc(x.name)} — ${esc(x.currency)}</summary>${Object.keys(x).filter(k=>k!=='id').map(k=>`<label>${esc(k)} <input class="field sm" value="${esc(x[k]??'')}" onchange="saveDest(${x.id},'${k}',this.value)"></label><br>`).join('')}</details>`).join('')}<button onclick="addDestination()">Add destination</button></div></div>`}
async function showLanded(code){const d=await api('costing/'+encodeURIComponent(code)+'?units='+($('#units')?.value||1)+'&destination='+$('#cost-destination').value);showCostResult(`Landed cost · ${code}`,d)}
async function showOrderCost(){const units=$('#order-units').checked?Object.values(order).reduce((a,b)=>a+Number(b),0):Number($('#units').value);const query=new URLSearchParams({order:JSON.stringify(order),units,destination:$('#cost-destination').value});const d=await api('costing/order?'+query.toString());showCostResult('Current order landed cost',d)}
async function saveAssemblyDest(code){await api('assembly-dest',json('POST',{assembly_code:code,dest_id:Number($('#cost-destination').value),duty_pct_override:$('#duty-override').value===''?null:Number($('#duty-override').value),hs_code:$('#hs-code').value,current_sell_price:$('#sell-price').value===''?null:Number($('#sell-price').value)}))}
function showCostResult(title,d){$('#costresult').innerHTML=`<div class="card"><h3>${esc(title)}</h3><div class="scroll"><table><tr><th>Build-up line</th><th>AUD</th></tr>${Object.entries(d.result.lines).map(([k,v])=>`<tr><td>${esc(k.replaceAll('_',' '))}</td><td>${fmt(v)}</td></tr>`).join('')}</table></div><p>${d.result.missing_prices.length} missing part prices · ${d.result.lines.landed_in_dest_currency==null?'No FX rate for destination currency':`Destination currency value: ${fmt(d.result.lines.landed_in_dest_currency)} ${esc(d.destination.currency)}`}</p></div>`}
async function saveFx(c,v){await api('fx',json('POST',{currency:c,rate_to_aud:Number(v)}))}
async function saveDest(id,k,v){await api('destination/'+id,json('POST',{[k]:v}))}
async function addFx(){const c=prompt('Currency code');if(c)await api('fx',json('POST',{currency:c.toUpperCase(),rate_to_aud:0}))}
async function addDestination(){const n=prompt('Destination name');if(n)await api('destination',json('POST',{name:n}))}
async function dataView(){const d=await api('data');$('#app').innerHTML=`<h2>DATA</h2><div class="split"><div class="card"><h3>Import workbook / CAD list</h3><p class="hint">Import always previews before committing. Empty database by default.</p><input type="file" id="importfile" accept=".xlsx,.xlsm,.csv"><div class="toolbar"><select id="importmode" class="field"><option value="workbook">Workbook</option><option value="cad">CAD parts list</option><option value="prices">Prices</option></select><select id="cadassembly" class="field">${d.assemblies.map(a=>`<option>${esc(a.code)}</option>`).join('')}</select><button class="primary" onclick="previewUpload()">Preview import</button></div><div id="preview" class="preview"></div></div><div class="card"><h3>Import prices from PartsFinder</h3><input id="pfpath" class="field" placeholder="Path to partsfinder.db" style="width:100%"><button onclick="previewPF()">Preview matched prices</button><div id="pfpreview"></div><h3>Export / safety</h3><button onclick="download('AssemblyBuilder.xlsx','data/export')">Export full workbook</button><p><button onclick="flushAll()">Flush all data</button></p></div></div><div class="card"><h3>Recent changes · undo</h3>${d.edits.map(x=>`<p>${esc(x.ts)} · ${esc(x.tbl)} ${esc(x.row_id)}.${esc(x.field)}: ${esc(x.old)} → ${esc(x.new)} ${x.undone?'(undone)':`<button onclick="undo(${x.id})">Undo</button>`}</p>`).join('')||'<p class="muted">No edits yet.</p>'}</div><div class="card"><h3>Imports copied to raw/</h3>${d.raw.map(x=>`<p>${esc(x)}</p>`).join('')||'<p class="muted">None yet.</p>'}</div>`}
async function previewUpload(){try{const file=$('#importfile').files[0];if(!file)throw Error('Choose a file first');const fd=new FormData();fd.append('file',file);fd.append('mode',$('#importmode').value);fd.append('assembly_code',$('#cadassembly').value);const r=await fetch('/api/import/preview',{method:'POST',body:fd});const d=await r.json();if(!r.ok)throw Error(d.error);if(d.mode==='prices'){pricePreview=d.preview_id;$('#preview').innerHTML=`Matched ${d.matched} prices; ${d.unmatched} unmatched.<button onclick="commitPrices()">Commit prices</button>`;return}previewId=d.preview_id;$('#preview').innerHTML=`<h4>Preview: ${esc(d.filename)}</h4><p>${d.counts.assemblies} assemblies · ${d.counts.parts} new/changed parts · ${d.counts.prices} new prices · ${d.counts.flags} new flags</p>${d.assemblies.map(a=>`<label><input type="checkbox" checked value="${esc(a.code)}"><b>${esc(a.code)}</b> ${a.new_assembly?'New assembly':'Existing'}: +${a.added.length} added · −${a.removed.length} removed · ~${a.changed.length} changed; ${a.line_count} lines</label><details><summary>Line-level differences</summary><pre>${esc(JSON.stringify({added:a.added,removed:a.removed,changed:a.changed},null,2))}</pre></details>`).join('')}<details><summary>Part changes and new flags</summary><pre>${esc(JSON.stringify({parts:d.parts,flags:d.flags},null,2))}</pre></details><button class="primary" onclick="commitImport()">Commit selected</button>`}catch(e){error(e)}}
async function commitImport(){const selected=[...$('#preview').querySelectorAll('input:checked')].map(x=>x.value);await api('import/commit',json('POST',{preview_id:previewId,assemblies:selected}));dataView()}
async function commitPrices(){await api('prices/commit',json('POST',{preview_id:pricePreview}));dataView()}
async function previewPF(){const d=await api('partsfinder/preview',json('POST',{path:$('#pfpath').value}));pricePreview=d.preview_id;$('#pfpreview').innerHTML=`<p>${d.matched} matched prices found.</p><button onclick="commitPrices()">Import matched prices</button>`}
async function flushAll(){if(prompt('Type FLUSH to delete all Assembly Builder data')==='FLUSH'){await api('flush',json('POST',{confirm:'FLUSH'}));location.reload()}}
async function undo(id){await api('edits/'+id+'/undo',json('POST',{}));dataView()}
function start(){render().catch(error)}start();
</script></body></html>"""


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *_args):
        pass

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
                materials = explode_bom(con, code)
                material_cost = sum((cost_aud(con, row["unit_cost"], row["currency"]) or 0) * row["qty"]
                                    for row in materials)
                labour = cost_aud(con, float(assembly["labour_hours"] or 0) *
                                  float(assembly["labour_rate"] or 0), assembly["labour_currency"]) or 0
                other = sum(cost_aud(con, row["amount"], row["currency"]) or 0 for row in dict_rows(
                    con.execute("SELECT amount,currency FROM assembly_other_costs WHERE assembly_code=?", (code,))))
                return _api_json(self, {"assembly": dict(assembly), "bom": bom, "flags": flags, "files": files,
                                        "parents": parents, "revisions": revisions,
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
                result = landed_cost(exploded_lines=lines, fx=fx, fx_buffer_pct=fx_buffer_pct,
                                     labour_hours=1, labour_rate=labour, labour_currency="AUD",
                                     other_costs=other, destination=dict(destination),
                                     units=number(qs.get("units"), 1))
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
            return _api_json(self, {"error": f"{type(exc).__name__}: {exc}"}, 500)
        finally:
            con.close()

    def do_POST(self):
        parsed = urlparse(self.path)
        path = parsed.path
        con = db()
        try:
            if path in ("/api/import/preview", "/api/files"):
                fields, upload = self.multipart()
                if not upload:
                    return _api_json(self, {"error": "no file uploaded"}, 400)
                name, content = upload
                suffix = Path(name).suffix.lower()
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
                cur = con.execute("INSERT INTO part_costs(part_key,unit_cost,currency,supplier,moq,date,source,note) "
                                  "VALUES(?,?,?,?,?,?,?,?)", (key, number(body.get("unit_cost"), 0),
                                  clean(body.get("currency")).upper() or "AUD", clean(body.get("supplier")),
                                  number(body.get("moq")), clean(body.get("date")), "Manual", clean(body.get("note"))))
                record_edit(con, "part_costs", cur.lastrowid, "created", None, key)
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
                combined, total, missing, per_assembly, assembly_totals = {}, 0.0, set(), {}, {}
                for code, order_qty in order.items():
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
                    unit_aud = cost * (con.execute("SELECT rate_to_aud FROM fx WHERE currency=?",
                                    (line["currency"] or "AUD",)).fetchone() or [0])[0] if cost is not None else None
                    extension = row["qty"] * unit_aud if unit_aud is not None else None
                    if extension is None:
                        missing.add(row["part_key"])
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
                        if row["ext_cost"] is not None:
                            assembly_totals[code] += row["ext_cost"]
                lines.sort(key=lambda x: (x["section"] or "BUILD", x["part_number"] or "", x["description"] or ""))
                return _api_json(self, {"lines": lines, "per_assembly": per_assembly,
                                        "assembly_totals": assembly_totals,
                                        "total": total, "missing": len(missing)})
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
                return self.send_bytes(order_workbook(con, body.get("order", {}),
                                                       number(body.get("overage"), 0) or 0), "order.xlsx",
                                       "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
            if path == "/api/order/pack":
                return self.send_bytes(order_pack(con, body.get("order", {}), body.get("ref", "Order"),
                                                   number(body.get("overage"), 0) or 0),
                                       "order-pack.zip", "application/zip")
            if path == "/api/field":
                table, rowid, field, value = body.get("table"), body.get("id"), body.get("field"), body.get("value")
                allowed = {"assemblies": {"name", "type", "revision", "drawing_ref", "notes", "labour_hours",
                    "labour_rate", "labour_currency", "active"},
                    "bom_lines": {"item", "qty", "part_number_raw", "description", "material", "section", "notes",
                                  "sort"},
                    "parts": {"part_number", "g_number", "description", "material", "classification", "supplier",
                              "supplier_type", "hs_code", "weight_kg", "suggested_code", "notes"}}
                if table not in allowed or field not in allowed[table]:
                    return _api_json(self, {"error": "field is not editable"}, 400)
                col = "code" if table == "assemblies" else "key" if table == "parts" else "id"
                row = con.execute(f"SELECT * FROM {table} WHERE {col}=?", (rowid,)).fetchone()
                if not row:
                    return _api_json(self, {"error": "record not found"}, 404)
                old = row[field]
                if field in ("qty", "labour_hours", "labour_rate", "weight_kg"):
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
                        record_edit(con, table, rowid, field, old, value)
                        con.execute("UPDATE bom_lines SET part_number_raw=?,part_key=? WHERE id=?",
                                    (value, value_for_key, rowid))
                        upsert_bom_part(con, row["assembly_code"],
                                        {**dict(row), "part_number_raw": pn, "description": desc}, new_key)
                        con.commit()
                        return _api_json(self, {"ok": True})
                record_edit(con, table, rowid, field, old, value)
                con.execute(f"UPDATE {table} SET {field}=? WHERE {col}=?", (value, rowid))
                if table == "bom_lines" and field == "description":
                    new_key = part_key(row["part_number_raw"], value)
                    con.execute("UPDATE bom_lines SET part_key=? WHERE id=?", (new_key, rowid))
                    upsert_bom_part(con, row["assembly_code"],
                                    {**dict(row), "description": value}, new_key)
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
                if current.isdigit():
                    revision = str(int(current) + 1)
                elif re.fullmatch(r"[A-Z]", current):
                    revision = chr(ord(current) + 1) if current != "Z" else "AA"
                elif re.fullmatch(r".*\d+", current):
                    match_rev = re.match(r"(.*?)(\d+)$", current)
                    revision = f"{match_rev.group(1)}{int(match_rev.group(2)) + 1}"
                elif re.fullmatch(r".*[A-Z]", current):
                    revision = current[:-1] + (chr(ord(current[-1]) + 1) if current[-1] != "Z" else "AA")
                else:
                    revision = "A"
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
                record_edit(con, "bom_lines", cur.lastrowid, "created", None, code)
                con.commit()
                return _api_json(self, {"ok": True, "id": cur.lastrowid})
            if path == "/api/other-cost":
                code = clean(body.get("assembly_code")).upper()
                cur = con.execute("INSERT INTO assembly_other_costs(assembly_code,name,amount,currency) VALUES(?,?,?,?)",
                                  (code, clean(body.get("name")), number(body.get("amount"), 0),
                                   clean(body.get("currency")).upper() or "AUD"))
                record_edit(con, "assembly_other_costs", cur.lastrowid, "created", None, code)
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
                        record_edit(con, "bom_lines", first["id"], "sort", first["sort"], second["sort"])
                        record_edit(con, "bom_lines", second["id"], "sort", second["sort"], first["sort"])
                        con.execute("UPDATE bom_lines SET sort=? WHERE id=?", (second["sort"], first["id"]))
                        con.execute("UPDATE bom_lines SET sort=? WHERE id=?", (first["sort"], second["id"]))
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
                elif table in ("assemblies", "parts", "bom_lines") and edit["field"] not in ("created", "deleted"):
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
                              "bom_revisions", "edits", "files", "flags", "orders", "assembly_dest"):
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
