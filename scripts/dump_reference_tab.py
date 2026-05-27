"""Dump all tabs of PA_Business_Rules.xlsx, with special focus on the Reference tab
so we can audit whether our PARAMS field definitions match the snips the organizers
supplied as ground-truth examples."""
import sys
from pathlib import Path
from openpyxl import load_workbook

ROOT = Path(__file__).resolve().parent.parent
XLSX = ROOT / "PA_Business_Rules.xlsx"

wb = load_workbook(XLSX, data_only=True)
print("=== Tabs in PA_Business_Rules.xlsx ===")
for n in wb.sheetnames:
    ws = wb[n]
    print(f"  - {n!r}  rows={ws.max_row}  cols={ws.max_column}")
print()

target_names = [n for n in wb.sheetnames if "ref" in n.lower()]
print(f"Reference-ish tabs: {target_names}")
print()

for name in target_names:
    ws = wb[name]
    print(f"=== Tab: {name!r}  ({ws.max_row} x {ws.max_column}) ===")
    for r in range(1, min(ws.max_row, 200) + 1):
        row = []
        for c in range(1, ws.max_column + 1):
            v = ws.cell(row=r, column=c).value
            if v is None:
                row.append("")
            else:
                s = str(v).replace("\n", " | ")
                if len(s) > 220:
                    s = s[:217] + "..."
                row.append(s)
        if any(x.strip() for x in row):
            print(f"  [r{r}] " + " || ".join(row))
    print()
