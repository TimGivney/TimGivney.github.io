# PB Assembly Builder

PB Assembly Builder is a small local program for building pump-part orders, keeping assembly BOMs up to date, and estimating landed costs. It does not need an internet connection and does not include any PartsBender data. The first time it runs, its database is empty.

## Start the program

### Windows

Download and unzip `AssemblyBuilder-windows.zip`, then double-click `AssemblyBuilder.exe`. Your browser opens the program. If you are running from the Python source instead, double-click `run.bat`.

### Linux

Download and unpack `AssemblyBuilder-linux.tar.gz`. In a terminal, open the unpacked folder and run:

```sh
chmod +x AssemblyBuilder
./AssemblyBuilder
```

To run from source, use `./run.sh`. Python 3.10 or newer, `openpyxl`, and `pymupdf` are needed; the launch scripts offer to install the Python packages if they are missing. The app still starts without PyMuPDF, but the PDF drawing-table feature will show an install message.

**PyMuPDF licensing:** PDF table editing uses PyMuPDF, which is offered under AGPL-3.0 or a commercial license. This is a public repository; anyone distributing the bundled program must review and comply with the applicable PyMuPDF license terms (or obtain a commercial license). This note is not legal advice.

The program normally listens only on this computer at `http://127.0.0.1:8766`. To choose another local port, set `ASSEMBLYBUILDER_PORT` before starting it. To share it on a trusted local network, start it with `--host 0.0.0.0`; to start it without opening a browser, use `--no-browser`. Anyone who can reach a shared instance can edit its data, so only share on a trusted network.

## Where your information is stored

The data folder sits beside the program (or source script). It contains:

* `assemblies.db` — your assemblies, BOMs, prices, settings, and order history.
* `files/` — documents attached to assemblies.
* `raw/` — original workbooks copied on import.
* `exports/` — reserved for saved exports.

The folder is named `AssemblyBuilder` beside the Windows executable and source script. Beside the Linux one-file executable it is named `AssemblyBuilder_data`, since Linux cannot have a file and directory with the same name.

Keep a backup of this folder. The program does not upload your files anywhere. New versions add database fields without deleting existing data.

## Import your data

The **DASHBOARD** is the starting page. It compares each active assembly's BOM revision with attached drawing and production-pack revisions, lists pending BOM edits since the last snapshot, shows BOM Check counts and missing prices, and warns when an issued order needs to be resent.

Open **DATA**, choose a workbook, and click **Preview import**. Review the proposed assembly/line changes, then commit the assemblies you want. Part-sheet descriptions are the part master; BOM-line descriptions remain exactly as supplied by each drawing. An import never deletes parts from the parts register. For an assembly included in the BOM sheet, its BOM lines are replaced by that sheet's lines. Each commit makes a revision snapshot; the uploaded workbook is retained in `raw/`.

The standard `.xlsx` workbook uses these sheet names and header rows (header matching ignores case and extra columns):

* **Assemblies:** Code, Name, Type, Revision, Drawing Ref, Notes
* **BOM:** Assembly Code, Item, Qty, Part Number, Description, Material, Section, Notes
* **Parts:** Part Number, G-Number, Description, Material, Classification, Supplier Type, Supplier, Suggested Code, Unit Cost, Currency, Cost Date, HS Code, Weight kg, Notes
* **Flags:** Assembly Code, Item, Issue

Sheets can be left out. A part number of `HARDWARE`, `-`, `----`, or blank is identified using its normalized description, allowing identical hardware descriptions to be shared between assemblies. Prices are kept as dated history; the latest date is current.

Use **CAD parts list** to import one `.xlsx` or `.csv` parts list into an existing assembly. The program looks for `Item` and `Qty` in the first 15 rows; Part Number, Description, and Material are optional.

Use **Prices** to import a price list with Part Number, Unit Cost, Currency, Supplier, Date, and optional MOQ. You can also preview and import matching price rows from a PartsFinder `partsfinder.db`; it is opened read-only and matched using PB part numbers.

The **Export full workbook** button writes the current data back to the same four-sheet format. Use **Check Fusion BOM against master** for a read-only comparison with a Fusion CSV/XLSX export; it reports differences without changing the Assembly Builder BOM.

Open **BOM CHECK** to filter live red, amber, and information findings by assembly and check. A finding opens its BOM line or part record. Accepted findings are hidden unless **Show accepted** is enabled.

## Build and place an order

On **ORDER**, set a quantity on any assembly or kit. The combined BOM consolidates shared items, expands sub-assemblies, shows where each item is used, and totals available prices in AUD. A part without a price is included in the missing-price count. Hardware overage is optional and defaults to zero.

Save an order with a reference, load a saved order, print it, or export its Excel workbook. Enter the recipient (China by default); Excel and ZIP exports record each ordered assembly and nested sub-assembly as an issue. **Download Order Pack** creates a ZIP with the order workbook, attached files for ordered assemblies and their sub-assemblies, and a README listing open flags. Exported files include the order reference and date.

## Updating BOMs and documents

Use **ASSEMBLIES** to edit assembly details and BOM lines, add lines, duplicate an assembly for a variant, or bump its suggested next revision with a short change summary. The revision history records snapshots. Attach drawings and production documents on the assembly page; files are stored under `files/<assembly-code>/`. For a PDF drawing, choose **Update DWG table** to preview a parts-list rewrite and new Revision History line before saving a new drawing revision. The original is retained. Open flags remain visible until explicitly resolved. Parts and their price history can be searched from **PARTS**.

## Costing

In **COSTING**, enter exchange rates as AUD per one unit of foreign currency (AUD is fixed at 1). Rates and destination costs are initially zero; enter the figures you want to use. The displayed landed-cost build-up uses the formulas shown in the program and distinguishes recoverable GST/VAT from included taxes. Cost figures are estimates and should be checked against current supplier, freight, duty, and tax information.

To remove the local data, open **DATA**, choose Flush all data, and type `FLUSH`. This permanently deletes the local database and imported/attached files.
