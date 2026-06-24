"""
Demo script — run from this directory:

    python run_demo.py

Or from project root:

    python src/mdcspc_enrich/run_demo.py

Reads demo_input.csv, enriches with SPC, writes demo_input_enriched.csv.
"""

import sys
from pathlib import Path

# Add parent src/ to path so mdcspc_enrich is importable
src_dir = Path(__file__).resolve().parent.parent
if str(src_dir) not in sys.path:
    sys.path.insert(0, str(src_dir))

from mdcspc_enrich.engine import enrich
import pandas as pd

demo_dir = Path(__file__).resolve().parent
input_path = demo_dir / "demo_input.csv"
output_path = demo_dir / "demo_input_enriched.csv"

print(f"Loading: {input_path}")
df = pd.read_csv(input_path)
print(f"  {len(df)} rows, columns: {list(df.columns)}")

result = enrich(
    df=df,
    index_col="Month",
    value_col="Value",
    group_cols=["OrgCode", "MetricName"],
)

result.to_csv(output_path, index=False)
print(f"\nEnriched output written to: {output_path}")
print(f"  {len(result)} rows")
print(f"  Columns: {list(result.columns)}")

# Show a preview
print("\n--- Preview (first 5 rows, key SPC columns) ---")
preview_cols = [
    "Month", "OrgCode", "MetricName", "Value",
    "phase", "mean", "ucl", "lcl",
    "special_cause", "special_cause_label",
    "variation_status", "assurance_status",
]
existing_cols = [c for c in preview_cols if c in result.columns]
print(result[existing_cols].head(5).to_string(index=False))

# Show any special cause points
sc = result[result["special_cause"] == True]
if not sc.empty:
    print(f"\n--- Special cause points ({len(sc)}) ---")
    print(sc[existing_cols].to_string(index=False))
else:
    print("\n  No special cause points detected.")
