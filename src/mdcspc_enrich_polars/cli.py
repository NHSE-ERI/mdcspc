"""
CLI for mdcspc-enrich-polars.

Usage:
    python -m mdcspc_enrich_polars input.csv
    python -m mdcspc_enrich_polars input.csv --output enriched.csv
    python -m mdcspc_enrich_polars input.csv --index-col Date --value-col Count
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

import polars as pl

from .engine import enrich


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        prog="mdcspc-enrich-polars",
        description="Enrich a flat CSV with SPC calculations (UCL, LCL, mean, rules, variation, assurance). Polars backend.",
    )
    parser.add_argument("input", help="Path to input CSV (data + inline config columns)")
    parser.add_argument("--output", "-o", default=None, help="Output CSV path (default: <input>_enriched.csv)")
    parser.add_argument("--index-col", default="Month", help="Date/index column name (default: Month)")
    parser.add_argument("--value-col", default="Value", help="Value column name (default: Value)")
    parser.add_argument("--group-cols", default=None, help="Comma-separated group column names (default: auto-detect)")
    parser.add_argument("--shift-length", type=int, default=6, help="Shift rule run length (default: 6)")
    parser.add_argument("--trend-length", type=int, default=6, help="Trend rule run length (default: 6)")
    parser.add_argument("--min-points", type=int, default=10, help="Minimum points for SPC (default: 10)")

    args = parser.parse_args(argv)

    input_path = Path(args.input)
    if not input_path.exists():
        print(f"ERROR: Input file not found: {input_path}", file=sys.stderr)
        return 1

    if args.output:
        output_path = Path(args.output)
    else:
        output_path = input_path.parent / f"{input_path.stem}_enriched.csv"

    group_cols = None
    if args.group_cols:
        group_cols = [c.strip() for c in args.group_cols.split(",")]

    df = pl.read_csv(input_path, try_parse_dates=True)

    result = enrich(
        df=df,
        index_col=args.index_col,
        value_col=args.value_col,
        group_cols=group_cols,
        shift_length=args.shift_length,
        trend_length=args.trend_length,
        min_points=args.min_points,
    )

    result.write_csv(output_path)
    print(f"[OK] Enriched SPC data written to: {output_path}")
    print(f"     {len(result)} rows, columns: {result.columns}")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
