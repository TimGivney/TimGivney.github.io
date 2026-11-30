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

To run from source, use `./run.sh`. Python 3.10 or newer and `openpyxl` are needed; `run.sh` offers to install `openpyxl` if it is missing.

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

Open **DATA**, choose a workbook, and click **Preview import**. Review the proposed assembly/line changes, then commit the assemblies you want. An import never deletes parts from the parts register. For an assembly included in the BOM sheet, its BOM lines are replaced by that sheet's lines. Each commit makes a revision snapshot; the uploaded workbook is retained in `raw/`.

The standard `.xlsx` workbook uses these sheet names and header rows (header matching ignores case and extra columns):

* **Assemblies:** Code, Name, Type, Revision, Drawing Ref, Notes
* **BOM:** Assembly Code, Item, Qty, Part Number, Description, Material, Section, Notes
* **Parts:** Part Number, G-Number, Description, Material, Classification, Supplier Type, Supplier, Suggested Code, Unit Cost, Currency, Cost Date, HS Code, Weight kg, Notes
* **Flags:** Assembly Code, Item, Issue

Sheets can be left out. A part number of `HARDWARE`, `-`, `----`, or blank is identified using its normalized description, allowing identical hardware descriptions to be shared between assemblies. Prices are kept as dated history; the latest date is current.

Use **CAD parts list** to import one `.xlsx` or `.csv` parts list into an existing assembly. The program looks for `Item` and `Qty` in the first 15 rows; Part Number, Description, and Material are optional.

Use **Prices** to import a price list with Part Number, Unit Cost, Currency, Supplier, Date, and optional MOQ. You can also preview and import matching price rows from a PartsFinder `partsfinder.db`; it is opened read-only and matched using PB part numbers.

The **Export full workbook** button writes the current data back to the same four-sheet format.

## Build and place an order

On **ORDER**, set a quantity on any assembly or kit. The combined BOM consolidates shared items, expands sub-assemblies, shows where each item is used, and totals available prices in AUD. A part without a price is included in the missing-price count. Hardware overage is optional and defaults to zero.

Save an order with a reference, load a saved order, print it, or export its Excel workbook. **Download Order Pack** creates a ZIP with the order workbook, attached files for ordered assemblies and their sub-assemblies, and a README listing open flags.

## Updating BOMs and documents

Use **ASSEMBLIES** to edit assembly details and BOM lines, add lines, duplicate an assembly for a variant, or bump its revision with a short change summary. The revision history records snapshots. Attach drawings and production documents on the assembly page; files are stored under `files/<assembly-code>/`. Open flags remain visible until explicitly resolved. Parts and their price history can be searched from **PARTS**.

## Costing

In **COSTING**, enter exchange rates as AUD per one unit of foreign currency (AUD is fixed at 1). Rates and destination costs are initially zero; enter the figures you want to use. The displayed landed-cost build-up uses the formulas shown in the program and distinguishes recoverable GST/VAT from included taxes. Cost figures are estimates and should be checked against current supplier, freight, duty, and tax information.

To remove the local data, open **DATA**, choose Flush all data, and type `FLUSH`. This permanently deletes the local database and imported/attached files.
