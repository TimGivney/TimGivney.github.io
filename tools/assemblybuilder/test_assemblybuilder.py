import io
import tempfile
import unittest
import zipfile
from pathlib import Path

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

    def test_bom_part_updates_normalize_quotes_and_flag_real_conflicts(self):
        self.add_assembly("ASM-1", [])
        key = ab.part_key("HARDWARE", 'M8 bolt “30 mm”')
        self.con.execute("INSERT INTO parts(key,part_number,description) VALUES(?,?,?)",
                         (key, "HARDWARE", 'M8 bolt “30 mm”'))
        ab.upsert_bom_part(self.con, "ASM-1", {
            "part_number_raw": "HARDWARE", "description": " M8   bolt ″30 mm″ ", "material": "Steel"}, key)
        self.assertEqual(self.con.execute("SELECT COUNT(*) FROM flags").fetchone()[0], 0)
        ab.upsert_bom_part(self.con, "ASM-1", {
            "part_number_raw": "HARDWARE", "description": "M8 washer", "material": "Steel"}, key)
        self.assertEqual(self.con.execute("SELECT COUNT(*) FROM flags").fetchone()[0], 1)
        self.assertEqual(self.con.execute("SELECT description FROM parts WHERE key=?", (key,)).fetchone()[0],
                         "M8   bolt ″30 mm″")

    def test_hardware_overage_rounds_up(self):
        self.assertEqual(ab.hardware_qty(5, "HW:M8", overage_pct=10), 6)
        self.assertEqual(ab.hardware_qty(5.2, "PB-1", overage_pct=10), 5.2)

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
        self.add_assembly("ASM-Z", [{"key": "PB-1", "part": "PB-1", "item": "1", "qty": 1}])
        folder = ab.FILES / "ASM-Z"
        folder.mkdir(parents=True)
        stored = folder / "drawing.pdf"
        stored.write_bytes(b"synthetic drawing")
        self.con.execute("INSERT INTO files(assembly_code,kind,filename,stored_path,uploaded,sha256) "
                         "VALUES('ASM-Z','Drawing','drawing.pdf',?,'2025-01-01','test')",
                         (str(stored.relative_to(ab.DATA)),))
        self.con.commit()
        payload = ab.order_pack(self.con, {"ASM-Z": 2}, "REF-1")
        with zipfile.ZipFile(io.BytesIO(payload)) as archive:
            names = set(archive.namelist())
            self.assertIn("REF-1/BOM_REF-1.xlsx", names)
            self.assertIn("REF-1/ASM-Z Rev A/drawing.pdf", names)


if __name__ == "__main__":
    unittest.main()
