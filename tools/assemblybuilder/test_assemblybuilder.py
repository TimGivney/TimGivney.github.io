import io
import json
import threading
import tempfile
import unittest
import zipfile
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

import openpyxl

import assemblybuilder as ab


class AssemblyBuilderTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="assemblybuilder-test-")
        ab.configure_data_dir(Path(self.temp.name) / "AssemblyBuilder")
        self.con = ab.db()

    def tearDown(self):
        self.con.close()
        self.temp.cleanup()

    @contextmanager
    def http_server(self):
        server = ab.ThreadingHTTPServer(("127.0.0.1", 0), ab.Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_address[1]}"
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)

    def request(self, base, method, path, body=None, headers=None):
        payload = json.dumps(body).encode() if body is not None else None
        request = Request(base + path, data=payload, method=method, headers=headers or {})
        try:
            with urlopen(request) as response:
                content = response.read()
                return response.status, content
        except HTTPError as error:
            return error.code, error.read()

    def test_concurrent_gets_and_post_use_independent_database_connections(self):
        with self.http_server() as base:
            with ThreadPoolExecutor(max_workers=21) as pool:
                futures = [pool.submit(self.request, base, "GET", "/api/assemblies") for _ in range(20)]
                futures.append(pool.submit(
                    self.request, base, "POST", "/api/fx",
                    {"currency": "CNY", "rate_to_aud": 0.15},
                    {"Content-Type": "application/json", "X-PB-App": "1"}))
                results = [future.result(timeout=20) for future in futures]
        self.assertEqual([status for status, _ in results], [200] * 21)

    def test_copy_data_folder_rejects_existing_database_without_changes(self):
        target = Path(self.temp.name) / "already-has-data"
        target.mkdir()
        database = target / "assemblies.db"
        database.write_bytes(b"existing database bytes")
        message = "That folder already has Assembly Builder data; choose an empty folder, or switch without copying."

        with self.assertRaisesRegex(ValueError, message):
            ab.copy_data_folder(target)
        self.assertEqual(database.read_bytes(), b"existing database bytes")
        self.assertEqual(list(target.iterdir()), [database])

        with self.http_server() as base:
            status, response = self.request(
                base, "POST", "/api/app-settings",
                {"data_dir": str(target), "copy_current": True},
                {"Content-Type": "application/json", "X-PB-App": "1"})
        self.assertEqual(status, 400)
        self.assertEqual(json.loads(response)["error"], message)
        self.assertEqual(database.read_bytes(), b"existing database bytes")
        self.assertEqual(list(target.iterdir()), [database])

    def add_assembly(self, code, lines):
        self.con.execute("INSERT INTO assemblies(code,name,type,revision) VALUES(?,?,?,?)",
                         (code, code, "ASSEMBLY", "A"))
        for sort, line in enumerate(lines):
            self.con.execute("""INSERT INTO bom_lines(assembly_code,item,qty,part_key,part_number_raw,
                description,material,section,sort) VALUES(?,?,?,?,?,?,?,?,?)""",
                (code, line.get("item", ""), line["qty"], line["key"], line.get("part", ""),
                 line.get("description", ""), line.get("material", ""), line.get("section", "BUILD"), sort))
        self.con.commit()

    def test_nested_explosion_and_cycle_error(self):
        self.con.execute("INSERT INTO parts(key,part_number,description) VALUES('PB-1','PB-1','Impeller')")
        self.con.execute("INSERT INTO assemblies(code,name) VALUES('TOP','Top')")
        self.con.execute("INSERT INTO assemblies(code,name) VALUES('MID','Mid')")
        self.con.execute("INSERT INTO bom_lines(assembly_code,item,qty,part_key) VALUES('TOP','1',3,'MID')")
        self.con.execute("INSERT INTO bom_lines(assembly_code,item,qty,part_key) VALUES('MID','1',2,'PB-1')")
        self.con.commit()
        lines = ab.explode_bom(self.con, "TOP")
        self.assertEqual([(line["part_key"], line["qty"]) for line in lines], [("PB-1", 6)])
        self.con.execute("INSERT INTO bom_lines(assembly_code,item,qty,part_key) VALUES('MID','2',1,'TOP')")
        self.con.commit()
        with self.assertRaisesRegex(ValueError, "cycle detected"):
            ab.explode_bom(self.con, "TOP")

    def test_consolidation_keys_hardware_quotes_and_shared_part(self):
        self.assertEqual(ab.part_key("HARDWARE", 'M8 bolt “30 mm”'), ab.part_key("-", "  M8   bolt ″30 mm″ "))
        self.add_assembly("A1", [{"key": "PB304-A-8B", "part": "PB304-A-8B", "qty": 2},
                                 {"key": ab.part_key("HARDWARE", 'M8 bolt “30 mm”'),
                                  "part": "HARDWARE", "description": 'M8 bolt “30 mm”', "qty": 4}])
        self.add_assembly("A2", [{"key": "PB304-A-8B", "part": "PB304-A-8B", "qty": 3},
                                 {"key": ab.part_key("----", "M8 bolt ″30 mm″"),
                                  "part": "----", "description": "M8 bolt ″30 mm″", "qty": 5}])
        first = ab.explode_bom(self.con, "A1")
        second = ab.explode_bom(self.con, "A2")
        consolidated = {}
        for line in first + second:
            consolidated[line["part_key"]] = consolidated.get(line["part_key"], 0) + line["qty"]
        self.assertEqual(consolidated, {"PB304-A-8B": 5, 'HW:M8 BOLT "30 MM"': 9})

    def test_bom_part_updates_preserve_master_description_without_flagging(self):
        self.add_assembly("ASM-1", [])
        key = ab.part_key("HARDWARE", 'M8 bolt “30 mm”')
        self.con.execute("INSERT INTO parts(key,part_number,description) VALUES(?,?,?)",
                         (key, "HARDWARE", 'M8 bolt “30 mm”'))
        ab.upsert_bom_part(self.con, "ASM-1", {
            "part_number_raw": "HARDWARE", "description": " M8   bolt ″30 mm″ ", "material": "Steel"}, key)
        self.assertEqual(self.con.execute("SELECT COUNT(*) FROM flags").fetchone()[0], 0)
        ab.upsert_bom_part(self.con, "ASM-1", {
            "part_number_raw": "HARDWARE", "description": "M8 washer", "material": "Steel"}, key)
        self.assertEqual(self.con.execute("SELECT COUNT(*) FROM flags").fetchone()[0], 0)
        self.assertEqual(self.con.execute("SELECT description FROM parts WHERE key=?", (key,)).fetchone()[0],
                         'M8 bolt “30 mm”')

    def test_bom_editor_and_master_import_store_unique_pb_resolved_key(self):
        self.con.execute("""INSERT INTO parts(key,part_number,g_number,description)
                            VALUES('REGISTERED-PBX','PBX','G-REGISTERED-PBX','Registered PBX')""")
        self.con.commit()
        self.add_assembly("ASM-EDITOR", [{"key": "OLD-PART", "part": "OLD-PART", "item": "1", "qty": 1}])
        line_id = self.con.execute("SELECT id FROM bom_lines WHERE assembly_code='ASM-EDITOR'").fetchone()[0]
        headers = {"Content-Type": "application/json", "X-PB-App": "1"}
        with self.http_server() as base:
            status, response = self.request(base, "POST", "/api/field",
                {"table": "bom_lines", "id": line_id, "field": "part_number_raw", "value": "PBX"}, headers)
        self.assertEqual(status, 200, response)
        self.assertEqual(self.con.execute(
            "SELECT part_key FROM bom_lines WHERE id=?", (line_id,)).fetchone()[0], "REGISTERED-PBX")

        workbook = openpyxl.Workbook()
        parts = workbook.active
        parts.title = "Parts"
        parts.append(["Part Key", "Part Number", "G-Number", "Description"])
        parts.append(["MASTER-PBX", "PBX", "G-MASTER-PBX", "Master PBX"])
        assemblies = workbook.create_sheet("Assemblies")
        assemblies.append(["Code", "Name", "Type", "Revision", "Drawing Ref", "Notes"])
        assemblies.append(["ASM-MASTER", "Master import", "ASSEMBLY", "A", "", ""])
        bom = workbook.create_sheet("BOM")
        bom.append(["Assembly Code", "Item", "Qty", "Part Number", "Description"])
        bom.append(["ASM-MASTER", "1", 1, "PBX", "Master PBX"])
        path = Path(self.temp.name) / "master-import-alias.xlsx"
        workbook.save(path)

        fresh = ab.db(Path(self.temp.name) / "master-import-db" / "assemblies.db")
        try:
            preview = ab.preview_master_workbook(path, fresh)
            ab.commit_master_workbook(preview["preview_id"], fresh)
            self.assertEqual(fresh.execute(
                "SELECT part_key FROM bom_lines WHERE assembly_code='ASM-MASTER'").fetchone()[0], "MASTER-PBX")
        finally:
            fresh.close()

    def test_starter_shaped_import_keeps_line_descriptions_and_reimports_identically(self):
        wb = openpyxl.Workbook()
        ws = wb.active
        ws.title = "Assemblies"
        ws.append(["Code", "Name", "Type", "Revision", "Drawing Ref", "Notes"])
        ws.append(["ASM-A", "Synthetic assembly A", "ASSEMBLY", "A", "", ""])
        ws.append(["ASM-B", "Synthetic assembly B", "ASSEMBLY", "A", "", ""])
        ws = wb.create_sheet("BOM")
        ws.append(["Assembly Code", "Item", "Qty", "Part Number", "Description", "Material", "Section", "Notes"])
        ws.append(["ASM-A", "1", 2, "PB-100", "Pin used in assembly A", "Steel", "BUILD", ""])
        ws.append(["ASM-B", "1", 3, "PB-100", "Pin used in assembly B", "Steel", "BUILD", ""])
        ws.append(["ASM-A", "2", 4, "HARDWARE", 'M6 bolt “25 mm”', "Steel", "PACK-IN", ""])
        ws.append(["ASM-B", "2", 5, "----", 'M6   bolt ″25 mm″', "Steel", "PACK-IN", ""])
        ws.append(["ASM-A", "3", 1, "-", "M6 locknut", "Steel", "PACK-IN", ""])
        ws = wb.create_sheet("Parts")
        ws.append(["Part Number", "G-Number", "Description", "Material", "Classification", "Supplier Type",
                   "Supplier", "Suggested Code", "Unit Cost", "Currency", "Cost Date", "HS Code", "Weight kg",
                   "Notes"])
        ws.append(["PB-100", "G-100", "Master pin description", "Steel", "Purchased", "OEM",
                   "Synthetic supplier", "PIN-100", 12.5, "AUD", "2026-01-01", "", 0.2, ""])
        ws.append(["HARDWARE", "", 'M6 bolt “25 mm”', "Steel", "Hardware", "OEM",
                   "Synthetic supplier", "M6-25", 0.1, "AUD", "2026-01-01", "", 0.01, ""])
        ws.append(["-", "", "M6 locknut", "Steel", "Hardware", "OEM",
                   "Synthetic supplier", "LOCK-M6", 0.1, "AUD", "2026-01-01", "", 0.01, ""])
        ws = wb.create_sheet("Flags")
        ws.append(["Assembly Code", "Item", "Issue"])
        ws.append(["ASM-A", "9", "Synthetic imported flag"])
        path = Path(self.temp.name) / "starter-shaped.xlsx"
        wb.save(path)

        preview = ab.preview_import(path, self.con)
        self.assertEqual(preview["counts"], {"assemblies": 2, "parts": 3, "prices": 3, "lines": 5, "flags": 1})
        ab.commit_import(preview["preview_id"], ["ASM-A", "ASM-B"], self.con)

        lines = {row["assembly_code"]: row["description"] for row in self.con.execute(
            "SELECT assembly_code,description FROM bom_lines WHERE part_key='PB-100'")}
        self.assertEqual(lines, {"ASM-A": "Pin used in assembly A", "ASM-B": "Pin used in assembly B"})
        master = self.con.execute("SELECT * FROM parts WHERE key='PB-100'").fetchone()
        self.assertEqual(master["description"], "Master pin description")
        self.assertEqual((master["g_number"], master["supplier_type"], master["suggested_code"]),
                         ("G-100", "OEM", "PIN-100"))
        hardware_key = ab.part_key("HARDWARE", 'M6 bolt “25 mm”')
        hardware = self.con.execute("SELECT description,suggested_code FROM parts WHERE key=?",
                                    (hardware_key,)).fetchone()
        self.assertEqual(tuple(hardware), ('M6 bolt “25 mm”', "M6-25"))
        self.assertEqual(self.con.execute("SELECT COUNT(*) FROM flags").fetchone()[0], 1)

        second = ab.preview_import(path, self.con)
        self.assertEqual(second["counts"], {"assemblies": 2, "parts": 0, "prices": 0, "lines": 0, "flags": 0},
                         second["parts"])
        self.assertTrue(all(not row["added"] and not row["removed"] and not row["changed"]
                            for row in second["assemblies"]))
        export_path = Path(self.temp.name) / "roundtrip.xlsx"
        export_path.write_bytes(ab.workbook_export(self.con))
        exported = ab.parse_import(export_path)
        self.assertIn("-", {line["part_number_raw"] for line in exported["bom"]["ASM-A"]})
        roundtrip = ab.preview_import(export_path, self.con)
        self.assertEqual(roundtrip["counts"], {"assemblies": 2, "parts": 0, "prices": 0, "lines": 0, "flags": 0})
        self.assertEqual(ab.safe_cell("----"), "----")

    def test_commit_import_without_assembly_selection_imports_all_bom_lines(self):
        workbook = openpyxl.Workbook()
        assemblies = workbook.active
        assemblies.title = "Assemblies"
        assemblies.append(["Code", "Name", "Type", "Revision"])
        assemblies.append(["ASM-ALL", "All selected by default", "ASSEMBLY", "A"])
        bom = workbook.create_sheet("BOM")
        bom.append(["Assembly Code", "Item", "Qty", "Part Number", "Description"])
        bom.append(["ASM-ALL", "1", 2, "PB-ALL", "Synthetic BOM part"])
        path = Path(self.temp.name) / "starter-no-selection.xlsx"
        workbook.save(path)

        preview = ab.preview_import(path, self.con)
        committed = ab.commit_import(preview["preview_id"], None, self.con)
        self.assertEqual(committed["assemblies"], ["ASM-ALL"])
        self.assertEqual(self.con.execute("SELECT COUNT(*) FROM bom_lines WHERE assembly_code='ASM-ALL'").fetchone()[0],
                         1)
        self.assertIsNotNone(self.con.execute("SELECT 1 FROM parts WHERE key='PB-ALL'").fetchone())

        source = Path(ab.__file__).read_text()
        self.assertIn("async function commitImportV4(){await api('import/commit',json('POST',{preview_id:",
                      source)
        self.assertNotIn("assemblies:[]", source)

    def test_price_exists_ignores_quote_source(self):
        ab.insert_part_cost(self.con, "PB-QUOTE", 12.5, "AUD", "Supplier", 1, "2025-09-01", "Workbook")
        self.con.commit()
        imported = {"part_key": "PB-QUOTE", "unit_cost": 12.5, "currency": "aud", "supplier": "Supplier",
                    "moq": 99, "date": "01/09/2025", "source": "PartsFinder", "note": "other source"}
        self.assertTrue(ab.price_exists(self.con, imported))

    def test_hardware_overage_rounds_up(self):
        self.assertEqual(ab.hardware_qty(5, "HW:M8", overage_pct=10), 6)
        self.assertEqual(ab.hardware_qty(5.2, "PB-1", overage_pct=10), 5.2)

    def test_default_part_flow_matches_master_chain_and_applies_exemptions_and_overrides(self):
        self.con.execute("""INSERT INTO parts(key,part_number,description,exw_cny,tool_cny,moq,
            labour_hours,packaging_usd,weight_kg,duty_exempt,web_rrp_aud)
            VALUES('PB-COST','PB-COST','Synthetic cost part',100,100,10,2,1,0.2,0,100)""")
        self.con.commit()
        result = ab.evaluate_cost_product(self.con, "PB-COST")
        expected_po = (100 * 1.45 * 0.1503) + (2 * 7.5) + 1
        expected_landed = expected_po + (100 * 1.15 * 0.1503 / 10) + (0.2 * 4)
        expected_total = expected_landed * (1 + (7 + 3) / 100)
        self.assertAlmostEqual(result["checkpoints"]["PO value"], expected_po)
        self.assertAlmostEqual(result["checkpoints"]["Landed"], expected_landed)
        self.assertAlmostEqual(result["landed_usd"], expected_total)
        self.assertAlmostEqual(result["checkpoints"]["RRP"], expected_total * 2)

        self.con.execute("UPDATE parts SET duty_exempt=1 WHERE key='PB-COST'")
        self.con.commit()
        exempt = ab.evaluate_cost_product(self.con, "PB-COST")
        self.assertEqual(next(block["contribution"] for block in exempt["blocks"]
                              if block["type"] == "pct_of" and block["label"] == "Duty"), 0)
        self.con.execute("UPDATE parts SET po_value_usd_override=12.34 WHERE key='PB-COST'")
        self.con.commit()
        po_overridden = ab.evaluate_cost_product(self.con, "PB-COST")
        self.assertEqual(po_overridden["checkpoints"]["PO value"], 12.34)
        self.assertAlmostEqual(po_overridden["checkpoints"]["Landed"], expected_landed)
        self.con.execute("UPDATE parts SET landed_usd_override=20 WHERE key='PB-COST'")
        self.con.execute("INSERT INTO destination_overrides(destination,key,value) VALUES('US',"
                         "'internal_markup_pct','50')")
        self.con.commit()
        overridden = ab.evaluate_cost_product(self.con, "PB-COST")
        self.assertEqual(overridden["checkpoints"]["PO value"], 12.34)
        self.assertEqual(overridden["landed_usd"], 20)
        us = ab.evaluate_cost_product(self.con, "PB-COST", destination="US")
        self.assertAlmostEqual(next(block["value_after"] for block in us["blocks"]
                                    if block["type"] == "markup"), 150)

    def test_master_duty_exemption_applies_only_to_australia(self):
        self.con.execute("""INSERT INTO parts(key,part_number,exw_cny,weight_kg,duty_exempt)
                            VALUES('P-AU-EXEMPT','P-AU-EXEMPT',100,1,1)""")
        self.con.commit()

        au = ab.evaluate_cost_product(self.con, "P-AU-EXEMPT", "part", "AU")
        us = ab.evaluate_cost_product(self.con, "P-AU-EXEMPT", "part", "US")
        self.assertEqual((au["duty_pct"], au["duty_source"]), (0, "exempt"))
        self.assertEqual((us["duty_pct"], us["duty_source"]), (48, "destination"))

        self.con.execute("""INSERT INTO product_dest_duty(product_code,destination,duty_pct)
                            VALUES('P-AU-EXEMPT','US',0)""")
        self.con.commit()
        us_product_exempt = ab.evaluate_cost_product(self.con, "P-AU-EXEMPT", "part", "US")
        self.assertEqual((us_product_exempt["duty_pct"], us_product_exempt["duty_source"]),
                         (0, "product"))

    def test_master_landed_and_freight_overrides_are_australia_only(self):
        self.con.execute("""INSERT INTO parts(key,part_number,exw_cny,weight_kg,duty_exempt,
                            po_value_usd_override,landed_checkpoint_usd_override,landed_usd_override,
                            freight_usd_override)
                            VALUES('P-AU-OVERRIDE','P-AU-OVERRIDE',100,1,1,123,300,456,99)""")
        self.con.commit()

        au = ab.evaluate_cost_product(self.con, "P-AU-OVERRIDE", "part", "AU")
        us = ab.evaluate_cost_product(self.con, "P-AU-OVERRIDE", "part", "US")
        self.assertEqual(au["po_value_usd"], 123)
        self.assertEqual(au["checkpoints"]["Landed"], 300)
        self.assertEqual(au["landed_usd"], 456)
        self.assertEqual(next(block["override"]["override_value"] for block in au["blocks"]
                              if block["type"] == "freight_kg"), 99)
        self.assertEqual(us["duty_pct"], 48)
        self.assertEqual(us["duty_source"], "destination")
        self.assertNotEqual(us["po_value_usd"], 123)
        self.assertNotEqual(us["checkpoints"]["Landed"], 300)
        self.assertNotEqual(us["landed_usd"], 456)
        self.assertEqual(us["landed_usd"], us["checkpoints"]["Total landed"])
        self.assertIsNone(us["blocks"][next(index for index, block in enumerate(us["blocks"])
                                           if block["type"] == "freight_kg")]["override"])
        self.assertTrue(us["au_sheet_overrides_ignored"])
        self.assertFalse(au["au_sheet_overrides_ignored"])

    def test_assembly_reference_and_typed_overrides_are_australia_only(self):
        self.con.execute("""INSERT INTO assemblies(code,name,type,exw_cny,weight_kg,duty_exempt,
                            reference_landed_usd,po_value_usd_override,landed_checkpoint_usd_override)
                            VALUES('ASM-AU-OVERRIDE','Assembly override','ASSEMBLY',100,1,1,
                                   952,125,300)""")
        self.con.commit()

        au = ab.evaluate_cost_product(self.con, "ASM-AU-OVERRIDE", "assembly", "AU")
        us = ab.evaluate_cost_product(self.con, "ASM-AU-OVERRIDE", "assembly", "US")
        self.assertEqual(au["po_value_usd"], 125)
        self.assertEqual(au["checkpoints"]["Landed"], 300)
        self.assertEqual(au["landed_usd"], 952)
        self.assertEqual(us["duty_pct"], 48)
        self.assertEqual(us["duty_source"], "destination")
        self.assertNotEqual(us["po_value_usd"], 125)
        self.assertNotEqual(us["checkpoints"]["Landed"], 300)
        self.assertNotEqual(us["landed_usd"], 952)
        self.assertEqual(us["landed_usd"], us["checkpoints"]["Total landed"])
        self.assertIsNone(us["reference_landed_usd"])
        self.assertTrue(us["au_sheet_overrides_ignored"])

    def test_cost_dashboard_rows_flag_ignored_australia_overrides(self):
        self.con.execute("""INSERT INTO parts(key,part_number,exw_cny,duty_exempt,freight_usd_override)
                            VALUES('P-AU-FLAG','P-AU-FLAG',100,1,5)""")
        self.con.commit()

        au = next(row for row in ab.cost_dashboard_rows(self.con, "part", "AU") if row["code"] == "P-AU-FLAG")
        us = next(row for row in ab.cost_dashboard_rows(self.con, "part", "US") if row["code"] == "P-AU-FLAG")
        eu = next(row for row in ab.cost_dashboard_rows(self.con, "part", "EU") if row["code"] == "P-AU-FLAG")
        self.assertFalse(au["au_sheet_overrides_ignored"])
        self.assertTrue(us["au_sheet_overrides_ignored"])
        self.assertTrue(eu["au_sheet_overrides_ignored"])

    def test_cost_dashboard_table_columns_follow_data_order_and_fit_small_viewports(self):
        source = Path(ab.__file__).read_text()
        self.assertIn("const columnSpecs=[{field:'image'", source)
        self.assertIn("<th data-field=\"${column.field}\"", source)
        self.assertIn("<td data-field=\"image\">${imageMarkup", source)
        self.assertIn("data-show-extra=\"${showMore?'1':'0'}\"", source)
        self.assertIn("More columns", source)
        self.assertIn("AU sheet figure ignored", source)
        self.assertIn(".cost-dashboard-table{table-layout:fixed;width:100%;min-width:0;font-size:11px}", source)
        self.assertIn("setTimeout(()=>render().catch(error),0)", source)

    def test_non_china_origin_uses_origin_fx_and_route_settings(self):
        self.con.execute("INSERT OR REPLACE INTO fx_usd(currency,usd_per_unit,updated) VALUES('ZAR',0.05,'test')")
        self.con.execute("""INSERT INTO parts(key,part_number,description,origin,origin_currency,origin_cost,weight_kg)
                            VALUES('ZA-PART','ZA-PART','South African part','ZA','ZAR',100,0)""")
        self.con.execute("""INSERT INTO destination_overrides(destination,key,value)
                            VALUES('ZA>US','duty_pct','10')""")
        self.con.commit()

        result = ab.evaluate_cost_product(self.con, "ZA-PART", "part", "US")
        self.assertEqual(result["origin"], "ZA")
        self.assertEqual(result["duty_pct"], 10)
        self.assertEqual(result["duty_source"], "route")
        self.assertAlmostEqual(result["po_value_usd"], 5)
        self.assertAlmostEqual(result["landed_usd"], 5.65)

        self.con.execute("DELETE FROM destination_overrides WHERE destination='ZA>US' AND key='duty_pct'")
        self.con.commit()
        default_us = ab.evaluate_cost_product(self.con, "ZA-PART", "part", "US")
        self.assertEqual(default_us["duty_pct"], 48)
        self.assertEqual(default_us["duty_source"], "destination")

    def test_origin_matching_destination_is_local_only_for_that_destination(self):
        self.con.execute("""INSERT INTO parts(key,part_number,description,origin,origin_currency,origin_cost)
                            VALUES('US-LOCAL','US-LOCAL','US local part','US','USD',100)""")
        self.con.commit()
        us = ab.evaluate_cost_product(self.con, "US-LOCAL", "part", "US")
        au = ab.evaluate_cost_product(self.con, "US-LOCAL", "part", "AU")
        self.assertTrue(us["local_supply"])
        self.assertIsNone(us["landed_usd"])
        self.assertFalse(au["local_supply"])
        self.assertAlmostEqual(au["po_value_usd"], 100)

    def test_assembly_paint_is_marked_up_before_fx_in_both_flows(self):
        self.con.execute("""INSERT INTO assemblies(code,name,type,exw_cny,paint_hours,paint_rate_cny,
                            paint_material_cny,paint_tools_cny)
                            VALUES('ASM-PAINT-SYNTHETIC','Paint fixture','ASSEMBLY',100,0.25,25,50,0)""")
        self.con.execute("INSERT INTO parts(key,part_number,exw_cny) VALUES('PAINT-COMP','PAINT-COMP',100)")
        self.con.execute("""INSERT INTO assemblies(code,name,type,paint_hours,paint_rate_cny,paint_material_cny,
                            paint_tools_cny) VALUES('ASM-PAINT-ROLLUP','Paint rollup','ASSEMBLY',0.25,25,50,0)""")
        self.con.execute("""INSERT INTO bom_lines(assembly_code,item,qty,part_key,description)
                            VALUES('ASM-PAINT-ROLLUP','1',1,'PAINT-COMP','Component')""")
        self.con.commit()

        assembly = ab.evaluate_cost_product(self.con, "ASM-PAINT-SYNTHETIC", "assembly", "AU")
        self.assertAlmostEqual(assembly["po_value_usd"], (100 + 56.25) * 1.45 * 0.1503)
        self.assertIn("paint", [block["type"] for block in ab.get_cost_flow(self.con, "assembly", "AU")])
        rollup = ab.evaluate_cost_product(self.con, "ASM-PAINT-ROLLUP", "assembly_bom", "AU")
        self.assertAlmostEqual(rollup["po_value_usd"], (100 + 56.25) * 1.45 * 0.1503)
        self.assertIn("paint", [block["type"] for block in ab.get_cost_flow(self.con, "assembly_bom", "AU")])

    def test_non_china_assembly_paint_is_converted_into_origin_currency(self):
        self.con.execute("INSERT OR REPLACE INTO fx_usd(currency,usd_per_unit,updated) "
                         "VALUES('ZAR',0.05,'test')")
        self.con.execute("""INSERT INTO assemblies(code,name,type,origin,origin_currency,origin_cost,
                            paint_hours,paint_rate_cny,paint_material_cny,paint_tools_cny)
                            VALUES('ASM-ZA-PAINT','ZA paint','ASSEMBLY','ZA','ZAR',100,0.25,25,50,0)""")
        self.con.commit()

        result = ab.evaluate_cost_product(self.con, "ASM-ZA-PAINT", "assembly", "US")
        expected = 100 * 0.05 + 56.25 * 0.1503
        self.assertAlmostEqual(result["po_value_usd"], expected)

    def test_seed_cost_defaults_preserves_disabled_legacy_assembly_blocks(self):
        blocks = ab.default_cost_flow("assembly_bom")
        blocks[2]["enabled"] = False
        self.con.execute("UPDATE cost_flows SET blocks_json=? WHERE scope='assembly' AND destination='AU'",
                         (json.dumps(blocks),))
        self.con.commit()

        ab.seed_cost_defaults(self.con)
        saved = ab.get_cost_flow(self.con, "assembly", "AU")
        labour = next(block for block in saved if block["type"] == "labour")
        self.assertFalse(labour["enabled"])

    def test_duty_resolution_precedence_and_exemption(self):
        self.con.execute("INSERT OR REPLACE INTO cost_settings(key,value) VALUES('duty_pct','1')")
        self.con.execute("""INSERT INTO parts(key,part_number,exw_cny,hs_code)
                            VALUES('P-DUTY','P-DUTY',100,'HS-123')""")
        self.con.execute("""INSERT INTO destination_overrides(destination,key,value)
                            VALUES('AU','duty_pct','2'),('CN>AU','duty_pct','3')""")
        self.con.execute("INSERT INTO hs_duty(destination,hs_code,duty_pct) VALUES('AU','HS-123',4)")
        self.con.execute("INSERT INTO product_dest_duty(product_code,destination,duty_pct) VALUES('P-DUTY','AU',5)")
        self.con.commit()

        def resolved():
            result = ab.evaluate_cost_product(self.con, "P-DUTY", "part", "AU")
            return result["duty_pct"], result["duty_source"]

        self.assertEqual(resolved(), (5, "product"))
        self.con.execute("DELETE FROM product_dest_duty")
        self.con.commit()
        self.assertEqual(resolved(), (4, "HS"))
        self.con.execute("DELETE FROM hs_duty")
        self.con.commit()
        self.assertEqual(resolved(), (3, "route"))
        self.con.execute("DELETE FROM destination_overrides WHERE destination='CN>AU'")
        self.con.commit()
        self.assertEqual(resolved(), (2, "destination"))
        self.con.execute("DELETE FROM destination_overrides WHERE destination='AU'")
        self.con.commit()
        self.assertEqual(resolved(), (1, "default"))
        self.con.execute("UPDATE parts SET duty_exempt=1 WHERE key='P-DUTY'")
        self.con.commit()
        self.assertEqual(resolved(), (0, "exempt"))

    def test_europe_cost_dashboard_is_blank_until_europe_override(self):
        self.con.execute("INSERT INTO parts(key,part_number,exw_cny,web_rrp_aud) VALUES('P-EU','P-EU',100,200)")
        self.con.commit()
        result = ab.evaluate_cost_product(self.con, "P-EU", "part", "EU")
        row = next(row for row in ab.cost_dashboard_rows(self.con, "part", "EU") if row["code"] == "P-EU")
        self.assertTrue(result["unpriced"])
        self.assertEqual(result["missing_reason"], "Europe rates not set")
        self.assertIsNone(result["landed_usd"])
        self.assertIsNone(result["landed_aud"])
        self.assertIsNone(result["web"]["margin_pct"])
        self.assertFalse(result["web"]["below_target"])
        self.assertTrue(row["unpriced"])
        self.assertIsNone(row["landed_usd"])

    def test_cost_workbook_maps_moq_separates_shared_pb_and_routes_assembly_rows(self):
        self.con.execute("""INSERT INTO parts(key,part_number,g_number,description)
                            VALUES('PB-SHARED','PB-SHARED','G-SHARED','Existing shared-PB part')""")
        self.add_assembly("ASM-USE", [{"key": "PB-SHARED", "part": "PB-SHARED", "item": "1", "qty": 1}])
        self.con.execute("INSERT INTO parts(key,part_number) VALUES('KIT-OLD','KIT-OLD')")
        self.con.execute("INSERT INTO parts(key,part_number,description) VALUES('ASM-USED','ASM-USED','Legacy assembly row')")
        self.con.execute("INSERT INTO bom_lines(assembly_code,item,qty,part_key,part_number_raw) "
                         "VALUES('ASM-USE','2',1,'ASM-USED','ASM-USED')")
        workbook = openpyxl.Workbook()
        master = workbook.active
        master.title = "Master"
        master.append(["Part Number", "Drawing Number", "Description", "HS Code", "Weight kg",
                       "Tool Cost CNY", "Armortise Per MOQ USD", "MoQ", "EXW China CNY",
                       "Labour China Hours", "Packaging USD", "PB PO Value USD",
                       "Landed Cost/Unit USD", "Total Landed Cost/Unit USD", "RRP Web AUD"])
        master.append(["G-SHARED", "PB-SHARED", "First shared row", "HS1", 0.5,
                       10, 999, 3, 10, 1, 0.25, None, None, None, 100])
        master.append(["G-OTHER", "PB-SHARED", "Second shared part", "HS2", 0.8,
                       40, 888, 5, 15, 2, 0.5, None, None, None, 120])
        master.append(["G-SHARED", "PB-SHARED", "Last shared row", "HS1", 0.6,
                       60, 777, 4, 20, 3, 0.75, None, None, None, 150])
        master.append(["ASM-900", "ASM-DWG", "Synthetic assembly", "HS9", 8,
                       None, None, None, 300, 4, None, 44.5, 50, 55, 180])
        master["N5"] = "=M5+X5"
        master.append(["KIT-900", "", "Synthetic kit row", "", None,
                       None, None, None, 1, None, None, None, None, None, None])
        path = Path(self.temp.name) / "synthetic-cost.xlsx"
        workbook.save(path)

        preview = ab.preview_cost_workbook(path, self.con)
        self.assertEqual(preview["counts"]["master_rows"], 3)
        self.assertGreaterEqual(preview["counts"]["flags"], 2)
        ab.commit_cost_workbook(preview["preview_id"], self.con)

        shared = self.con.execute("SELECT * FROM parts WHERE key='PB-SHARED'").fetchone()
        other = self.con.execute("SELECT * FROM parts WHERE key='G-OTHER'").fetchone()
        self.assertEqual((shared["g_number"], shared["moq"], shared["tool_cny"], shared["exw_cny"]),
                         ("G-SHARED", 3, 10, 10))
        self.assertEqual(shared["description"], "Existing shared-PB part")
        self.assertEqual((other["g_number"], other["part_number"], other["moq"]), ("G-OTHER", "PB-SHARED", 5))
        self.assertIsNone(self.con.execute("SELECT 1 FROM parts WHERE key IN ('ASM-900','KIT-900')").fetchone())
        self.assertIsNone(self.con.execute("SELECT 1 FROM parts WHERE key='KIT-OLD'").fetchone())
        self.assertIsNotNone(self.con.execute("SELECT 1 FROM parts WHERE key='ASM-USED'").fetchone())
        assembly = self.con.execute("""SELECT exw_cny,weight_kg,hs_code,po_value_usd_override,
                                      landed_checkpoint_usd_override,web_rrp_aud,duty_exempt
                                      FROM assemblies WHERE code='ASM-900'""").fetchone()
        self.assertEqual(tuple(assembly), (300, 8, "HS9", 44.5, 50, 180, 1))
        issues = [row["issue"] for row in self.con.execute(
            "SELECT issue FROM flags WHERE assembly_code='ASM-USE'")]
        self.assertTrue(any("duplicate row in cost sheet" in issue and
                            "using row 2 with lower EXW CNY" in issue for issue in issues))
        self.assertTrue(any("PB-SHARED shared by G-OTHER, G-SHARED" in issue and
                            "use G-SHARED of existing part" in issue for issue in issues))
        all_flags = [row["issue"] for row in self.con.execute("SELECT issue FROM flags")]
        self.assertTrue(any("Assembly row: ASM-USED is retained" in issue for issue in all_flags))
        self.assertTrue(any("existing \"Existing shared-PB part\"" in issue and
                            "cost sheet \"First shared row\"" in issue for issue in all_flags))

        second = ab.preview_cost_workbook(path, self.con)
        self.assertEqual(second["counts"]["changed"], 0, second["changes"])

    def test_cost_import_flags_pb_collision_with_existing_bom_identity(self):
        self.con.execute("INSERT INTO parts(key,part_number,g_number,description) "
                         "VALUES('G-EXISTING','PB-720-8MGT-15-G','G-EXISTING','Existing belt')")
        self.con.execute("INSERT INTO assemblies(code,name,type) VALUES('ASM-COLLISION','Collision','ASSEMBLY')")
        self.con.execute("INSERT INTO bom_lines(assembly_code,item,qty,part_key,part_number_raw) "
                         "VALUES('ASM-COLLISION','1',1,'G-EXISTING','PB-720-8MGT-15-G')")
        self.con.commit()
        workbook = openpyxl.Workbook()
        master = workbook.active
        master.title = "Master"
        master.append(["Part Number", "Drawing Number", "Description", "EXW China CNY", "MoQ"])
        master.append(["G-NEW", "PB-720-8MGT-15-G", "New clamp", 10, 1])
        path = Path(self.temp.name) / "shared-pb-existing.xlsx"
        workbook.save(path)

        preview = ab.preview_cost_workbook(path, self.con)
        collision = next(flag for flag in preview["changes"]["flags"]
                         if "PB-720-8MGT-15-G shared by" in flag["issue"])
        self.assertEqual(collision["assembly_code"], "ASM-COLLISION")
        self.assertIn("G-EXISTING, G-NEW", collision["issue"])
        self.assertIn("use G-EXISTING of existing part", collision["issue"])
        self.assertEqual(preview["changes"]["parts"][0]["key"], "G-NEW")

    def test_kit_and_assembly_flows_roll_up_children(self):
        self.con.execute("""INSERT INTO parts(key,part_number,description,exw_cny,labour_hours,weight_kg)
                            VALUES('PB-ROLL','PB-ROLL','Synthetic roll-up part',10,0,0)""")
        self.con.execute("INSERT INTO assemblies(code,name,type,labour_cny) VALUES('KIT-ROLL','Kit','KIT',20)")
        self.con.execute("INSERT INTO assemblies(code,name,type,labour_cny,labour_hours,packaging_usd,weight_kg) "
                         "VALUES('ASM-ROLL','Assembly','ASSEMBLY',20,2,2,0.5)")
        self.con.execute("INSERT INTO bom_lines(assembly_code,item,qty,part_key) VALUES('KIT-ROLL','1',2,'PB-ROLL')")
        self.con.execute("INSERT INTO bom_lines(assembly_code,item,qty,part_key) VALUES('ASM-ROLL','1',3,'PB-ROLL')")
        self.con.commit()
        part = ab.evaluate_cost_product(self.con, "PB-ROLL")
        kit = ab.evaluate_cost_product(self.con, "KIT-ROLL", "kit")
        self.assertAlmostEqual(kit["landed_usd"], 2 * part["landed_usd"] + 20 * 0.1503)
        assembly = ab.evaluate_cost_product(self.con, "ASM-ROLL", "assembly")
        expected_po = 3 * part["po_value_usd"] + (20 * 0.1503) + 2
        expected_landed = expected_po + 0.5 * 4
        self.assertAlmostEqual(assembly["po_value_usd"], expected_po)
        self.assertAlmostEqual(assembly["landed_usd"], expected_landed * 1.10)
        self.assertTrue(assembly["fallback_from_bom"])

        assembly_dashboard = next(row for row in ab.cost_dashboard_rows(self.con, "assembly", "AU")
                                  if row["code"] == "ASM-ROLL")
        self.assertIsNone(assembly_dashboard["china_price_usd"])
        self.assertAlmostEqual(assembly_dashboard["landed_usd"], assembly["landed_usd"])
        self.con.execute("UPDATE assemblies SET exw_cny=100,reference_landed_usd=25 WHERE code='ASM-ROLL'")
        self.con.commit()
        china = ab.evaluate_cost_product(self.con, "ASM-ROLL", "assembly")
        bom = ab.evaluate_cost_product(self.con, "ASM-ROLL", "assembly_bom")
        dashboard = next(row for row in ab.cost_dashboard_rows(self.con, "assembly", "AU")
                         if row["code"] == "ASM-ROLL")
        self.assertFalse(china["fallback_from_bom"])
        self.assertNotEqual(china["landed_usd"], bom["landed_usd"])
        self.assertAlmostEqual(dashboard["china_price_usd"], china["po_value_usd"])
        self.assertAlmostEqual(dashboard["bom_rollup_usd"], bom["landed_usd"])
        self.assertAlmostEqual(dashboard["your_figure_usd"], 25)

    def test_kit_rollup_excludes_duty_for_local_components(self):
        self.con.execute("INSERT OR REPLACE INTO cost_settings(key,value) VALUES('hedge_pct','0')")
        self.con.execute("""INSERT INTO parts(key,part_number,origin,origin_currency,origin_cost,weight_kg)
                            VALUES('P-ORIGIN-LOCAL','P-ORIGIN-LOCAL','US','USD',100,0)""")
        self.con.execute("""INSERT INTO parts(key,part_number,exw_cny,local_supply,weight_kg)
                            VALUES('P-FLAG-LOCAL','P-FLAG-LOCAL',100,1,0)""")
        self.con.execute("INSERT INTO assemblies(code,name,type) VALUES('KIT-LOCAL-ROLLUP','Local kit','KIT')")
        self.con.executemany("""INSERT INTO bom_lines(assembly_code,item,qty,part_key)
                                VALUES('KIT-LOCAL-ROLLUP',?,1,?)""",
                             [("1", "P-ORIGIN-LOCAL"), ("2", "P-FLAG-LOCAL")])
        self.con.execute("INSERT INTO assemblies(code,name,type) "
                         "VALUES('ASM-LOCAL-ROLLUP','Local assembly','ASSEMBLY')")
        self.con.execute("""INSERT INTO bom_lines(assembly_code,item,qty,part_key)
                            VALUES('ASM-LOCAL-ROLLUP','1',1,'KIT-LOCAL-ROLLUP')""")
        self.con.commit()

        kit = ab.evaluate_cost_product(self.con, "KIT-LOCAL-ROLLUP", "kit", "US")
        assembly = ab.evaluate_cost_product(self.con, "ASM-LOCAL-ROLLUP", "assembly", "US")
        expected = 100 + 100 * 1.45 * 0.1503
        self.assertAlmostEqual(kit["landed_usd"], expected)
        self.assertAlmostEqual(assembly["po_value_usd"], expected)

    def test_unpriced_kit_does_not_report_partial_landed_or_margins(self):
        self.con.execute("""INSERT INTO parts(key,part_number,description,exw_cny,weight_kg)
                            VALUES('P-PRICED','P-PRICED','Priced child',10,0)""")
        self.con.execute("""INSERT INTO parts(key,part_number,description)
                            VALUES('P-UNPRICED','P-UNPRICED','Unpriced child')""")
        self.con.execute("""INSERT INTO assemblies(code,name,type,web_rrp_aud)
                            VALUES('KIT-PARTIAL','Partial kit','KIT',100)""")
        self.con.execute("""INSERT INTO bom_lines(assembly_code,item,qty,part_key) VALUES
                            ('KIT-PARTIAL','1',1,'P-PRICED'),('KIT-PARTIAL','2',1,'P-UNPRICED')""")
        self.con.commit()

        result = ab.evaluate_cost_product(self.con, "KIT-PARTIAL", "kit")
        self.assertTrue(result["unpriced"])
        self.assertIsNone(result["landed_aud"])
        for key in ("web", "sheet_web", "tier1", "tier2"):
            self.assertIsNone(result[key]["margin_pct"])
            self.assertFalse(result[key]["below_target"])
        rows = ab.cost_dashboard_rows(self.con, "kit", "AU", below_target=True)
        self.assertNotIn("KIT-PARTIAL", {row["code"] for row in rows})

    def test_assembly_reference_landed_and_margin_toggle_to_calculated(self):
        self.con.execute("""INSERT INTO assemblies
            (code,name,type,exw_cny,weight_kg,reference_landed_usd,web_rrp_aud)
            VALUES('ASM-REF','Reference assembly','ASSEMBLY',100,0,150,400)""")
        self.con.commit()
        reference = ab.evaluate_cost_product(self.con, "ASM-REF", "assembly")
        self.assertEqual(reference["landed_usd"], 150)
        self.assertAlmostEqual(reference["web"]["margin_pct"], (1 - 150 / 0.68 / 400) * 100)
        calculated = reference["calculated_landed_usd"]
        self.assertNotEqual(calculated, 150)
        self.con.execute("""INSERT INTO cost_override_choices
            (product_scope,product_code,checkpoint,use_calculated) VALUES('assembly','ASM-REF','Total landed',1)""")
        self.con.commit()
        selected = ab.evaluate_cost_product(self.con, "ASM-REF", "assembly")
        self.assertAlmostEqual(selected["landed_usd"], calculated)
        self.assertAlmostEqual(selected["web"]["margin_pct"], (1 - calculated / 0.68 / 400) * 100)

    def test_assembly_typed_landed_checkpoint_duty_exempt_applies_hedge_only(self):
        self.con.execute("""INSERT INTO assemblies
            (code,name,type,exw_cny,weight_kg,landed_checkpoint_usd_override,duty_exempt)
            VALUES('ASM-V','Typed V','ASSEMBLY',100,0,660,1)""")
        self.con.commit()
        result = ab.evaluate_cost_product(self.con, "ASM-V", "assembly")
        self.assertAlmostEqual(result["landed_usd"], 660 * 1.03)

    def test_assembly_without_bom_is_unpriced_not_zero(self):
        self.con.execute("INSERT INTO assemblies(code,name,type) VALUES('ASM-EMPTY','Empty assembly','ASSEMBLY')")
        self.con.commit()
        with self.http_server() as base:
            status, content = self.request(
                base, "GET", "/api/cost-flow?code=ASM-EMPTY&scope=assembly&destination=AU")
        result = json.loads(content)["result"]
        self.assertEqual(status, 200, content)
        self.assertTrue(result["unpriced"])
        self.assertTrue(result["no_bom"])
        self.assertIsNone(result["china_price_usd"])
        self.assertIsNone(result["bom_rollup_usd"])
        dashboard_row = next(row for row in ab.cost_dashboard_rows(self.con, "assembly", "AU")
                             if row["code"] == "ASM-EMPTY")
        self.assertTrue(dashboard_row["bom_rollup_no_bom"])
        self.assertIsNone(dashboard_row["bom_rollup_usd"])

    def test_cost_import_flags_kit_component_quantity_differences(self):
        self.con.execute("INSERT INTO parts(key,part_number,g_number,description,exw_cny) "
                         "VALUES('G-KIT','PB-KIT','G-KIT','Kit child',10)")
        self.con.execute("INSERT INTO assemblies(code,name,type) VALUES('KIT-QTY','Kit','KIT')")
        self.con.execute("INSERT INTO bom_lines(assembly_code,item,qty,part_key) VALUES('KIT-QTY','1',2,'G-KIT')")
        self.con.commit()
        workbook = openpyxl.Workbook()
        master = workbook.active
        master.title = "Master"
        master.append(["Part Number", "Drawing Number", "Description", "EXW China CNY", "MoQ"])
        master.append(["G-KIT", "PB-KIT", "Kit child", 10, 1])
        kits = workbook.create_sheet("Kits_Sell")
        kits.append(["Part Number", "Qty", "Description", "Labour+Packaging CNY", "RRP AUD",
                     "Total Landed USD", "Landed Total Cost AUD"])
        kits.append(["KIT-QTY", None, "Kit quantity test", 0, 100, 10, 15.09])
        kits.append(["G-KIT", 4, "Kit child", None, None, None, None])
        path = Path(self.temp.name) / "kit-quantities.xlsx"
        workbook.save(path)
        preview = ab.preview_cost_workbook(path, self.con)
        self.assertTrue(any("qty sheet 4 vs app 2" in flag["issue"]
                            for flag in preview["changes"]["flags"]))

    def test_cost_flow_api_saves_flow_and_recomputes_inputs(self):
        self.con.execute("INSERT INTO parts(key,part_number,description,exw_cny) "
                         "VALUES('PB-API','PB-API','Synthetic API part',10)")
        self.con.commit()
        blocks = [
            {"id": "raw", "type": "exw", "label": "EXW", "enabled": True, "params": {}},
            {"id": "fx", "type": "fx", "label": "FX", "enabled": True, "params": {"from": "CNY"}},
            {"id": "landed", "type": "checkpoint", "label": "Total landed", "enabled": True,
             "params": {"name": "Total landed"}},
        ]
        with self.http_server() as base:
            status, _ = self.request(base, "POST", "/api/cost-flow",
                                     {"scope": "part", "destination": "AU", "blocks": blocks},
                                     {"Content-Type": "application/json", "X-PB-App": "1"})
            self.assertEqual(status, 200)
            status, content = self.request(base, "GET", "/api/cost-flow?code=PB-API&scope=part&destination=AU")
            self.assertEqual(status, 200)
            result = json.loads(content)["result"]
            self.assertAlmostEqual(result["landed_usd"], 10 * 0.1503)

            status, _ = self.request(base, "POST", "/api/cost-input",
                                     {"scope": "part", "code": "PB-API", "field": "exw_cny", "value": 20},
                                     {"Content-Type": "application/json", "X-PB-App": "1"})
            self.assertEqual(status, 200)
            status, content = self.request(base, "GET", "/api/cost-flow?code=PB-API&scope=part&destination=AU")
        self.assertEqual(status, 200)
        self.assertAlmostEqual(json.loads(content)["result"]["landed_usd"], 20 * 0.1503)

    def test_non_china_assembly_quote_without_exw_uses_origin_cost(self):
        self.con.execute("INSERT OR REPLACE INTO fx_usd(currency,usd_per_unit,updated) "
                         "VALUES('ZAR',0.05,'test')")
        self.con.execute("INSERT INTO parts(key,part_number,exw_cny,weight_kg) "
                         "VALUES('P-ZA-CHILD','P-ZA-CHILD',1000,0)")
        self.con.execute("""INSERT INTO assemblies(code,name,type,origin,origin_currency,origin_cost,weight_kg)
                            VALUES('ASM-ZA-QUOTE','ZA quote','ASSEMBLY','ZA','ZAR',100,0)""")
        self.con.execute("""INSERT INTO bom_lines(assembly_code,item,qty,part_key,description)
                            VALUES('ASM-ZA-QUOTE','1',1,'P-ZA-CHILD','Expensive fallback child')""")
        self.con.commit()

        result = ab.evaluate_cost_product(self.con, "ASM-ZA-QUOTE", "assembly", "US")
        self.assertFalse(result["fallback_from_bom"])
        self.assertFalse(result["unpriced"])
        self.assertAlmostEqual(result["po_value_usd"], 100 * 0.05)

    def test_flow_fx_editor_uses_non_china_origin_currency(self):
        source = Path(ab.__file__).read_text()
        start = source.index("const costFlowV4Base=costingView;")
        end = source.index("document.addEventListener('change',event=>{const el=event.target.closest('[data-action=\"cost-flow-fx\"]')",
                           start)
        fx_editor = source[start:end]
        self.assertIn("product.origin_currency", fx_editor)
        self.assertIn("data-currency=\"${esc(currency)}\"", fx_editor)

    def test_cost_setting_input_prefers_route_destination(self):
        source = Path(ab.__file__).read_text()
        start = source.index("async function saveCostSettingInput")
        end = source.index("async function saveCostProductInput", start)
        helper = source[start:end]
        self.assertIn("destination:el.dataset.destination||window.costFlowDestination", helper)

    def test_duty_and_origin_apis_update_costing(self):
        self.con.execute("""INSERT INTO parts(key,part_number,exw_cny,hs_code)
                            VALUES('P-API-DUTY','P-API-DUTY',100,'HS-API')""")
        self.con.commit()
        headers = {"Content-Type": "application/json", "X-PB-App": "1"}
        with self.http_server() as base:
            status, _ = self.request(base, "POST", "/api/hs-duty",
                                     {"destination": "US", "hs_code": "HS-API", "duty_pct": 8}, headers)
            self.assertEqual(status, 200)
            status, _ = self.request(base, "POST", "/api/product-duty",
                                     {"product_code": "P-API-DUTY", "destination": "US", "duty_pct": 12}, headers)
            self.assertEqual(status, 200)
            status, content = self.request(base, "GET",
                                           "/api/cost-flow?code=P-API-DUTY&scope=part&destination=US")
            self.assertEqual(status, 200)
            result = json.loads(content)["result"]
            self.assertEqual((result["duty_pct"], result["duty_source"]), (12, "product"))
            status, _ = self.request(base, "POST", "/api/product-duty",
                                     {"product_code": "P-API-DUTY", "destination": "US", "duty_pct": None},
                                     headers)
            self.assertEqual(status, 200)
            status, content = self.request(base, "GET",
                                           "/api/cost-flow?code=P-API-DUTY&scope=part&destination=US")
            self.assertEqual(status, 200)
            result = json.loads(content)["result"]
            self.assertEqual((result["duty_pct"], result["duty_source"]), (8, "HS"))
            self.con.execute("DELETE FROM hs_duty WHERE destination='US' AND hs_code='HS-API'")
            self.con.commit()
            status, _ = self.request(base, "POST", "/api/cost-input",
                                     {"scope": "part", "code": "P-API-DUTY", "field": "origin", "value": "ZA"},
                                     headers)
            self.assertEqual(status, 200)
            status, _ = self.request(base, "POST", "/api/cost-input",
                                     {"scope": "part", "code": "P-API-DUTY",
                                      "field": "origin_cost", "value": 100}, headers)
            self.assertEqual(status, 200)
            status, _ = self.request(base, "POST", "/api/cost-setting",
                                     {"destination": "ZA>US", "key": "duty_pct", "value": 10}, headers)
            self.assertEqual(status, 200)
            status, content = self.request(base, "GET",
                                           "/api/cost-flow?code=P-API-DUTY&scope=part&destination=US")
            self.assertEqual(status, 200)
            result = json.loads(content)["result"]
            self.assertEqual((result["duty_pct"], result["duty_source"]), (10, "route"))
        row = self.con.execute("SELECT origin,origin_cost FROM parts WHERE key='P-API-DUTY'").fetchone()
        self.assertEqual(tuple(row), ("ZA", 100))

    def test_local_supply_is_neither_unpriced_nor_missing_price(self):
        self.con.execute("""INSERT INTO parts(key,part_number,g_number,description,local_supply,web_rrp_aud)
                            VALUES('G-LOCAL','', 'G-LOCAL','Local part',1,100)""")
        self.add_assembly("ASM-LOCAL", [{"key": "G-LOCAL", "part": "", "item": "1", "qty": 1}])
        result = ab.evaluate_cost_product(self.con, "G-LOCAL", "part")
        self.assertTrue(result["local_supply"])
        self.assertFalse(result["unpriced"])
        self.assertIsNone(result["landed_usd"])
        self.assertIsNone(result["web"]["margin_pct"])
        findings = ab.bom_check(self.con, "ASM-LOCAL")
        self.assertFalse(any(item["check"] == "missing_price" for item in findings))

    def test_cost_import_drops_wrong_drawing_and_detects_local_supply_comment(self):
        from openpyxl.comments import Comment
        wb = openpyxl.Workbook()
        master = wb.active
        master.title = "Master"
        for column, header in {1: "Part Number", 2: "Drawing Number", 3: "PartsBender Description",
                               13: "Cost/Unit EXW China CNY", 15: "45% Mark Up",
                               22: "Total Landed Cost/Unit USD", 23: "RRP Web AUD",
                               31: "Cost Notes"}.items():
            master.cell(1, column, header)
        master.cell(2, 1, "G20C26-0001-SS1")
        master.cell(2, 2, "B-720-8MGT-15-G")
        master.cell(2, 3, "Clamp Hose")
        master.cell(2, 13, 2)
        master.cell(2, 22, 4)
        master.cell(3, 1, "G-LOCAL")
        master.cell(3, 13, None)
        master.cell(3, 15, 162.5)
        master.cell(3, 31).comment = Comment("Sourced in Australia", "Test")
        master.cell(4, 1, "KIT-G6C34-0001")
        master.cell(4, 13, 32.5)
        self.con.execute("INSERT INTO assemblies(code,type,name,labour_cny) VALUES('KIT-G6C34-0001','KIT','Local kit',12)")
        self.con.execute("""INSERT INTO parts(key,part_number,g_number)
                            VALUES('G20C26-0001-SS1','B-720-8MGT-15-G','G20C26-0001-SS1')""")
        self.con.execute("""INSERT INTO parts(key,part_number,g_number) VALUES
                            ('B-720-8MGT-15-G','B-720-8MGT-15-G','G-BELT')""")
        path = Path(self.temp.name) / "drawing-local.xlsx"
        wb.save(path)
        preview = ab.preview_cost_workbook(path, self.con)
        ab.commit_cost_workbook(preview["preview_id"], self.con)
        clamp = self.con.execute("SELECT part_number,g_number FROM parts WHERE key='G20C26-0001-SS1'").fetchone()
        self.assertEqual(tuple(clamp), ("", "G20C26-0001-SS1"))
        self.assertEqual(self.con.execute("SELECT part_number FROM parts WHERE key='B-720-8MGT-15-G'").fetchone()[0],
                         "B-720-8MGT-15-G")
        local = self.con.execute("SELECT local_supply,cost_notes FROM parts WHERE key='G-LOCAL'").fetchone()
        self.assertEqual(local["local_supply"], 1)
        self.assertIn("Sourced in Australia", local["cost_notes"])
        kit = self.con.execute("SELECT local_supply,labour_cny FROM assemblies WHERE code='KIT-G6C34-0001'").fetchone()
        self.assertEqual(tuple(kit), (1, 12))
        issues = [row[0] for row in self.con.execute("SELECT issue FROM flags")]
        self.assertTrue(any("Info: Drawing number B-720-8MGT-15-G" in issue for issue in issues))

    def test_cost_workbook_import_is_idempotent(self):
        wb = openpyxl.Workbook()
        master = wb.active
        master.title = "Master"
        master.append(["PartsBender Cost Workbook"])
        master.append([])
        master.append([])
        master.append([])
        master.append([])
        master.append([])
        master.append([])
        master.append([])
        master.append([])
        master.append([])
        master.append(["Part Number", "Drawing Number", "PartsBender Description", "HS Code",
                       "Packaged Weight kg", "Classification", "Classification Description",
                       "Pattern/Die/Tool Cost CNY", "MoQ", "Cost/Unit EXW China CNY",
                       "Labour China Hours", "Packaging China USD", "PB PO Unit Value USD",
                       "Landed Cost/Unit USD", "Total Landed Cost/Unit USD", "RRP Web AUD"])
        master.append(["G-SYN-001", "PB-SYN-001", "Synthetic imported part", "1234.56", 0.5,
                       "Synthetic classification", "", 10, 2, 20, 1, 0.5, 15, 18, 22, 90])
        kits = wb.create_sheet("Kits_Sell")
        kits.append(["Synthetic kit sales"])
        kits.append(["Part Number", "Drawing Number", "Description", "Material", "Qty",
                     "Labour + Packaging CNY", "Total Landed Cost USD", "Landed Total Cost Kit AUD", "RRP AUD"])
        kits.append(["KIT-SYN-001", "KIT-SYN-001", "Synthetic kit", "", 1, 25, 80, 100, 120])
        assemblies = wb.create_sheet("Assembly_Sell")
        assemblies.append(["Synthetic assembly sales"])
        assemblies.append(["Part Number", "Drawing Number", "PartsBender Description", "HS Code",
                           "Packaged Weight kg", "Total Landed Cost/Unit USD", "RRP Web AUD"])
        assemblies.append(["ASM-SYN-001", "DWG-SYN-001", "Synthetic assembly", "9876.54", 2, 80, 180])
        path = Path(self.temp.name) / "cost-import-synthetic.xlsx"
        wb.save(path)

        preview = ab.preview_cost_workbook(path, self.con)
        self.assertEqual((preview["counts"]["parts"], preview["counts"]["kits"],
                          preview["counts"]["assemblies"]), (1, 1, 1))
        ab.commit_cost_workbook(preview["preview_id"], self.con)
        part = self.con.execute("SELECT * FROM parts WHERE key='G-SYN-001'").fetchone()
        self.assertEqual(part["g_number"], "G-SYN-001")
        self.assertEqual((part["exw_cny"], part["tool_cny"], part["moq"], part["po_value_usd_override"],
                          part["landed_checkpoint_usd_override"], part["landed_usd_override"]),
                         (20, 10, 2, 15, 18, 22))
        self.assertEqual(self.con.execute("SELECT type FROM assemblies WHERE code='KIT-SYN-001'").fetchone()[0],
                         "KIT")
        self.assertAlmostEqual(self.con.execute(
            "SELECT reference_landed_usd FROM assemblies WHERE code='KIT-SYN-001'").fetchone()[0],
            80)
        second = ab.preview_cost_workbook(path, self.con)
        self.assertEqual(second["counts"]["changed"], 0)

    def test_cost_workbook_missing_columns_preserve_existing_values(self):
        full = openpyxl.Workbook()
        master = full.active
        master.title = "Master"
        master.append(["Part Number", "Drawing Number", "PartsBender Description", "Packaged Weight kg",
                       "Pattern/Die/Tool Cost CNY", "Cost/Unit EXW China CNY", "RRP Web AUD"])
        master.append(["G-SYN-002", "PB-SYN-002", "Synthetic part", 0.75, 42, 20, 150])
        full_path = Path(self.temp.name) / "cost-full.xlsx"
        full.save(full_path)
        first = ab.preview_cost_workbook(full_path, self.con)
        ab.commit_cost_workbook(first["preview_id"], self.con)

        sparse = openpyxl.Workbook()
        master = sparse.active
        master.title = "Master"
        master.append(["Part Number", "EXW CNY"])
        master.append(["G-SYN-002", 99])
        sparse_path = Path(self.temp.name) / "cost-sparse.xlsx"
        sparse.save(sparse_path)
        second = ab.preview_cost_workbook(sparse_path, self.con)
        ab.commit_cost_workbook(second["preview_id"], self.con)

        part = self.con.execute("""SELECT weight_kg,tool_cny,web_rrp_aud,exw_cny
                                   FROM parts WHERE key='G-SYN-002'""").fetchone()
        self.assertEqual(tuple(part), (0.75, 42, 150, 99))
        self.assertEqual((second["counts"]["parts"], second["counts"]["kits"],
                          second["counts"]["assemblies"]), (1, 0, 0))
        third = ab.preview_cost_workbook(sparse_path, self.con)
        self.assertEqual(third["counts"]["changed"], 0)

    def test_cost_workbook_without_drawing_number_preserves_part_number(self):
        self.con.execute("""INSERT INTO parts(key,part_number,g_number,exw_cny)
                            VALUES('G-SYN-DRAWING','PB-KEEP','G-SYN-DRAWING',10)""")
        self.con.commit()

        workbook = openpyxl.Workbook()
        master = workbook.active
        master.title = "Master"
        master.append(["Part Number", "EXW CNY"])
        master.append(["G-SYN-DRAWING", 20])
        path = Path(self.temp.name) / "cost-no-drawing-number.xlsx"
        workbook.save(path)

        preview = ab.preview_cost_workbook(path, self.con)
        ab.commit_cost_workbook(preview["preview_id"], self.con)
        part = self.con.execute("SELECT part_number,exw_cny FROM parts WHERE key='G-SYN-DRAWING'").fetchone()
        self.assertEqual(tuple(part), ("PB-KEEP", 20))

    def test_compact_cost_sheet_comments_do_not_clear_local_supply(self):
        self.con.execute("""INSERT INTO parts(key,part_number,g_number,local_supply)
                            VALUES('G-SYN-LOCAL','PB-LOCAL','G-SYN-LOCAL',1)""")
        self.con.commit()

        workbook = openpyxl.Workbook()
        master = workbook.active
        master.title = "Master"
        master.append(["Part Number", "Drawing Number", "EXW CNY", "Comments"])
        master.append(["G-SYN-LOCAL", "PB-LOCAL", 20, ""])
        path = Path(self.temp.name) / "cost-compact-comments.xlsx"
        workbook.save(path)

        preview = ab.preview_cost_workbook(path, self.con)
        ab.commit_cost_workbook(preview["preview_id"], self.con)
        local_supply = self.con.execute(
            "SELECT local_supply FROM parts WHERE key='G-SYN-LOCAL'").fetchone()[0]
        self.assertEqual(local_supply, 1)

    def test_cost_header_skips_part_number_title_row(self):
        workbook = openpyxl.Workbook()
        master = workbook.active
        master.title = "Master"
        master.append(["Part Number price list"])
        master.append(["Part Number", "Drawing Number", "Cost/Unit EXW China CNY"])
        master.append(["G-SYN-HEADER", "PB-SYN-HEADER", 27])
        path = Path(self.temp.name) / "cost-title-row.xlsx"
        workbook.save(path)

        preview = ab.preview_cost_workbook(path, self.con)
        ab.commit_cost_workbook(preview["preview_id"], self.con)
        exw_cny = self.con.execute(
            "SELECT exw_cny FROM parts WHERE key='G-SYN-HEADER'").fetchone()[0]
        false_header = self.con.execute(
            "SELECT COUNT(*) FROM parts WHERE g_number='PART NUMBER'").fetchone()[0]
        self.assertEqual(exw_cny, 27)
        self.assertEqual(false_header, 0)

    def test_catalogue_pdf_extracts_native_product_image_idempotently(self):
        try:
            import pymupdf
        except ImportError:
            self.skipTest("PyMuPDF unavailable")
        self.con.execute("INSERT INTO parts(key,g_number,part_number,description) "
                         "VALUES('PB-IMG-001','G-IMG-001','PB-IMG-001','Synthetic image part')")
        document = pymupdf.open()
        page = document.new_page(width=300, height=300)
        page.insert_text((30, 35), "PART NO PB-IMG-001", fontsize=10)
        pixmap = pymupdf.Pixmap(pymupdf.csRGB, pymupdf.IRect(0, 0, 8, 8), False)
        pixmap.clear_with(0x336699)
        page.insert_image(pymupdf.Rect(30, 60, 130, 160), stream=pixmap.tobytes("png"))
        price_page = document.new_page(width=300, height=300)
        price_page.insert_textbox(pymupdf.Rect(20, 20, 280, 200),
                                  "PART NUMBER\nG-IMG-001\nSynthetic price list part\nAUD $123.45", fontsize=10)
        path = Path(self.temp.name) / "catalogue-synthetic.pdf"
        document.save(path)
        document.close()

        first = ab.extract_catalogue_images(path, self.con)
        row = self.con.execute("SELECT * FROM images WHERE code='PB-IMG-001'").fetchone()
        self.assertEqual(first["added"], 1)
        self.assertEqual(first["catalogue_prices"]["updated"], 1)
        self.assertAlmostEqual(self.con.execute(
            "SELECT catalogue_rrp_aud FROM parts WHERE key='PB-IMG-001'").fetchone()[0], 123.45)
        self.assertTrue((ab.IMAGES / row["filename"]).is_file())
        second = ab.extract_catalogue_images(path, self.con)
        self.assertEqual(second["unchanged"], 1)
        self.assertEqual(second["catalogue_prices"]["unchanged"], 1)

    def test_catalogue_rrp_precedes_sheet_price_for_margins_and_tiers(self):
        self.con.execute("""INSERT INTO parts(key,exw_cny,moq,weight_kg,web_rrp_aud,catalogue_rrp_aud)
                            VALUES('G-CAT-001',100,1,0,200,300)""")
        self.con.commit()
        result = ab.evaluate_cost_product(self.con, "G-CAT-001", "part")
        self.assertEqual(result["web_rrp_aud"], 300)
        self.assertEqual(result["sheet_web_rrp_aud"], 200)
        self.assertTrue(result["catalogue_price_differs"])
        self.assertAlmostEqual(result["web"]["margin_pct"], (1 - result["landed_aud"] / 300) * 100)
        self.assertEqual(result["tier1"]["price_aud"], 240)
        self.assertEqual(result["tier2"]["price_aud"], 270)
        self.assertAlmostEqual(result["profit_usd"],
                               result["sheet_web_rrp_usd"] - result["checkpoints"]["Landed"])

        self.con.execute("UPDATE parts SET catalogue_rrp_aud=NULL WHERE key='G-CAT-001'")
        self.con.commit()
        fallback = ab.evaluate_cost_product(self.con, "G-CAT-001", "part")
        self.assertEqual(fallback["web_rrp_aud"], 200)
        self.assertFalse(fallback["catalogue_price_differs"])

    def test_watched_folder_scan_is_idempotent(self):
        try:
            import pymupdf
        except ImportError:
            self.skipTest("PyMuPDF unavailable")
        self.con.execute("INSERT INTO parts(key,description) VALUES('PB-WATCH-001','Synthetic watched part')")
        ab.IMAGES_IN.mkdir(parents=True, exist_ok=True)
        pixmap = pymupdf.Pixmap(pymupdf.csRGB, pymupdf.IRect(0, 0, 8, 8), False)
        pixmap.clear_with(0x996633)
        (ab.IMAGES_IN / "PB-WATCH-001.png").write_bytes(pixmap.tobytes("png"))
        first = ab.scan_watched_folders(self.con)
        self.assertEqual(first["new_images"], 1)
        second = ab.scan_watched_folders(self.con)
        self.assertEqual(second["new_images"], 0)
        self.assertEqual(second["skipped"], 1)

    def test_watched_folder_suggestion_prefers_primary_assembly_over_kit(self):
        self.con.executemany("INSERT INTO assemblies(code,name,type,drawing_ref) VALUES(?,?,?,?)", [
            ("ASM-PUMP-50CFM", "AP50 50CFM Diaphragm Pump", "ASSEMBLY", "ASM-AP-50CFM"),
            ("KIT-PUMP-0001", "50CFM AP50 Diaphragm Pump Kit", "KIT", "KIT-PUMP-0001"),
        ])
        self.con.commit()
        self.assertEqual(
            ab.suggested_watched_assembly(
                self.con, "AP50_50CFM_Diaphragm_Pump_Production_Pack.xlsx"),
            "ASM-PUMP-50CFM")

    def _workbook(self, qty=2, description="Pump seal"):
        wb = openpyxl.Workbook()
        ws = wb.active
        ws.title = "Assemblies"
        ws.append(["Code", "Name", "Type", "Revision", "Drawing Ref", "Notes"])
        ws.append(["ASM-1", "Test pump", "ASSEMBLY", "B", "DWG-1", ""])
        ws = wb.create_sheet("BOM")
        ws.append(["Assembly Code", "Item", "Qty", "Part Number", "Description", "Material", "Section", "Notes"])
        ws.append(["ASM-1", "1", qty, "PB-10", description, "EPDM", "BUILD", ""])
        ws.append(["ASM-1", "3", 1, "PB-30", "New part", "Steel", "PACK-IN", ""])
        return wb

    def test_preview_diff_commit_and_identical_reimport(self):
        self.add_assembly("ASM-1", [{"key": "PB-10", "part": "PB-10", "item": "1", "qty": 1,
                                     "description": "Old seal"}])
        self.con.execute("INSERT INTO bom_lines(assembly_code,item,qty,part_key,description,sort) "
                         "VALUES('ASM-1','2',4,'PB-20','Removed',1)")
        self.con.commit()
        path = Path(self.temp.name) / "import.xlsx"
        self._workbook().save(path)
        preview = ab.preview_import(path, self.con)
        change = next(x for x in preview["assemblies"] if x["code"] == "ASM-1")
        self.assertEqual(len(change["added"]), 1)
        self.assertEqual(change["added"][0]["part_key"], "PB-30")
        self.assertEqual(len(change["removed"]), 1)
        self.assertEqual(change["changed"][0]["changes"]["qty"], [1, 2])
        ab.commit_import(preview["preview_id"], ["ASM-1"], self.con)
        second = ab.preview_import(path, self.con)
        change2 = next(x for x in second["assemblies"] if x["code"] == "ASM-1")
        self.assertEqual((change2["added"], change2["removed"], change2["changed"]), ([], [], []))

    def test_cad_header_detection_row_three(self):
        wb = openpyxl.Workbook()
        ws = wb.active
        ws.append(["Parts list"])
        ws.append(["Generated by CAD"])
        ws.append(["Item", "Qty", "Part Number", "Description", "Material"])
        ws.append(["10", 4, "PB-CAD-1", "CAD part", "Steel"])
        path = Path(self.temp.name) / "cad.xlsx"
        wb.save(path)
        parsed = ab.parse_import(path, "cad", "ASM-CAD")
        self.assertEqual(parsed["bom"]["ASM-CAD"][0]["part_key"], "PB-CAD-1")
        self.assertEqual(parsed["bom"]["ASM-CAD"][0]["qty"], 4)

    def test_landed_cost_worked_example(self):
        result = ab.landed_cost(
            exploded_lines=[{"qty": 2, "unit_cost": 10, "currency": "CNY", "part_key": "PB-1"}],
            fx={"AUD": 1, "CNY": 0.21}, fx_buffer_pct=3,
            labour_hours=1.5, labour_rate=20, labour_currency="AUD",
            other_costs=[{"amount": 5, "currency": "AUD"}],
            destination={"freight_per_unit": 12, "freight_per_shipment": 0, "insurance_pct": 1,
                         "customs_basis": "FOB", "duty_pct": 5, "fees_per_shipment": 300,
                         "local_delivery_per_unit": 8, "gst_vat_pct": 10, "gst_recoverable": 1,
                         "contingency_pct": 5, "target_margin_pct": 35, "currency": "AUD"},
            units=10)
        expected = {"material": 4.326, "exw": 39.326, "insurance": 0.51326, "customs_value": 39.326,
                    "duty": 1.9663, "fees": 30, "gst_vat": 5.380556, "subtotal": 91.80556,
                    "contingency": 4.590278, "landed": 96.395838, "sell_at_target": 148.30128923076924}
        for key, value in expected.items():
            self.assertAlmostEqual(result["lines"][key], value, places=6)

    def test_export_import_round_trip(self):
        self.con.execute("INSERT INTO parts(key,part_number,g_number,description,material) "
                         "VALUES('PB-1','PB-1','G-1','Rotor','Steel')")
        self.add_assembly("ASM-X", [{"key": "PB-1", "part": "PB-1", "item": "1", "qty": 2,
                                     "description": "Rotor", "material": "Steel", "section": "BUILD"}])
        self.con.execute("UPDATE assemblies SET drawing_ref='',notes='' WHERE code='ASM-X'")
        self.con.execute("UPDATE bom_lines SET notes='' WHERE assembly_code='ASM-X'")
        self.con.execute("INSERT INTO part_costs(part_key,unit_cost,currency,date,source) "
                         "VALUES('PB-1',12,'AUD','2025-01-01','Test')")
        self.con.execute("INSERT INTO flags(assembly_code,item,issue) VALUES('ASM-X','1','Review fit')")
        self.con.commit()
        before = ab.assembly_snapshot(self.con, "ASM-X")
        part_before = dict(self.con.execute("SELECT * FROM parts WHERE key='PB-1'").fetchone())
        cost_before = dict(self.con.execute("SELECT * FROM part_costs WHERE part_key='PB-1'").fetchone())
        flags_before = [dict(row) for row in self.con.execute(
            "SELECT assembly_code,item,issue,resolved,resolved_note FROM flags WHERE assembly_code='ASM-X'")]
        path = Path(self.temp.name) / "roundtrip.xlsx"
        path.write_bytes(ab.workbook_export(self.con))
        preview = ab.preview_import(path, self.con)
        self.assertEqual(preview["assemblies"][0]["added"], [])
        ab.commit_import(preview["preview_id"], ["ASM-X"], self.con)
        self.assertEqual(before["assembly"], ab.assembly_snapshot(self.con, "ASM-X")["assembly"])
        self.assertEqual(before["bom"], ab.assembly_snapshot(self.con, "ASM-X")["bom"])
        part_after = dict(self.con.execute("SELECT * FROM parts WHERE key='PB-1'").fetchone())
        part_before.pop("updated")
        part_after.pop("updated")
        self.assertEqual(part_before, part_after)
        self.assertEqual(cost_before, dict(self.con.execute("SELECT * FROM part_costs WHERE part_key='PB-1'").fetchone()))
        self.assertEqual(flags_before, [dict(row) for row in self.con.execute(
            "SELECT assembly_code,item,issue,resolved,resolved_note FROM flags WHERE assembly_code='ASM-X'")])

    def test_order_pack_includes_bom_and_attached_file(self):
        self.add_assembly("ASM-Z", [{"key": "PB-1", "part": "PB-1", "item": "1", "qty": 1},
                                    {"key": "HW:M8 BOLT", "part": "HARDWARE", "item": "2", "qty": 2,
                                     "description": "M8 bolt"}])
        folder = ab.FILES / "ASM-Z"
        folder.mkdir(parents=True)
        stored = folder / "drawing.pdf"
        stored.write_bytes(b"synthetic drawing")
        self.con.execute("INSERT INTO files(assembly_code,kind,filename,stored_path,uploaded,sha256) "
                         "VALUES('ASM-Z','Drawing','drawing.pdf',?,'2025-01-01','test')",
                         (str(stored.relative_to(ab.DATA)),))
        self.con.commit()
        headers = {"Content-Type": "application/json", "X-PB-App": "1"}
        with self.http_server() as base:
            status, payload = self.request(base, "POST", "/api/order/pack",
                                           {"order": {"ASM-Z": 2}, "ref": "REF-1", "overage": 25,
                                            "recipient": "China"}, headers)
        self.assertEqual(status, 200, payload)
        with zipfile.ZipFile(io.BytesIO(payload)) as archive:
            names = set(archive.namelist())
            self.assertIn("REF-1/BOM_REF-1.xlsx", names)
            self.assertIn("REF-1/ASM-Z Rev A/drawing.pdf", names)
            workbook = openpyxl.load_workbook(io.BytesIO(archive.read("REF-1/BOM_REF-1.xlsx")), data_only=True)
            sheet = workbook["Combined BOM"]
            header = [cell.value for cell in sheet[2]]
            total_qty_col = header.index("Total Qty / 总数量") + 1
            hardware_row = next(row for row in sheet.iter_rows(min_row=3)
                                if row[0].value == "HARDWARE")
            self.assertEqual(hardware_row[total_qty_col - 1].value, 5)

    def test_safe_cell_and_drawing_table_exports(self):
        for text in ("=1+1", "+cmd", "-cmd", "@cmd", "\tformula", "\rformula"):
            self.assertEqual(ab.safe_cell(text), "'" + text)
        self.assertEqual(ab.safe_cell("-"), "-")
        self.assertEqual(ab.safe_cell("----"), "----")
        self.assertEqual(ab._value(["'=1+1"], {"part number": 0}, "part number"), "=1+1")
        self.assertEqual(ab.safe_cell(12.5), 12.5)
        self.add_assembly("ASM-SAFE", [{"key": "PB-SAFE", "part": "=2+2", "item": "1", "qty": 1,
                                        "description": "+SUM(1,1)"}])
        csv_text = ab.drawing_table_export(self.con, "ASM-SAFE", "csv").decode("utf-8-sig")
        self.assertIn("'=2+2", csv_text)
        self.assertIn("'+SUM(1,1)", csv_text)
        workbook = openpyxl.load_workbook(io.BytesIO(ab.order_workbook(
            self.con, {"ASM-SAFE": 1}, ref="@ref")), data_only=True)
        values = [cell.value for sheet in workbook.worksheets for row in sheet.iter_rows() for cell in row]
        self.assertEqual(ab.safe_cell("@ref"), "'@ref")
        self.assertIn("'=2+2", values)
        self.assertIn("'+SUM(1,1)", values)

    def test_quote_dates_normalize_and_sort(self):
        self.assertEqual(ab.parse_date("Sep 2025"), "2025-09-01")
        self.assertEqual(ab.parse_date("September 2025"), "2025-09-01")
        self.assertEqual(ab.parse_date("30/09/2025"), "2025-09-30")
        self.assertEqual(ab.parse_date("2025-10-31T11:45:00"), "2025-10-31")
        self.con.execute("INSERT INTO parts(key,part_number) VALUES('PB-DATE','PB-DATE')")
        self.con.execute("""INSERT INTO part_costs(part_key,unit_cost,currency,date,source)
                            VALUES('PB-DATE',1,'AUD','Sep 2025','old')""")
        self.con.commit()
        self.con.close()
        self.con = ab.db()
        row = self.con.execute("SELECT date,quote_date_raw FROM part_costs WHERE part_key='PB-DATE'").fetchone()
        self.assertEqual(tuple(row), ("2025-09-01", "Sep 2025"))
        ab.insert_part_cost(self.con, "PB-DATE", 2, "AUD", "", None, "October 2025", "manual")
        self.assertEqual(ab.latest_cost(self.con, "PB-DATE")["unit_cost"], 2)
        self.assertEqual(ab.latest_cost(self.con, "PB-DATE")["date"], "2025-10-01")
        self.assertEqual((ab.next_revision("A"), ab.next_revision("Z"), ab.next_revision("9")),
                         ("B", "AA", "10"))

    def test_missing_fx_is_unpriced_with_reason(self):
        self.add_assembly("ASM-FX", [{"key": "PB-CNY", "part": "PB-CNY", "item": "1", "qty": 2}])
        ab.insert_part_cost(self.con, "PB-CNY", 10, "CNY", "Supplier", None, "2025-09-01", "test")
        self.assertIsNone(ab.cost_aud(self.con, 10, "CNY"))
        destination = dict(self.con.execute("SELECT * FROM destinations ORDER BY id LIMIT 1").fetchone())
        result = ab.landed_cost(exploded_lines=[{"part_key": "PB-CNY", "qty": 2,
                                                  "unit_cost": 10, "currency": "CNY"}],
                                fx={"AUD": 1}, fx_buffer_pct=3, labour_hours=0, labour_rate=0,
                                labour_currency="AUD", other_costs=[], destination=destination, units=1)
        self.assertEqual(result["lines"]["material"], 0)
        self.assertEqual(result["missing_prices"][0]["missing_reason"], "no FX rate for CNY")
        finding = next(row for row in ab.bom_check(self.con, "ASM-FX") if row["check"] == "missing_price")
        self.assertIn("No FX rate for CNY", finding["message"])

    def test_order_cost_uses_sum_of_order_quantities_not_query_units(self):
        self.add_assembly("ASM-A", [])
        self.add_assembly("ASM-B", [])
        destination = self.con.execute("SELECT id FROM destinations ORDER BY id LIMIT 1").fetchone()[0]
        self.con.execute("UPDATE destinations SET freight_per_unit=10,freight_per_shipment=100 WHERE id=?",
                         (destination,))
        self.con.commit()
        with self.http_server() as base:
            query = urlencode({"order": json.dumps({"ASM-A": 2, "ASM-B": 3}),
                               "units": 999, "destination": destination})
            status, content = self.request(base, "GET", "/api/costing/order?" + query)
        response = json.loads(content)
        self.assertEqual(status, 200)
        self.assertEqual(response["result"]["units"], 5)
        self.assertEqual(response["result"]["lines"]["freight"], 30)
        self.assertAlmostEqual(response["result"]["order_total"],
                               response["result"]["lines"]["landed"] * 5, places=6)

    def test_purchasing_fx_update_changes_order_landed_estimate(self):
        self.add_assembly("ASM-FX", [{"key": "P-FX", "part": "P-FX", "qty": 1}])
        self.con.execute("INSERT INTO parts(key,part_number,description) VALUES('P-FX','P-FX','FX test part')")
        ab.insert_part_cost(self.con, "P-FX", 10, "CNY", "Synthetic", None, "2026-01-01", "test")
        self.con.commit()
        with self.http_server() as base:
            for rate in (0.1, 0.2):
                status, _ = self.request(base, "POST", "/api/fx", {"currency": "CNY", "rate_to_aud": rate},
                                         {"Content-Type": "application/json", "X-PB-App": "1"})
                self.assertEqual(status, 200)
                query = urlencode({"order": json.dumps({"ASM-FX": 1}), "destination": "AU"})
                status, content = self.request(base, "GET", "/api/costing/order?" + query)
                self.assertEqual(status, 200)
                estimate = json.loads(content)
                if rate == 0.1:
                    first_total = estimate["result"]["lines"]["landed"]
                else:
                    second_total = estimate["result"]["lines"]["landed"]
        self.assertGreater(second_total, first_total)

    def test_order_estimate_treats_local_supply_kit_as_zero_cost(self):
        self.con.execute("""INSERT INTO assemblies(code,name,type,local_supply)
                            VALUES('KIT-LOCAL-ORDER','Local kit','KIT',1)""")
        self.con.commit()
        with self.http_server() as base:
            query = urlencode({"order": json.dumps({"KIT-LOCAL-ORDER": 1}), "destination": "AU"})
            status, content = self.request(base, "GET", "/api/costing/order?" + query)
        estimate = json.loads(content)
        self.assertEqual(status, 200)
        self.assertIsInstance(estimate["total_landed_usd"], (int, float))
        self.assertEqual(estimate["total_landed_usd"], 0)
        self.assertEqual(estimate["missing"], [])

    def test_purchasing_fx_is_reachable_from_settings_render(self):
        source = Path(ab.__file__).read_text()
        self.assertIn("else if(tab==='SETTINGS')await settingsView()", source)
        self.assertIn("async function settingsView()", source)
        self.assertIn("data-action=\"save-fx\"", source)
        self.assertIn("onclick=\"addFx()\"", source)
        self.assertIn("Destination and route overrides", source)
        self.assertIn("Duty by HS code", source)
        self.assertIn("data-action=\"hs-duty\"", source)
        self.assertIn("product-duty-input", source)

    def test_bom_check_findings_and_acceptance(self):
        for code in ("ASM-A", "ASM-B", "ASM-C"):
            self.con.execute("INSERT INTO assemblies(code,name,type,revision) VALUES(?,?,?,?)",
                             (code, code, "ASSEMBLY", "A"))
        parts = [
            ("PB-1", "PB-1", "", "M16 x 25", "", ""),
            ("PB-2", "PB-2", "", "Washer", "", ""),
            ("PB-3", "PB-3", "G-3", "Spacer", "Code 3", "Supplier"),
            ("HW:M8 BOLT", "HARDWARE", "", "M8 bolt", "", ""),
        ]
        self.con.executemany("INSERT INTO parts(key,part_number,g_number,description,suggested_code,supplier) "
                             "VALUES(?,?,?,?,?,?)", parts)
        line_rows = [
            ("ASM-A", "1", 0, "PB-1", "M16 x 20", 0),
            ("ASM-A", "1", 1, "PB-2", "Washer", 1),
            ("ASM-A", "3", 1, "PB-3", "Spacer", 2),
            ("ASM-A", "4", 1, "HW:M8 BOLT", "M8 bolt", 3),
            ("ASM-A", "5.1", 1, "PB-3", "Spacer", 4),
            ("ASM-A", "5.3", 1, "PB-3", "Spacer", 5),
            ("ASM-A", "6", 1, "ASM-B", "Subassembly", 6),
            ("ASM-B", "1", 1, "PB-1", "M16 x 25", 0),
            ("ASM-B", "2", 1, "ASM-A", "Subassembly", 1),
        ]
        self.con.executemany("INSERT INTO bom_lines(assembly_code,item,qty,part_key,description,sort) "
                             "VALUES(?,?,?,?,?,?)", line_rows)
        self.con.execute("INSERT INTO flags(assembly_code,item,issue,resolved) VALUES('ASM-A','3','Check this',0)")
        self.con.execute("INSERT INTO files(assembly_code,kind,revision) VALUES('ASM-A','Drawing','B')")
        self.con.execute("INSERT INTO files(assembly_code,kind,revision) VALUES('ASM-A','Production pack','C')")
        self.con.commit()
        findings = ab.bom_check(self.con)
        checks = {row["check"] for row in findings}
        self.assertTrue({"invalid_quantity", "duplicate_item", "subassembly_cycle",
                         "drawing_revision_mismatch", "pack_revision_mismatch",
                         "unresolved_flag", "shared_description_differs",
                         "description_numbers_differ", "item_number_gap",
                         "missing_g_number", "missing_drawing", "hardware_without_code",
                         "missing_price", "missing_supplier", "missing_production_pack"} <= checks)
        invalid = next(row for row in findings if row["check"] == "invalid_quantity")
        self.con.execute('INSERT INTO check_ignores(code,item,"check",message,note,ts) VALUES(?,?,?,?,?,?)',
                         (invalid["code"], invalid["item"], invalid["check"], invalid["message"], "known", "now"))
        self.con.commit()
        self.assertNotIn(invalid, ab.bom_check(self.con))
        accepted = next(row for row in ab.bom_check(self.con, show_accepted=True)
                        if row["check"] == "invalid_quantity")
        self.assertTrue(accepted["ignored"])

    def test_register_workbook_fills_identities_handles_duplicates_and_reimports_idempotently(self):
        self.con.executemany("""INSERT INTO parts(key,part_number,g_number,description,classification)
            VALUES(?,?,?,?,?)""", [
            ("G-EXIST", "G-EXIST", "G-EXIST", "", ""),
            ("PB-FILL", "PB-FILL", "", "Existing PB identity", "Existing"),
            ("PB-AMB", "PB-AMB", "", "Ambiguous PB", ""),
            ("G-CONFLICT", "APP-PB", "G-CONFLICT", "", ""),
            ("G-KEEP", "PB-KEEP", "G-KEEP", "Keep description", "Keep class"),
        ])
        self.con.executemany("""INSERT INTO assemblies(code,name,type,drawing_ref)
            VALUES(?,?,?,?)""", [
            (" asm-existing ", "Existing assembly", "ASSEMBLY", ""),
            ("ASM-CONFLICT", "Existing assembly conflict", "ASSEMBLY", "PB-OLD"),
        ])
        self.con.commit()

        workbook = openpyxl.Workbook()
        sheet = workbook.active
        sheet.title = "Master"
        sheet.append(["PartsBender\nPart Number", "PartsBender 3D\nDrawing #/ Ref",
                      "PartsBender Description", "Classification", "Classification Description"])
        sheet.append(["G-EXIST", "PB-EXIST", "Existing row description", "C1", ""])
        sheet.append(["G-FILL", "PB-FILL", "Unique PB match", "C2", ""])
        sheet.append(["G-AMB-1", "PB-AMB", "Ambiguous one", "C3", ""])
        sheet.append(["G-AMB-2", "PB-AMB", "Ambiguous two", "C3", ""])
        sheet.append(["G-NEW", "PB-NEW", "New part", "C4", ""])
        sheet.append(["KIT-NEW", "PB-KIT", "New kit", "C5", ""])
        sheet.append(["G-DUP", "G-DUP", "Duplicate G", "C6", ""])
        sheet.append(["G-DUP", "PB-FIRST", "Duplicate G", "C6", ""])
        sheet.append(["G-DUP", "PB-SECOND", "Duplicate G", "C6", ""])
        sheet.append(["G-CONFLICT", "REGISTER-PB", "Conflict row", "C7", ""])
        sheet.append(["G-KEEP", "PB-KEEP", "Do not replace description", "Other class", ""])
        sheet.append(["ASM-EXISTING", "PB-ASSEMBLY", "Existing assembly", "C8", ""])
        sheet.append(["ASM-CONFLICT", "PB-NEW", "Conflict assembly", "C9", ""])
        path = Path(self.temp.name) / "register.xlsx"
        workbook.save(path)

        self.assertEqual(ab.detect_import_mode(path), "part_register")
        preview = ab.preview_register_workbook(path, self.con)
        self.assertEqual(preview["counts"], {
            "new_parts": 2, "new_kits_assemblies": 1, "g_filled": 1, "pb_filled": 1,
            "drawing_refs_filled": 1, "flags": 4,
        })
        self.assertFalse(any(part["key"] in {"ASM-EXISTING", "ASM-CONFLICT"}
                             for part in preview["new_parts"]))
        self.assertEqual(preview["new_parts"][0]["key"], "G-NEW")
        self.assertEqual(preview["new_kits_assemblies"][0]["type"], "KIT")
        self.assertEqual(len(preview["g_filled"]), 1)
        self.assertEqual(len(preview["pb_filled"]), 1)
        self.assertTrue(any("maps to multiple G-numbers" in flag["issue"] for flag in preview["flags"]))
        self.assertTrue(any("differs from duplicate G G-DUP PB PB-FIRST" in flag["issue"]
                            for flag in preview["flags"]))
        self.assertTrue(any(flag["issue"] == "Register PB REGISTER-PB differs from app PB APP-PB"
                            for flag in preview["flags"]))
        self.assertTrue(any(flag["issue"] ==
                            "Register drawing ref PB-NEW differs from app drawing ref PB-OLD"
                            for flag in preview["flags"]))

        result = ab.commit_register_workbook(preview["preview_id"], self.con)
        self.assertEqual(result["counts"], preview["counts"])
        self.assertEqual(tuple(self.con.execute(
            "SELECT part_number,description,classification FROM parts WHERE key='G-EXIST'").fetchone()),
            ("PB-EXIST", "Existing row description", "C1"))
        self.assertEqual(self.con.execute("SELECT g_number FROM parts WHERE key='PB-FILL'").fetchone()[0],
                         "G-FILL")
        self.assertEqual(self.con.execute("SELECT g_number FROM parts WHERE key='PB-AMB'").fetchone()[0], "")
        self.assertEqual(self.con.execute("SELECT part_number FROM parts WHERE key='G-CONFLICT'").fetchone()[0],
                         "APP-PB")
        self.assertEqual(tuple(self.con.execute(
            "SELECT description,classification FROM parts WHERE key='G-KEEP'").fetchone()),
            ("Keep description", "Keep class"))
        self.assertEqual(self.con.execute("SELECT part_number FROM parts WHERE key='G-DUP'").fetchone()[0],
                         "PB-FIRST")
        self.assertEqual(tuple(self.con.execute(
            "SELECT type,name,drawing_ref FROM assemblies WHERE code='KIT-NEW'").fetchone()),
            ("KIT", "New kit", "PB-KIT"))
        self.assertEqual(self.con.execute(
            "SELECT drawing_ref FROM assemblies WHERE code=' asm-existing '").fetchone()[0],
            "PB-ASSEMBLY")
        self.assertEqual(self.con.execute(
            "SELECT COUNT(*) FROM parts WHERE upper(trim(key)) IN ('ASM-EXISTING','ASM-CONFLICT')"
        ).fetchone()[0], 0)
        self.assertEqual(self.con.execute(
            "SELECT COUNT(*) FROM parts p JOIN assemblies a ON upper(trim(p.key))=upper(trim(a.code))"
        ).fetchone()[0], 0)
        self.assertEqual(self.con.execute(
            "SELECT COUNT(*) FROM bom_lines WHERE assembly_code='KIT-NEW'").fetchone()[0], 0)

        second = ab.preview_register_workbook(path, self.con)
        self.assertEqual(second["counts"], {
            "new_parts": 0, "new_kits_assemblies": 0, "g_filled": 0, "pb_filled": 0,
            "drawing_refs_filled": 0, "flags": 0,
        })

    def test_drawing_register_fills_unique_g_skips_drawing_only_and_flags_missing_asm(self):
        self.con.execute("""INSERT INTO parts(key,part_number,g_number)
                            VALUES('PB362-A-8B','PB362-A-8B','')""")
        self.con.commit()
        workbook = openpyxl.Workbook()
        sheet = workbook.active
        sheet.title = "Master"
        sheet.append(["Part Number", "Drawing Number", "Description", "2D Drawing\nRevision"])
        sheet.append(["", "DWG-ONLY", "Drawing only", "A"])
        sheet.append(["G7C34-0001-SS2", "PB362-A-8B", "Existing PB", "A"])
        sheet.append(["G-DRAW-NEW", "PB-DRAW-NEW", "New drawing part", "A"])
        sheet.append(["ASM-DRAW-MISSING", "PB-ASM-NEW", "Missing drawing assembly", "A"])
        path = Path(self.temp.name) / "drawing-register.xlsx"
        workbook.save(path)

        self.assertEqual(ab.detect_import_mode(path), "part_register")
        parsed = ab.parse_register_workbook(path)
        self.assertEqual(parsed["format"], "drawing_register")
        self.assertEqual([part["g_number"] for part in parsed["parts"]],
                         ["G7C34-0001-SS2", "G-DRAW-NEW", "ASM-DRAW-MISSING"])
        preview = ab.preview_register_workbook(path, self.con)
        self.assertEqual(preview["counts"], {
            "new_parts": 1, "new_kits_assemblies": 0, "g_filled": 1, "pb_filled": 0,
            "drawing_refs_filled": 0, "flags": 1,
        })
        self.assertEqual(preview["new_parts"][0]["key"], "G-DRAW-NEW")
        self.assertEqual(preview["flags"][0]["issue"], "Drawing register assembly not in app")
        ab.commit_register_workbook(preview["preview_id"], self.con)
        self.assertEqual(self.con.execute(
            "SELECT g_number FROM parts WHERE key='PB362-A-8B'").fetchone()[0],
            "G7C34-0001-SS2")
        self.assertEqual(self.con.execute(
            "SELECT g_number FROM parts WHERE key='G-DRAW-NEW'").fetchone()[0],
            "G-DRAW-NEW")
        self.assertEqual(self.con.execute(
            "SELECT COUNT(*) FROM parts WHERE key='ASM-DRAW-MISSING'").fetchone()[0], 0)
        self.assertEqual(self.con.execute(
            "SELECT COUNT(*) FROM assemblies WHERE code='ASM-DRAW-MISSING'").fetchone()[0], 0)
        second = ab.preview_register_workbook(path, self.con)
        self.assertEqual(second["counts"], {
            "new_parts": 0, "new_kits_assemblies": 0, "g_filled": 0, "pb_filled": 0,
            "drawing_refs_filled": 0, "flags": 0,
        })

    def test_register_kit_code_already_stored_as_part_is_flagged_not_assembled(self):
        self.con.execute("""INSERT INTO parts(key,part_number,g_number,description)
                            VALUES('KIT-EXISTING-PART','PB-KIT-EXISTING','KIT-EXISTING-PART','Existing kit part')""")
        self.con.commit()
        workbook = openpyxl.Workbook()
        sheet = workbook.active
        sheet.title = "Master"
        sheet.append(["PartsBender\nPart Number", "PartsBender 3D\nDrawing #/ Ref",
                      "PartsBender Description", "Classification"])
        sheet.append(["KIT-EXISTING-PART", "PB-KIT-EXISTING", "Existing kit part", ""])
        path = Path(self.temp.name) / "register-existing-kit-part.xlsx"
        workbook.save(path)

        preview = ab.preview_register_workbook(path, self.con)
        self.assertEqual(preview["counts"], {
            "new_parts": 0, "new_kits_assemblies": 0, "g_filled": 0, "pb_filled": 0,
            "drawing_refs_filled": 0, "flags": 1,
        })
        self.assertEqual(preview["flags"][0]["issue"], "register kit exists as part")
        result = ab.commit_register_workbook(preview["preview_id"], self.con)
        self.assertEqual(result["counts"], preview["counts"])
        self.assertEqual(self.con.execute(
            "SELECT COUNT(*) FROM assemblies WHERE code='KIT-EXISTING-PART'").fetchone()[0], 0)
        self.assertEqual(ab.preview_register_workbook(path, self.con)["counts"]["flags"], 0)

    def test_register_fills_g_when_existing_part_key_is_the_g_number(self):
        self.con.execute("""INSERT INTO parts(key,part_number,g_number,description)
                            VALUES('G-KEY-FILL','PB-KEY-FILL','','Keyed by G')""")
        self.con.commit()
        workbook = openpyxl.Workbook()
        sheet = workbook.active
        sheet.title = "Master"
        sheet.append(["PartsBender\nPart Number", "PartsBender 3D\nDrawing #/ Ref",
                      "PartsBender Description", "Classification"])
        sheet.append(["G-KEY-FILL", "PB-KEY-FILL", "Keyed by G", ""])
        path = Path(self.temp.name) / "register-keyed-by-g.xlsx"
        workbook.save(path)

        preview = ab.preview_register_workbook(path, self.con)
        self.assertEqual(preview["counts"]["g_filled"], 1)
        self.assertEqual(preview["counts"]["new_parts"], 0)
        ab.commit_register_workbook(preview["preview_id"], self.con)
        self.assertEqual(self.con.execute(
            "SELECT g_number FROM parts WHERE key='G-KEY-FILL'").fetchone()[0], "G-KEY-FILL")
        self.assertEqual(ab.preview_register_workbook(path, self.con)["counts"]["g_filled"], 0)

    def test_register_assembly_codes_do_not_fill_part_g_numbers_by_pb_match(self):
        self.con.executemany("""INSERT INTO parts(key,part_number,g_number)
                                VALUES(?,?, '')""", [
            ("PB-ASM", "PB-ASM"),
            ("PB-KIT", "PB-KIT"),
        ])
        self.con.commit()
        workbook = openpyxl.Workbook()
        sheet = workbook.active
        sheet.title = "Master"
        sheet.append(["PartsBender\nPart Number", "PartsBender 3D\nDrawing #/ Ref",
                      "PartsBender Description", "Classification"])
        sheet.append(["ASM-REGISTER", "PB-ASM", "Synthetic assembly", ""])
        sheet.append(["KIT-REGISTER", "PB-KIT", "Synthetic kit", ""])
        path = Path(self.temp.name) / "register-assembly-codes.xlsx"
        workbook.save(path)

        preview = ab.preview_register_workbook(path, self.con)
        self.assertEqual(preview["counts"]["g_filled"], 0)
        self.assertEqual(preview["counts"]["new_kits_assemblies"], 2)
        ab.commit_register_workbook(preview["preview_id"], self.con)

        self.assertEqual(self.con.execute(
            "SELECT g_number FROM parts WHERE key='PB-ASM'").fetchone()[0], "")
        self.assertEqual(self.con.execute(
            "SELECT g_number FROM parts WHERE key='PB-KIT'").fetchone()[0], "")
        self.assertEqual(self.con.execute(
            "SELECT type FROM assemblies WHERE code='ASM-REGISTER'").fetchone()[0], "ASSEMBLY")
        self.assertEqual(self.con.execute(
            "SELECT type FROM assemblies WHERE code='KIT-REGISTER'").fetchone()[0], "KIT")

    def test_bom_and_cad_import_link_unique_register_pb_without_merging_ambiguous_matches(self):
        self.con.executemany("""INSERT INTO parts(key,part_number,g_number)
            VALUES(?,?,?)""", [
            ("G-REGISTERED", "PB-REGISTERED", "G-REGISTERED"),
            ("G-DUP-1", "PB-DUP", "G-DUP-1"),
            ("G-DUP-2", "PB-DUP", "G-DUP-2"),
        ])
        self.con.commit()
        workbook = openpyxl.Workbook()
        assemblies = workbook.active
        assemblies.title = "Assemblies"
        assemblies.append(["Code", "Name", "Type", "Revision", "Drawing Ref", "Notes"])
        assemblies.append(["ASM-REGISTER-IMPORT", "Register import", "ASSEMBLY", "A", "", ""])
        bom = workbook.create_sheet("BOM")
        bom.append(["Assembly Code", "Item", "Qty", "Part Number", "Description"])
        bom.append(["ASM-REGISTER-IMPORT", "1", 1, "PB-REGISTERED", "Registered part"])
        bom.append(["ASM-REGISTER-IMPORT", "2", 1, "PB-DUP", "Ambiguous PB"])
        path = Path(self.temp.name) / "starter-after-register.xlsx"
        workbook.save(path)

        preview = ab.preview_import(path, self.con)
        preview_parts = {row["key"] for row in preview["parts"]}
        self.assertNotIn("PB-REGISTERED", preview_parts)
        self.assertIn("PB-DUP", preview_parts)
        ab.commit_import(preview["preview_id"], None, self.con)
        starter_keys = dict(self.con.execute(
            "SELECT item,part_key FROM bom_lines WHERE assembly_code='ASM-REGISTER-IMPORT'"))
        self.assertEqual(starter_keys["1"], "G-REGISTERED")
        self.assertEqual(starter_keys["2"], "PB-DUP")
        self.assertEqual(self.con.execute(
            "SELECT COUNT(*) FROM parts WHERE key='PB-REGISTERED'").fetchone()[0], 0)
        self.assertEqual(self.con.execute(
            "SELECT COUNT(*) FROM parts WHERE upper(part_number)='PB-DUP'").fetchone()[0], 3)

        cad = openpyxl.Workbook()
        sheet = cad.active
        sheet.append(["Item", "Qty", "Part Number", "Description"])
        sheet.append(["1", 1, "PB-REGISTERED", "Registered part"])
        cad_path = Path(self.temp.name) / "cad-after-register.xlsx"
        cad.save(cad_path)
        cad_preview = ab.preview_import(cad_path, self.con, mode="cad", assembly_code="ASM-CAD-REGISTER")
        ab.commit_import(cad_preview["preview_id"], None, self.con)
        self.assertEqual(self.con.execute(
            "SELECT part_key FROM bom_lines WHERE assembly_code='ASM-CAD-REGISTER'").fetchone()[0],
            "G-REGISTERED")

    def test_imported_subassembly_code_is_not_rewritten_as_unique_pb_alias(self):
        self.con.execute("""INSERT INTO parts(key,part_number,g_number,description)
                            VALUES('REGISTERED-SUB1','SUB-1','G-REGISTERED-SUB1','Registered part alias')""")
        self.con.commit()
        workbook = openpyxl.Workbook()
        assemblies = workbook.active
        assemblies.title = "Assemblies"
        assemblies.append(["Code", "Name", "Type", "Revision", "Drawing Ref", "Notes"])
        assemblies.append(["TOP-1", "Top assembly", "ASSEMBLY", "A", "", ""])
        assemblies.append(["SUB-1", "Subassembly", "ASSEMBLY", "A", "", ""])
        bom = workbook.create_sheet("BOM")
        bom.append(["Assembly Code", "Item", "Qty", "Part Number", "Description"])
        bom.append(["TOP-1", "1", 2, "SUB-1", "Subassembly"])
        bom.append(["SUB-1", "1", 3, "PBX", "Child part"])
        path = Path(self.temp.name) / "subassembly-pb-alias.xlsx"
        workbook.save(path)

        preview = ab.preview_import(path, self.con)
        parsed = ab.PREVIEWS[preview["preview_id"]]["parsed"]
        self.assertEqual(parsed["bom"]["TOP-1"][0]["part_key"], "SUB-1")
        self.assertNotIn("SUB-1", {row["key"] for row in preview["parts"]})
        result = ab.commit_import(preview["preview_id"], None, self.con)
        self.assertIn("SUB-1", result["assemblies"])
        self.assertEqual(self.con.execute(
            "SELECT part_key FROM bom_lines WHERE assembly_code='TOP-1'").fetchone()[0], "SUB-1")
        self.assertEqual([(line["part_key"], line["qty"]) for line in ab.explode_bom(self.con, "TOP-1")],
                         [("PBX", 6)])

    def test_placeholder_hardware_pb_does_not_alias_distinct_import_lines(self):
        self.con.execute("""INSERT INTO parts(key,part_number,description)
                            VALUES('HARDWARE-ALIAS','HARDWARE','Existing placeholder alias')""")
        self.con.commit()
        workbook = openpyxl.Workbook()
        assemblies = workbook.active
        assemblies.title = "Assemblies"
        assemblies.append(["Code", "Name", "Type", "Revision"])
        assemblies.append(["ASM-HARDWARE", "Hardware assembly", "ASSEMBLY", "A"])
        bom = workbook.create_sheet("BOM")
        bom.append(["Assembly Code", "Item", "Qty", "Part Number", "Description"])
        bom.append(["ASM-HARDWARE", "1", 1, "HARDWARE", "Hex bolt"])
        bom.append(["ASM-HARDWARE", "2", 1, "HARDWARE", "Flat washer"])
        path = Path(self.temp.name) / "placeholder-hardware-pb.xlsx"
        workbook.save(path)

        preview = ab.preview_import(path, self.con)
        parsed_lines = ab.PREVIEWS[preview["preview_id"]]["parsed"]["bom"]["ASM-HARDWARE"]
        self.assertEqual([line["part_key"] for line in parsed_lines], ["HW:HEX BOLT", "HW:FLAT WASHER"])
        self.assertNotIn("HARDWARE-ALIAS", {line["part_key"] for line in parsed_lines})

    def test_preview_reports_bom_key_relinked_to_same_import_subassembly(self):
        self.con.execute("""INSERT INTO parts(key,part_number,g_number,description)
                            VALUES('REGISTERED-SUB1','SUB-1','G-SUB-1','Subassembly alias')""")
        self.con.execute("INSERT INTO assemblies(code,name,type) VALUES('TOP-RELINK','Top','ASSEMBLY')")
        self.con.execute("""INSERT INTO bom_lines(assembly_code,item,qty,part_key,part_number_raw,description)
                            VALUES('TOP-RELINK','1',2,'REGISTERED-SUB1','SUB-1','Subassembly')""")
        self.con.commit()
        workbook = openpyxl.Workbook()
        assemblies = workbook.active
        assemblies.title = "Assemblies"
        assemblies.append(["Code", "Name", "Type", "Revision", "Drawing Ref", "Notes"])
        assemblies.append(["TOP-RELINK", "Top", "ASSEMBLY", "A", "", ""])
        assemblies.append(["SUB-1", "Subassembly", "ASSEMBLY", "A", "", ""])
        bom = workbook.create_sheet("BOM")
        bom.append(["Assembly Code", "Item", "Qty", "Part Number", "Description"])
        bom.append(["TOP-RELINK", "1", 2, "SUB-1", "Subassembly"])
        bom.append(["SUB-1", "1", 3, "PBX", "Child part"])
        path = Path(self.temp.name) / "preview-subassembly-relink.xlsx"
        workbook.save(path)

        preview = ab.preview_import(path, self.con)
        top = next(row for row in preview["assemblies"] if row["code"] == "TOP-RELINK")
        self.assertEqual(top["changed"][0]["changes"]["part_key"], ["REGISTERED-SUB1", "SUB-1"])

    def test_cost_duplicate_keeps_real_drawing_number_from_nonwinning_row(self):
        self.con.execute("""INSERT INTO parts(key,part_number,g_number)
                            VALUES('PB303','HW-LE-M10-ZP','HW-LE-M10-ZP')""")
        self.con.commit()
        workbook = openpyxl.Workbook()
        sheet = workbook.active
        sheet.title = "Master"
        sheet.append(["Part Number", "Drawing Number", "Description", "EXW CNY"])
        sheet.append(["HW-LE-M10-ZP", "HW-LE-M10-ZP", "Hex nut", 10])
        sheet.append(["HW-LE-M10-ZP", "PB303", "Hex nut", 12])
        path = Path(self.temp.name) / "cost-duplicate.xlsx"
        workbook.save(path)

        preview = ab.preview_cost_workbook(path, self.con)
        parsed_part = ab.PREVIEWS[preview["preview_id"]]["parsed"]["parts"][0]
        self.assertEqual(parsed_part["exw_cny"], 10)
        self.assertEqual(parsed_part["part_number"], "PB303")
        ab.commit_cost_workbook(preview["preview_id"], self.con)
        self.assertEqual(self.con.execute("SELECT part_number FROM parts WHERE key='PB303'").fetchone()[0],
                         "PB303")

    def test_register_and_cost_import_reject_placeholder_drawing_numbers(self):
        for value in ("----", "_", "--", "NONE", "-_-_", "- _", "HARDWARE", "PB TBA", "TBA", "TBC", "N/A", "-"):
            with self.subTest(value=value):
                self.assertEqual(ab._register_real_pb(value, "G-1"), "")
                self.assertEqual(ab._cost_real_pb(value, "G-1"), "")
        self.assertEqual(ab._register_real_pb("PB-123", "G-1"), "PB-123")
        self.assertEqual(ab._cost_real_pb("PB-123", "G-1"), "PB-123")

    def test_cost_reimport_preserves_existing_pb_when_incoming_drawing_is_blank_or_rejected(self):
        self.con.executemany("""INSERT INTO parts(key,part_number,g_number)
            VALUES(?,?,?)""", [
            ("G-REJECT", "PB-KEEP-REJECT", "G-REJECT"),
            ("G-BLANK", "PB-KEEP-BLANK", "G-BLANK"),
            ("G20C26-0001-SS1", "B-720-8MGT-15-G", "G20C26-0001-SS1"),
        ])
        self.con.commit()
        workbook = openpyxl.Workbook()
        sheet = workbook.active
        sheet.title = "Master"
        sheet.append(["Part Number", "Drawing Number", "Description", "EXW CNY"])
        sheet.append(["G-REJECT", "----", "Rejected drawing", 10])
        sheet.append(["G-BLANK", "", "Blank drawing", 11])
        sheet.append(["G20C26-0001-SS1", "B-720-8MGT-15-G", "Hose clamp", 12])
        path = Path(self.temp.name) / "cost-preserve-drawing.xlsx"
        workbook.save(path)

        preview = ab.preview_cost_workbook(path, self.con)
        ab.commit_cost_workbook(preview["preview_id"], self.con)
        self.assertEqual(self.con.execute(
            "SELECT part_number FROM parts WHERE key='G-REJECT'").fetchone()[0], "PB-KEEP-REJECT")
        self.assertEqual(self.con.execute(
            "SELECT part_number FROM parts WHERE key='G-BLANK'").fetchone()[0], "PB-KEEP-BLANK")
        self.assertEqual(self.con.execute(
            "SELECT part_number FROM parts WHERE key='G20C26-0001-SS1'").fetchone()[0], "")

    def test_register_upload_preview_and_commit_use_auto_detected_flow(self):
        workbook = openpyxl.Workbook()
        sheet = workbook.active
        sheet.title = "Master"
        sheet.append(["PartsBender\nPart Number", "PartsBender 3D\nDrawing #/ Ref",
                      "PartsBender Description", "Classification"])
        sheet.append(["G-HTTP", "PB-HTTP", "HTTP register part", "C8"])
        path = Path(self.temp.name) / "register-upload.xlsx"
        workbook.save(path)
        boundary = "----AssemblyBuilderRegisterTest"
        content = path.read_bytes()
        raw_before = set(ab.RAW.glob("*")) if ab.RAW.exists() else set()
        body = (f"--{boundary}\r\nContent-Disposition: form-data; name=\"mode\"\r\n\r\nworkbook\r\n"
                f"--{boundary}\r\nContent-Disposition: form-data; name=\"file\"; filename=\"register.xlsx\"\r\n"
                "Content-Type: application/vnd.openxmlformats-officedocument.spreadsheetml.sheet\r\n\r\n").encode() \
            + content + f"\r\n--{boundary}--\r\n".encode()
        headers = {"Content-Type": f"multipart/form-data; boundary={boundary}", "X-PB-App": "1"}

        with self.http_server() as base:
            request = Request(base + "/api/import/preview", data=body, method="POST", headers=headers)
            with urlopen(request) as response:
                preview = json.loads(response.read())
            self.assertEqual(preview["mode"], "part_register")
            self.assertEqual(preview["counts"]["new_parts"], 1)
            preview_source = Path(ab.PREVIEWS[preview["preview_id"]]["path"])
            status, response = self.request(
                base, "POST", "/api/import/commit", {"preview_id": preview["preview_id"]},
                {"Content-Type": "application/json", "X-PB-App": "1"})
        committed = json.loads(response)
        self.assertEqual(status, 200)
        self.assertEqual(committed["counts"]["new_parts"], 1)
        archived = ab.DATA / committed["raw_path"]
        self.assertTrue(archived.is_file())
        self.assertIn("register.xlsx", archived.name)
        self.assertFalse(preview_source.exists())
        self.assertEqual(len(set(ab.RAW.glob("*")) - raw_before), 1)
        self.assertEqual(self.con.execute("SELECT part_number FROM parts WHERE key='G-HTTP'").fetchone()[0],
                         "PB-HTTP")

    def test_master_round_trip_keeps_blank_pb_blank(self):
        self.con.execute("""INSERT INTO parts(key,part_number,g_number,description)
                            VALUES('G-BLANK-PB','','G-BLANK-PB','Part without a drawing')""")
        self.con.execute("""INSERT INTO parts(key,part_number,g_number,description)
                            VALUES('KIT-IDENTITY','PB-KIT','KIT-IDENTITY','Kit identity')""")
        self.con.execute("INSERT INTO assemblies(code,name,type,drawing_ref) "
                         "VALUES('KIT-IDENTITY','Kit identity','KIT','PB-KIT')")
        self.con.commit()
        before = {tuple(row) for row in self.con.execute("SELECT key,part_number,g_number FROM parts")}
        path = Path(self.temp.name) / "blank-pb-master.xlsx"
        path.write_bytes(ab.master_workbook_export(self.con))
        workbook = openpyxl.load_workbook(path, data_only=True)
        sheet = workbook["Parts"]
        headers = {cell.value: cell.column for cell in sheet[1]}
        row_number = next(row[0].row for row in sheet.iter_rows(min_row=2)
                          if row[headers["Part Key"] - 1].value == "G-BLANK-PB")
        self.assertIn(sheet.cell(row_number, headers["Part Number"]).value, (None, ""))
        workbook.close()

        preview = ab.preview_master_workbook(path, self.con)
        self.assertEqual(preview["changes"], [])
        ab.commit_master_workbook(preview["preview_id"], self.con)
        after = {tuple(row) for row in self.con.execute("SELECT key,part_number,g_number FROM parts")}
        self.assertEqual(after, before)

    def test_bom_check_reports_missing_multiple_and_register_pb_identities(self):
        self.con.execute("INSERT INTO assemblies(code,name,type) VALUES('KIT-IDENTITY','Identity kit','KIT')")
        self.con.executemany("""INSERT INTO parts(key,part_number,g_number,description) VALUES(?,?,?,?)""", [
            ("PB-MISSING-G", "PB-MISSING-G", "", "Missing G part"),
            ("PB-MULTI-G", "PB-MULTI-G", "G1; G2, G3", "Multiple G part"),
            ("PB-CONFLICT", "APP-PB", "G-CONFLICT", "Conflicting PB part"),
        ])
        self.con.executemany("""INSERT INTO bom_lines(assembly_code,item,qty,part_key,part_number_raw,description,sort)
            VALUES('KIT-IDENTITY',?,?,?,?,?,?)""", [
            ("1", 1, "PB-MISSING-G", "PB-MISSING-G", "Missing G part", 0),
            ("2", 1, "PB-MULTI-G", "PB-MULTI-G", "Multiple G part", 1),
            ("3", 1, "PB-CONFLICT", "APP-PB", "Conflicting PB part", 2),
        ])
        self.con.execute("""INSERT INTO flags(assembly_code,item,issue)
                            VALUES('','PB-CONFLICT','Register PB REGISTER-PB differs from app PB APP-PB')""")
        self.con.commit()

        findings = ab.bom_check(self.con, "KIT-IDENTITY")
        identity_findings = {finding["check"]: finding for finding in findings
                             if finding["check"] in {"missing_g_number", "multiple_g_numbers",
                                                     "register_pb_conflict"}}
        self.assertEqual(set(identity_findings), {"missing_g_number", "multiple_g_numbers",
                                                  "register_pb_conflict"})
        self.assertEqual(identity_findings["missing_g_number"]["severity"], "amber")
        self.assertEqual(identity_findings["multiple_g_numbers"]["severity"], "red")
        self.assertEqual(identity_findings["register_pb_conflict"]["severity"], "amber")
        self.assertFalse(any(finding["check"] == "missing_drawing" for finding in findings))

    def test_issue_tracking_and_resend_needed(self):
        self.add_assembly("ASM-CHILD", [{"key": "PB-1", "part": "PB-1", "item": "1", "qty": 1}])
        self.add_assembly("ASM-PARENT", [{"key": "ASM-CHILD", "part": "ASM-CHILD", "item": "1", "qty": 2}])
        for code in ("ASM-CHILD", "ASM-PARENT"):
            self.con.execute("INSERT INTO files(assembly_code,kind,revision,sha256) VALUES(?,?,?,?)",
                             (code, "Drawing", "A", f"{code}-sha"))
        self.con.commit()
        headers = {"Content-Type": "application/json", "X-PB-App": "1"}
        with self.http_server() as base:
            status, _ = self.request(base, "POST", "/api/order/export",
                                     {"order": {"ASM-PARENT": 1}, "ref": "ORDER-1",
                                      "recipient": "China"}, headers)
            self.assertEqual(status, 200, _)
            status, _ = self.request(base, "POST", "/api/order/pack",
                                     {"order": {"ASM-PARENT": 1}, "ref": "ORDER-1",
                                      "recipient": "China"}, headers)
            self.assertEqual(status, 200, _)
        issued = {row["assembly_code"]: row for row in self.con.execute(
            "SELECT * FROM issues WHERE ref='ORDER-1'")}
        self.assertEqual(set(issued), {"ASM-CHILD", "ASM-PARENT"})
        self.assertEqual(issued["ASM-PARENT"]["recipient"], "China")
        self.assertIsNotNone(issued["ASM-PARENT"]["drawing_file_id"])
        self.assertEqual(issued["ASM-PARENT"]["drawing_sha256"], "ASM-PARENT-sha")
        parent_row = next(row for row in ab.dashboard_rows(self.con) if row["code"] == "ASM-PARENT")
        self.assertFalse(parent_row["resend_needed"])
        self.con.execute("UPDATE bom_lines SET qty=3 WHERE assembly_code='ASM-PARENT'")
        self.con.commit()
        parent_row = next(row for row in ab.dashboard_rows(self.con) if row["code"] == "ASM-PARENT")
        self.assertTrue(parent_row["resend_needed"])
        self.con.execute("UPDATE bom_lines SET qty=2 WHERE assembly_code='ASM-PARENT'")
        self.con.execute("UPDATE files SET sha256='changed-sha' WHERE assembly_code='ASM-PARENT'")
        self.con.commit()
        parent_row = next(row for row in ab.dashboard_rows(self.con) if row["code"] == "ASM-PARENT")
        self.assertTrue(parent_row["resend_needed"])

    def test_dashboard_keeps_healthy_rows_when_one_bom_has_a_cycle(self):
        self.add_assembly("CYCLE-A", [{"key": "CYCLE-B", "part": "CYCLE-B", "qty": 1}])
        self.add_assembly("CYCLE-B", [{"key": "CYCLE-A", "part": "CYCLE-A", "qty": 1}])
        self.add_assembly("HEALTHY", [])
        rows = {row["code"]: row for row in ab.dashboard_rows(self.con)}
        self.assertEqual(rows["CYCLE-A"]["status"], "cycle")
        self.assertIn("cycle detected", rows["CYCLE-A"]["cycle_error"])
        self.assertIn("HEALTHY", rows)

    def test_renamed_part_export_reimports_without_changes_and_keeps_prices(self):
        self.con.execute("INSERT INTO parts(key,part_number,description,material,supplier) "
                         "VALUES('PB-OLD','PB-OLD','Rotor','Steel','Supplier')")
        self.add_assembly("ASM-RENAME", [{"key": "PB-OLD", "part": "PB-OLD", "item": "1",
                                         "qty": 2, "description": "Rotor", "material": "Steel"}])
        ab.insert_part_cost(self.con, "PB-OLD", 12, "AUD", "Supplier", 1, "2025-10-01", "Manual")
        new_key = ab.part_key("PB-NEW", "Rotor")
        self.con.execute("UPDATE parts SET key=?,part_number='PB-NEW' WHERE key='PB-OLD'", (new_key,))
        self.con.execute("UPDATE bom_lines SET part_key=?,part_number_raw='PB-NEW' WHERE part_key='PB-OLD'",
                         (new_key,))
        self.con.execute("UPDATE part_costs SET part_key=? WHERE part_key='PB-OLD'", (new_key,))
        self.con.commit()
        path = Path(self.temp.name) / "renamed.xlsx"
        path.write_bytes(ab.workbook_export(self.con))
        preview = ab.preview_import(path, self.con)
        self.assertEqual(preview["counts"], {"assemblies": 1, "parts": 0, "prices": 0, "lines": 0, "flags": 0})
        self.assertEqual(ab.latest_cost(self.con, new_key)["unit_cost"], 12)

    def test_title_block_revision_wins_and_kits_skip_drawing_checks(self):
        try:
            import pymupdf
        except ImportError:
            self.skipTest("PyMuPDF unavailable")
        document = pymupdf.open()
        page = document.new_page(width=300, height=200)
        page.insert_text((180, 180), "REVISION")
        page.insert_text((220, 170), "F")
        folder = ab.FILES / "ASM-TITLE"
        folder.mkdir(parents=True)
        source = folder / "title.pdf"
        source.write_bytes(document.tobytes())
        document.close()
        self.con.execute("INSERT INTO assemblies(code,name,type,revision) VALUES('ASM-TITLE','Title','ASSEMBLY','F')")
        self.con.execute("INSERT INTO files(assembly_code,kind,filename,stored_path,revision) "
                         "VALUES('ASM-TITLE','Drawing','Title REV A.pdf',?,'A')",
                         (str(source.relative_to(ab.DATA)),))
        self.con.execute("INSERT INTO assemblies(code,name,type,revision) VALUES('KIT-TITLE','Kit','KIT','A')")
        self.con.commit()
        drawing = ab.latest_file_revision(self.con, "ASM-TITLE", "DRAWING")
        self.assertEqual(drawing["revision"], "F")
        self.assertFalse({"missing_drawing", "missing_production_pack"} &
                         {row["check"] for row in ab.bom_check(self.con, "KIT-TITLE")})
        kit = next(row for row in ab.dashboard_rows(self.con) if row["code"] == "KIT-TITLE")
        self.assertEqual((kit["drawing_rev"], kit["pack_rev"], kit["status"]), ("n/a", "n/a", "green"))

    def test_issue_hash_tracks_part_master_description(self):
        self.con.execute("INSERT INTO assemblies(code,name,type,revision) VALUES('ASM-HASH','Hash','ASSEMBLY','A')")
        self.con.execute("INSERT INTO parts(key,part_number,description,g_number,material) "
                         "VALUES('PB-HASH','PB-HASH','Original master','G-1','Steel')")
        self.con.execute("INSERT INTO bom_lines(assembly_code,item,qty,part_key,description,material,section) "
                         "VALUES('ASM-HASH','1',2,'PB-HASH','Line description','Steel','BUILD')")
        self.con.commit()
        ab.record_issues(self.con, {"ASM-HASH": 1}, "HASH-1", "China")
        row = next(row for row in ab.dashboard_rows(self.con) if row["code"] == "ASM-HASH")
        self.assertFalse(row["resend_needed"])
        self.con.execute("UPDATE parts SET description='Updated master' WHERE key='PB-HASH'")
        self.con.commit()
        row = next(row for row in ab.dashboard_rows(self.con) if row["code"] == "ASM-HASH")
        self.assertTrue(row["resend_needed"])

    def test_issue_with_empty_revision_does_not_need_resend(self):
        self.con.execute("INSERT INTO assemblies(code,name,type,revision) VALUES('ASM-NOREV','No rev','ASSEMBLY',NULL)")
        self.con.commit()
        ab.record_issues(self.con, {"ASM-NOREV": 1}, "NOREV-1", "China")
        row = next(row for row in ab.dashboard_rows(self.con) if row["code"] == "ASM-NOREV")
        self.assertFalse(row["resend_needed"])

    def test_fusion_comparison_is_read_only(self):
        self.add_assembly("ASM-FUSION", [{"key": "PB-1", "part": "PB-1", "item": "1", "qty": 2,
                                          "description": "Master description"}])
        self.con.execute("INSERT INTO parts(key,part_number,description,material) "
                         "VALUES('PB-1','PB-1','Master description','Steel')")
        self.con.commit()
        before = (ab.assembly_snapshot(self.con, "ASM-FUSION"),
                  self.con.execute("SELECT COUNT(*) FROM parts").fetchone()[0],
                  self.con.execute("SELECT COUNT(*) FROM edits").fetchone()[0],
                  self.con.execute("SELECT COUNT(*) FROM part_costs").fetchone()[0])
        csv_data = b"Item,Qty,Part Number,Description,Material\n1,3,PB-2,Changed description,Aluminium\n2,1,PB-2,Extra part,Aluminium\n"
        differences = ab.fusion_compare(self.con, "ASM-FUSION", "fusion.csv", csv_data)
        kinds = {row["type"] for row in differences}
        self.assertTrue({"quantity", "description", "part_number", "material", "added"} <= kinds)
        after = (ab.assembly_snapshot(self.con, "ASM-FUSION"),
                 self.con.execute("SELECT COUNT(*) FROM parts").fetchone()[0],
                 self.con.execute("SELECT COUNT(*) FROM edits").fetchone()[0],
                 self.con.execute("SELECT COUNT(*) FROM part_costs").fetchone()[0])
        self.assertEqual(before, after)

    def test_post_without_app_header_is_rejected(self):
        with self.http_server() as base:
            status, content = self.request(base, "POST", "/api/bom/line", {"assembly_code": "ASM-X"},
                                           {"Content-Type": "application/json"})
        self.assertEqual(status, 403)
        self.assertIn("X-PB-App", json.loads(content)["error"])

    def test_get_rejects_untrusted_host_header(self):
        with self.http_server() as base:
            status, content = self.request(base, "GET", "/", headers={"Host": "evil.example"})
        self.assertEqual(status, 403)
        self.assertIn("Host is not allowed", json.loads(content)["error"])

    def test_undo_create_refuses_to_delete_a_reused_price_id(self):
        self.con.execute("INSERT INTO parts(key,part_number) VALUES('PB-PRICE','PB-PRICE')")
        self.con.commit()
        headers = {"Content-Type": "application/json", "X-PB-App": "1"}
        with self.http_server() as base:
            status, content = self.request(base, "POST", "/api/part-cost",
                                           {"part_key": "PB-PRICE", "unit_cost": 10, "currency": "AUD"}, headers)
            self.assertEqual(status, 200, content)
            first_id = json.loads(content)["id"]
            create_edit = self.con.execute("SELECT id FROM edits WHERE tbl='part_costs' AND field='created' "
                                           "ORDER BY id DESC LIMIT 1").fetchone()[0]
            self.request(base, "POST", f"/api/part-cost/{first_id}/delete", {}, headers)
            status, content = self.request(base, "POST", "/api/part-cost",
                                           {"part_key": "PB-PRICE", "unit_cost": 20, "currency": "AUD"}, headers)
            self.assertEqual(status, 200, content)
            self.assertEqual(json.loads(content)["id"], first_id)
            status, content = self.request(base, "POST", f"/api/edits/{create_edit}/undo", {}, headers)
        self.assertEqual(status, 409)
        self.assertIn("row changed since; undo not possible", json.loads(content)["error"])
        self.assertEqual(self.con.execute("SELECT unit_cost FROM part_costs WHERE id=?", (first_id,)).fetchone()[0], 20)

    def test_undo_update_refuses_when_snapshot_row_has_changed(self):
        self.con.execute("INSERT INTO parts(key,part_number) VALUES('PB-EDIT','PB-EDIT')")
        self.con.commit()
        self.add_assembly("ASM-EDIT", [{"key": "PB-EDIT", "part": "PB-EDIT", "item": "1", "qty": 1}])
        headers = {"Content-Type": "application/json", "X-PB-App": "1"}
        with self.http_server() as base:
            status, content = self.request(base, "POST", "/api/part-cost",
                                           {"part_key": "PB-EDIT", "unit_cost": 10, "currency": "AUD"}, headers)
            self.assertEqual(status, 200, content)
            price_id = json.loads(content)["id"]
            status, content = self.request(base, "POST", "/api/other-cost",
                                           {"assembly_code": "ASM-EDIT", "name": "Pack", "amount": 1}, headers)
            self.assertEqual(status, 200, content)
            other_id = json.loads(content)["id"]
            line_id = self.con.execute("SELECT id FROM bom_lines WHERE assembly_code='ASM-EDIT'").fetchone()[0]
            cases = [
                ("part_costs", price_id, "unit_cost", 12, "UPDATE part_costs SET unit_cost=30 WHERE id=?"),
                ("assembly_other_costs", other_id, "amount", 2,
                 "UPDATE assembly_other_costs SET amount=30 WHERE id=?"),
                ("bom_lines", line_id, "qty", 2, "UPDATE bom_lines SET qty=30 WHERE id=?"),
            ]
            for table, row_id, field, value, mutation in cases:
                status, content = self.request(base, "POST", "/api/field",
                                               {"table": table, "id": row_id, "field": field, "value": value},
                                               headers)
                self.assertEqual(status, 200, content)
                edit_id = self.con.execute("SELECT id FROM edits WHERE tbl=? AND field=? "
                                           "ORDER BY id DESC LIMIT 1", (table, field)).fetchone()[0]
                self.con.execute(mutation, (row_id,))
                self.con.commit()
                status, content = self.request(base, "POST", f"/api/edits/{edit_id}/undo", {}, headers)
                self.assertEqual(status, 409)
                self.assertIn("row changed since; undo not possible", json.loads(content)["error"])

    def test_cycle_editor_and_order_return_clear_errors(self):
        self.add_assembly("CYCLE-A", [{"key": "CYCLE-B", "part": "CYCLE-B", "item": "1", "qty": 1}])
        self.add_assembly("CYCLE-B", [{"key": "CYCLE-A", "part": "CYCLE-A", "item": "1", "qty": 1}])
        with self.http_server() as base:
            status, content = self.request(base, "GET", "/api/assembly/CYCLE-A")
            detail = json.loads(content)
            self.assertEqual(status, 200)
            self.assertIn("cycle detected", detail["cycle_error"].lower())
            self.assertEqual(len(detail["bom"]), 1)
            status, content = self.request(base, "POST", "/api/order/combined", {"order": {"CYCLE-A": 1}},
                                           {"Content-Type": "application/json", "X-PB-App": "1"})
        self.assertEqual(status, 400)
        self.assertIn("cycle detected", json.loads(content)["error"].lower())

    def test_pdf_update_rewrites_parts_history_and_title_revision(self):
        try:
            import pymupdf
        except ImportError:
            self.skipTest("PyMuPDF unavailable")

        document = pymupdf.open()
        page = document.new_page(width=600, height=600)

        def draw_grid(xs, ys, rows):
            for x in xs:
                page.draw_line((x, ys[0]), (x, ys[-1]), color=(0, 0, 0), width=0.6)
            for y in ys:
                page.draw_line((xs[0], y), (xs[-1], y), color=(0, 0, 0), width=0.6)
            for row_index, row in enumerate(rows):
                for column, value in enumerate(row):
                    page.insert_textbox(pymupdf.Rect(xs[column] + 2, ys[row_index] + 2,
                                                      xs[column + 1] - 2, ys[row_index + 1] - 2),
                                        value, fontsize=7, fontname="helv")

        draw_grid([40, 90, 140, 230, 420], [70, 90, 110, 130],
                  [["Item", "Qty", "Part Number", "Description"],
                   ["1", "2", "PB-1", "Old description"]])
        draw_grid([40, 80, 110, 150, 320, 380, 440], [180, 200, 220],
                  [["Zone", "Sht", "Rev", "Description", "Date", "Approved"],
                   ["ALL", "1", "A", "Initial release", "01/01/2025", "AB"]])
        page.insert_text((300, 520), "REVISION", fontsize=8)
        page.insert_text((400, 520), "A", fontsize=8)
        pdf_data = document.tobytes()
        document.close()
        probe = pymupdf.open(stream=pdf_data, filetype="pdf")
        try:
            detected_parts, detected_history = ab._find_drawing_tables(probe)
        finally:
            probe.close()
        self.assertEqual(len(detected_parts), 1, detected_parts)
        self.assertEqual(len(detected_history), 1, detected_history)
        self.assertEqual(detected_parts[0]["geometry"]["x_bounds"], [40.0, 90.0, 140.0, 230.0, 420.0])
        self.assertEqual(detected_parts[0]["geometry"]["row_bounds"], [70.0, 90.0, 110.0, 130.0])
        self.assertEqual(detected_parts[0]["geometry"]["alignments"], [0, 0, 0, 0])

        self.add_assembly("ASM-PDF", [{"key": "PB-1", "part": "PB-1", "item": "1", "qty": 5,
                                       "description": "Updated description"}])
        folder = ab.FILES / "ASM-PDF"
        folder.mkdir(parents=True)
        source = folder / "source.pdf"
        source.write_bytes(pdf_data)
        cursor = self.con.execute("INSERT INTO files(assembly_code,kind,filename,stored_path,revision) "
                                  "VALUES('ASM-PDF','Drawing','sample REV A.pdf',?,'A')",
                                  (str(source.relative_to(ab.DATA)),))
        self.con.commit()
        headers = {"Content-Type": "application/json", "X-PB-App": "1"}
        with self.http_server() as base:
            status, content = self.request(base, "POST", "/api/drawings/preview",
                                           {"code": "ASM-PDF", "file_id": cursor.lastrowid, "revision": "B",
                                            "history_description": "Qty 2→5; description changed"}, headers)
            self.assertEqual(status, 200, content)
            preview = json.loads(content)
            self.assertTrue(preview["after_png"])
            draft_metadata = ab.DWG_PREVIEWS[preview["token"]]["metadata"]
            self.assertTrue(draft_metadata[0]["revhist"])
            self.assertEqual(draft_metadata[0]["revhist"]["rows"][1][3], "Initial release")
            self.assertEqual(draft_metadata[0]["revhist"]["rows"][2][3], "Qty 2->5; DESC changed")
            self.assertEqual(draft_metadata[0]["revhist"]["rows"][2][5], "TG")
            self.assertTrue(any("Qty 2->5" in value for row in draft_metadata[0]["revhist"]["rows"]
                                for value in row))
            status, content = self.request(base, "POST", "/api/drawings/confirm",
                                           {"token": preview["token"]}, headers)
        self.assertEqual(status, 200, content)
        saved = self.con.execute("SELECT * FROM files WHERE assembly_code='ASM-PDF' AND revision='B'").fetchone()
        self.assertIsNotNone(saved)
        self.assertTrue(source.is_file())
        table_metadata = self.con.execute("SELECT * FROM dwg_tables WHERE file_id=?",
                                          (saved["id"],)).fetchone()
        self.assertIsNotNone(table_metadata)
        self.assertEqual(table_metadata["header_rows"], 1)
        self.assertEqual(json.loads(table_metadata["columns_json"])["fields"],
                         ["item", "qty", "part_number", "description"])
        self.assertIn("Qty 2->5; DESC changed", table_metadata["revhist_json"])
        updated = pymupdf.open(ab.DATA / saved["stored_path"])
        try:
            page = updated[0]
            parts_text = page.get_text(clip=pymupdf.Rect(40, 70, 420, 130))
            history_text = page.get_text(clip=pymupdf.Rect(40, 180, 440, 245))
            title_text = page.get_text(clip=pymupdf.Rect(300, 500, 450, 540))
            all_text = page.get_text()
            spans = [span for block in page.get_text("dict")["blocks"] for line in block.get("lines", [])
                     for span in line.get("spans", [])]
            old_font = next(span["size"] for span in spans if "Initial release" in span["text"])
            new_font = next(span["size"] for span in spans if "Qty 2->5" in span["text"])
        finally:
            updated.close()
        self.assertIn("5", parts_text)
        self.assertNotIn("2", parts_text)
        self.assertNotIn("Old description", parts_text)
        self.assertIn("Updated description", parts_text)
        self.assertIn("Qty 2->5", history_text or all_text, draft_metadata)
        self.assertAlmostEqual(old_font, new_font, places=1)
        self.assertIn("B", history_text or all_text)
        self.assertIn("B", title_text)

    def test_pdf_split_parts_tables_keep_items_in_their_original_tables(self):
        try:
            import pymupdf
        except ImportError:
            self.skipTest("PyMuPDF unavailable")
        document = pymupdf.open()
        page = document.new_page(width=600, height=600)

        def draw_table(top, items, header_bottom=False):
            xs, ys = [40, 90, 140, 230, 420], [top, top + 20, top + 40, top + 60]
            for x in xs:
                page.draw_line((x, ys[0]), (x, ys[-1]), color=(0, 0, 0), width=0.6)
            for y in ys:
                page.draw_line((xs[0], y), (xs[-1], y), color=(0, 0, 0), width=0.6)
            data = [[item, str(int(item)), f"PB-{item}", f"Part {item}"] for item in items]
            rows = [*data, ["Item", "Qty", "Part Number", "Description"]] if header_bottom else \
                [["Item", "Qty", "Part Number", "Description"], *data]
            for row_index, row in enumerate(rows):
                for column, value in enumerate(row):
                    page.insert_textbox(pymupdf.Rect(xs[column] + 2, ys[row_index] + 2,
                                                      xs[column + 1] - 2, ys[row_index + 1] - 2),
                                        value, fontsize=7, fontname="helv")

        draw_table(70, ["1", "2"])
        draw_table(180, ["3", "4"], header_bottom=True)
        pdf_data = document.tobytes()
        document.close()
        self.add_assembly("ASM-SPLIT", [
            {"key": f"PB-{item}", "part": f"PB-{item}", "item": item, "qty": index + 1,
             "description": f"New part {item}"}
            for index, item in enumerate(("1", "2", "2.1", "3", "4"))
        ])
        folder = ab.FILES / "ASM-SPLIT"
        folder.mkdir(parents=True)
        source = folder / "split.pdf"
        source.write_bytes(pdf_data)
        cursor = self.con.execute("INSERT INTO files(assembly_code,kind,filename,stored_path,revision) "
                                  "VALUES('ASM-SPLIT','Drawing','split REV A.pdf',?,'A')",
                                  (str(source.relative_to(ab.DATA)),))
        self.con.commit()
        result = ab.update_drawing_pdf(self.con, "ASM-SPLIT", cursor.lastrowid, "B")
        tables = result["metadata"][0]["geometry"]["tables"]
        self.assertEqual([table["source_items"] for table in tables], [["1", "2", "2.1"], ["3", "4"]])
        updated = pymupdf.open(stream=result["pdf"], filetype="pdf")
        try:
            first_table = updated[0].get_text(clip=pymupdf.Rect(40, 70, 420, 130))
            second_table = updated[0].get_text(clip=pymupdf.Rect(40, 180, 420, 240))
        finally:
            updated.close()
        self.assertIn("2.1", first_table)
        self.assertNotIn("2.1", second_table)
        self.assertIn("1", first_table)
        self.assertIn("3", second_table)
        self.assertNotIn("1", second_table)


    def test_review_group_acceptance_and_title_block_revision_snapshot(self):
        self.con.execute("INSERT INTO assemblies(code,name,type,revision) VALUES('ASM-EMPTY','Empty','ASSEMBLY','A')")
        self.con.commit()
        findings = ab.bom_check(self.con, "ASM-EMPTY")
        self.assertEqual(findings[0]["check"], "no_bom_lines")
        empty_bom_group = [row for row in findings if row["check"] == "no_bom_lines"]
        self.assertEqual(ab.accept_bom_findings(self.con, empty_bom_group, "confirmed"), 1)
        self.con.commit()
        self.assertFalse(any(row["check"] == "no_bom_lines" for row in ab.bom_check(self.con, "ASM-EMPTY")))
        accepted = next(row for row in ab.bom_check(self.con, "ASM-EMPTY", show_accepted=True)
                        if row["check"] == "no_bom_lines")
        self.assertTrue(accepted["ignored"])
        previous = ab.set_bom_revision_from_drawing(self.con, "ASM-EMPTY", "F")
        self.con.commit()
        self.assertEqual(previous, "A")
        self.assertEqual(self.con.execute("SELECT revision FROM assemblies WHERE code='ASM-EMPTY'").fetchone()[0], "F")
        snapshot = self.con.execute("SELECT revision,summary FROM bom_revisions WHERE assembly_code='ASM-EMPTY'").fetchone()
        self.assertEqual(snapshot["revision"], "F")
        self.assertIn("title block", snapshot["summary"])

    def test_master_workbook_round_trip_and_one_value_diff(self):
        self.con.execute("""INSERT INTO parts(key,part_number,g_number,description,classification,supplier,
            exw_cny,tool_cny,moq,weight_kg,duty_exempt,web_rrp_aud,catalogue_rrp_aud,
            markup_cny_override,cost_notes,local_supply)
          VALUES('G-1','PB-1','G-1','Clamp','Machined','Supplier A',100,20,10,0.5,0,30,42,0,'Master note',1)""")
        self.con.execute("INSERT INTO parts(key,part_number,description) VALUES('-ABC','-abc','Safe marker test')")
        self.con.execute("""INSERT INTO assemblies(code,name,type,revision,web_rrp_aud,catalogue_rrp_aud)
                            VALUES('ASM-1','Pump','ASSEMBLY','A',500,550)""")
        self.con.execute("""INSERT INTO bom_lines(assembly_code,item,qty,part_key,part_number_raw,description,section,sort)
          VALUES('ASM-1','1',2,'G-1','PB-OLD','Clamp','BUILD',7)""")
        self.con.execute("""INSERT INTO bom_lines(assembly_code,item,qty,part_key,part_number_raw,description,section,sort)
          VALUES('ASM-1','2',1,'----','----','','BUILD',13)""")
        self.con.commit()
        self.assertEqual(ab.safe_cell("-"), "-")
        self.assertEqual(ab.safe_cell("----  "), "----  ")
        self.assertEqual(ab._value(["'--marker"], {"part number": 0}, "part number"), "--marker")
        path = Path(self.temp.name) / "master.xlsx"
        path.write_bytes(ab.master_workbook_export(self.con))
        preview = ab.preview_master_workbook(path, self.con)
        self.assertEqual(preview["changes"], [])
        ab.commit_master_workbook(preview["preview_id"], self.con)
        expected_bom = [tuple(row) for row in self.con.execute(
            "SELECT assembly_code,item,qty,part_key,part_number_raw,description,material,section,notes,sort "
            "FROM bom_lines ORDER BY assembly_code,sort,id")]
        self.con.execute("DELETE FROM bom_lines")
        self.con.commit()
        restored = ab.preview_master_workbook(path, self.con)
        self.assertTrue(any(row["table"] == "bom_lines" for row in restored["changes"]))
        ab.commit_master_workbook(restored["preview_id"], self.con)
        actual_bom = [tuple(row) for row in self.con.execute(
            "SELECT assembly_code,item,qty,part_key,part_number_raw,description,material,section,notes,sort "
            "FROM bom_lines ORDER BY assembly_code,sort,id")]
        normalize_bom = lambda rows: [tuple("" if value is None else value for value in row) for row in rows]
        self.assertEqual(normalize_bom(actual_bom), normalize_bom(expected_bom))
        self.assertEqual(ab.preview_master_workbook(path, self.con)["changes"], [])
        self.assertEqual(self.con.execute("SELECT local_supply FROM parts WHERE key='G-1'").fetchone()[0], 1)
        self.assertEqual(self.con.execute("SELECT catalogue_rrp_aud FROM parts WHERE key='G-1'").fetchone()[0], 42)
        self.assertEqual(self.con.execute(
            "SELECT catalogue_rrp_aud FROM assemblies WHERE code='ASM-1'").fetchone()[0], 550)
        workbook = openpyxl.load_workbook(path)
        parts_sheet = workbook["Parts"]
        headers = {cell.value: cell.column for cell in parts_sheet[1]}
        row_number = next(row[0].row for row in parts_sheet.iter_rows(min_row=2)
                          if row[headers["G-Number"] - 1].value == "G-1")
        parts_sheet.cell(row_number, headers["EXW CNY"]).value = 125
        workbook.save(path)
        changed = ab.preview_master_workbook(path, self.con)
        diffs = [field for row in changed["changes"] for field in row["changes"]]
        self.assertEqual(len(diffs), 1)
        self.assertEqual(diffs[0]["field"], "exw_cny")
        ab.commit_master_workbook(changed["preview_id"], self.con)
        self.assertEqual(self.con.execute("SELECT exw_cny FROM parts WHERE key='G-1'").fetchone()[0], 125)

    def test_master_preview_ignores_fields_from_omitted_columns(self):
        self.con.execute("""INSERT INTO parts(key,part_number,g_number,description,material,supplier,exw_cny)
                            VALUES('G-OPTIONAL','PB-OPTIONAL','G-OPTIONAL','Optional test','Steel','Supplier A',10)""")
        self.con.execute("""INSERT INTO assemblies(code,name,type,notes)
                            VALUES('ASM-OPTIONAL','Optional assembly','ASSEMBLY','Keep this note')""")
        self.con.commit()

        path = Path(self.temp.name) / "master-optional-columns.xlsx"
        path.write_bytes(ab.master_workbook_export(self.con))
        workbook = openpyxl.load_workbook(path)

        parts = workbook["Parts"]
        part_headers = {cell.value: cell.column for cell in parts[1]}
        parts.delete_cols(part_headers["Material"])
        parts = workbook["Parts"]
        part_headers = {cell.value: cell.column for cell in parts[1]}
        parts.delete_cols(part_headers["Supplier"])
        parts = workbook["Parts"]
        part_headers = {cell.value: cell.column for cell in parts[1]}
        part_row = next(row[0].row for row in parts.iter_rows(min_row=2)
                        if row[part_headers["Part Key"] - 1].value == "G-OPTIONAL")
        parts.cell(part_row, part_headers["EXW CNY"]).value = 25

        assemblies = workbook["Assemblies"]
        assembly_headers = {cell.value: cell.column for cell in assemblies[1]}
        assemblies.delete_cols(assembly_headers["Notes"])
        workbook.save(path)

        preview = ab.preview_master_workbook(path, self.con)
        self.assertEqual(len(preview["changes"]), 1)
        self.assertEqual(preview["changes"][0]["table"], "parts")
        self.assertEqual(preview["changes"][0]["key"], "G-OPTIONAL")
        self.assertEqual([change["field"] for change in preview["changes"][0]["changes"]], ["exw_cny"])

    def test_master_workbook_preserves_explicit_part_key_distinct_from_g_number(self):
        key = "PB123|X"
        self.con.execute("""INSERT INTO parts(key,part_number,g_number,description,exw_cny)
                            VALUES(?,?,?,?,?)""", (key, "PB123", "G1C01-0001-XX", "Synthetic keyed part", 10))
        self.con.commit()
        path = Path(self.temp.name) / "explicit-key.xlsx"
        path.write_bytes(ab.master_workbook_export(self.con))

        workbook = openpyxl.load_workbook(path)
        sheet = workbook["Parts"]
        headers = {clean: cell.column for cell in sheet[1]
                   if (clean := ab.clean(cell.value))}
        self.assertEqual(sheet.cell(1, 1).value, "Part Key")
        row_number = next(row[0].row for row in sheet.iter_rows(min_row=2)
                          if row[headers["Part Key"] - 1].value == key)
        sheet.cell(row_number, headers["EXW CNY"]).value = 20
        workbook.save(path)

        preview = ab.preview_master_workbook(path, self.con)
        ab.commit_master_workbook(preview["preview_id"], self.con)
        self.assertEqual(self.con.execute("SELECT COUNT(*) FROM parts WHERE g_number='G1C01-0001-XX'").fetchone()[0],
                         1)
        self.assertEqual(self.con.execute("SELECT exw_cny FROM parts WHERE key=?", (key,)).fetchone()[0], 20)
        unchanged = ab.preview_master_workbook(path, self.con)
        self.assertEqual(unchanged["changes"], [])

    def test_master_bom_resolves_new_part_number_alias_to_imported_key(self):
        path = Path(self.temp.name) / "new-master-bom-alias.xlsx"
        path.write_bytes(ab.master_workbook_export(self.con))
        workbook = openpyxl.load_workbook(path)

        parts = workbook["Parts"]
        part_headers = {ab.clean(cell.value): cell.column for cell in parts[1]}
        part_row = [None] * len(part_headers)
        for field, value in {"Part Key": "G-NEW", "Part Number": "PBNEW", "G-Number": "G-NEW",
                             "Description": "Incoming alias part", "EXW CNY": 10}.items():
            part_row[part_headers[field] - 1] = value
        parts.append(part_row)

        assemblies = workbook["Assemblies"]
        assembly_headers = {ab.clean(cell.value): cell.column for cell in assemblies[1]}
        assembly_row = [None] * len(assembly_headers)
        for field, value in {"Code": "ASM-NEW", "Name": "New assembly", "Type": "ASSEMBLY"}.items():
            assembly_row[assembly_headers[field] - 1] = value
        assemblies.append(assembly_row)

        bom = workbook["BOM"]
        bom_headers = {ab.clean(cell.value): cell.column for cell in bom[1]}
        bom_row = [None] * len(bom_headers)
        for field, value in {"Assembly Code": "ASM-NEW", "Item": "1", "Qty": 1, "Part Key": "PBNEW",
                             "Part Number": "PBNEW", "Part Number Raw": "PBNEW",
                             "Description": "Incoming alias part"}.items():
            bom_row[bom_headers[field] - 1] = value
        bom.append(bom_row)
        workbook.save(path)

        preview = ab.preview_master_workbook(path, self.con)
        parsed_bom = ab.PREVIEWS[preview["preview_id"]]["parsed"]["bom"]
        self.assertEqual(parsed_bom[0]["part_key"], "G-NEW")
        ab.commit_master_workbook(preview["preview_id"], self.con)
        self.assertEqual(self.con.execute(
            "SELECT part_key FROM bom_lines WHERE assembly_code='ASM-NEW'").fetchone()[0], "G-NEW")

    def test_master_round_trip_preserves_origin_paint_and_destination_duties(self):
        self.con.execute("""INSERT INTO parts(key,part_number,g_number,description,origin,origin_currency,
                            origin_cost,hs_code) VALUES('G-ORIGIN','PB-ORIGIN','G-ORIGIN','Origin fixture',
                            'ZA','ZAR',100,'HS-ORIGIN')""")
        self.con.execute("""INSERT INTO assemblies(code,name,type,origin,origin_currency,origin_cost,
                            paint_hours,paint_rate_cny,paint_material_cny,paint_tools_cny)
                            VALUES('ASM-ORIGIN','Assembly fixture','ASSEMBLY','AU','AUD',50,0.25,25,50,0)""")
        self.con.execute("INSERT INTO hs_duty(destination,hs_code,duty_pct) VALUES('US','HS-ORIGIN',12)")
        self.con.execute("INSERT INTO product_dest_duty(product_code,destination,duty_pct) "
                         "VALUES('G-ORIGIN','AU',3)")
        self.con.commit()
        path = Path(self.temp.name) / "origin-master.xlsx"
        path.write_bytes(ab.master_workbook_export(self.con))

        fresh = ab.db(Path(self.temp.name) / "fresh" / "assemblies.db")
        try:
            preview = ab.preview_master_workbook(path, fresh)
            ab.commit_master_workbook(preview["preview_id"], fresh)
            part = fresh.execute("SELECT origin,origin_currency,origin_cost FROM parts WHERE key='G-ORIGIN'").fetchone()
            assembly = fresh.execute("""SELECT origin,origin_currency,origin_cost,paint_hours,paint_rate_cny,
                paint_material_cny,paint_tools_cny FROM assemblies WHERE code='ASM-ORIGIN'""").fetchone()
            self.assertEqual(tuple(part), ("ZA", "ZAR", 100))
            self.assertEqual(tuple(assembly), ("AU", "AUD", 50, 0.25, 25, 50, 0))
            self.assertEqual(fresh.execute(
                "SELECT duty_pct FROM hs_duty WHERE destination='US' AND hs_code='HS-ORIGIN'").fetchone()[0], 12)
            self.assertEqual(fresh.execute(
                "SELECT duty_pct FROM product_dest_duty WHERE product_code='G-ORIGIN' AND destination='AU'"
            ).fetchone()[0], 3)
            self.assertEqual(ab.preview_master_workbook(path, fresh)["changes"], [])
        finally:
            fresh.close()

    def test_master_workbook_settings_export_uses_global_values(self):
        self.con.execute("INSERT OR REPLACE INTO cost_settings(key,value) VALUES('duty_pct','7')")
        self.con.execute("""INSERT INTO destination_overrides(destination,key,value) VALUES('AU','duty_pct','1')
                            ON CONFLICT(destination,key) DO UPDATE SET value=excluded.value""")
        self.con.execute("INSERT INTO parts(key,part_number,exw_cny,weight_kg) VALUES('P-DEST','P-DEST',100,0)")
        self.con.commit()
        costs_before = {destination: ab.evaluate_cost_product(self.con, "P-DEST", "part", destination)["landed_usd"]
                        for destination in ("US", "EU")}

        path = Path(self.temp.name) / "settings-global.xlsx"
        path.write_bytes(ab.master_workbook_export(self.con))
        workbook = openpyxl.load_workbook(path, data_only=True)
        setting = next(row[1].value for row in workbook["Settings"].iter_rows(min_row=2)
                       if row[0].value == "duty_pct")
        self.assertEqual(setting, 7)
        workbook.close()

        preview = ab.preview_master_workbook(path, self.con)
        ab.commit_master_workbook(preview["preview_id"], self.con)
        costs_after = {destination: ab.evaluate_cost_product(self.con, "P-DEST", "part", destination)["landed_usd"]
                       for destination in ("US", "EU")}
        self.assertEqual(costs_after, costs_before)


if __name__ == "__main__":
    unittest.main()
