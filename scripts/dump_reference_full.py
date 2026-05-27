"""Dump the Reference tab fully (no truncation) so we can read every snip."""
from pathlib import Path
from openpyxl import load_workbook

ROOT = Path(__file__).resolve().parent.parent
wb = load_workbook(ROOT / "PA_Business_Rules.xlsx", data_only=True)
ws = wb["Reference"]

# Find header row (row 4 from the previous dump)
print(f"Reference tab: {ws.max_row} rows x {ws.max_column} cols\n")

# Walk every row 4..30 (data is rows 5-16)
for r in range(4, 18):
    print(f"\n========== ROW {r} ==========")
    for c in range(1, ws.max_column + 1):
        v = ws.cell(row=r, column=c).value
        if v is None or (isinstance(v, str) and not v.strip()):
            continue
        s = str(v)
        col_letter = ws.cell(row=r, column=c).column_letter
        print(f"  [{col_letter} col {c}]")
        for line in s.splitlines():
            print(f"      {line}")
