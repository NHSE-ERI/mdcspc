"""
Core SPC enrichment engine (Polars backend).

Input: flat CSV with data + inline config columns.
Output: same rows enriched with SPC columns (mean, sigma, UCL, LCL, phase, rule flags, etc.)

Required columns:
    - Index column (date/time)
    - Value column (numeric)
    - Group column(s) (e.g. MetricName, OrgCode)

Optional inline config columns (per-row, typically constant within a series):
    - Direction: "higher" | "lower" | "neutral"
    - HasTarget: "yes" | "no"
    - TargetValue: numeric
    - Unit: "percent" | "rate" | "count" | "time" | "other"
    - DecimalPlaces: integer
    - PhaseStart: date (marks start of a new phase for that series)
"""

from __future__ import annotations

from typing import List, Optional, Sequence, Tuple

import polars as pl


# ---------------------------------------------------------------
# XmR helpers
# ---------------------------------------------------------------


def _assign_phases(
    dates: pl.Series,
    phase_starts: Optional[Sequence],
) -> pl.Series:
    if not phase_starts:
        return pl.Series("phase", [1] * len(dates), dtype=pl.Int64)

    starts = sorted(set(phase_starts))
    phases = []
    for d in dates:
        if d is None:
            phases.append(1)
            continue
        count = sum(1 for s in starts if d >= s)
        phases.append(1 + count)
    return pl.Series("phase", phases, dtype=pl.Int64)


def _compute_limits(values: list[float]) -> Tuple[float, float, float, float]:
    clean = [v for v in values if v is not None]
    if len(clean) < 2:
        return float("nan"), float("nan"), float("nan"), float("nan")

    mean = sum(clean) / len(clean)
    diffs = [abs(clean[i] - clean[i - 1]) for i in range(1, len(clean))]
    mr_mean = sum(diffs) / len(diffs) if diffs else 0.0
    sigma = mr_mean / 1.128
    ucl = mean + 3.0 * sigma
    lcl = mean - 3.0 * sigma
    return mean, sigma, ucl, lcl


def _rule_astronomical(values: list[float], ucl: float, lcl: float) -> list[bool]:
    if ucl != ucl or lcl != lcl:  # NaN check
        return [False] * len(values)
    return [(v is not None and (v > ucl or v < lcl)) for v in values]


def _rule_2of3(values: list[float], mean: float, sigma: float) -> list[bool]:
    if mean != mean or sigma != sigma or sigma <= 0:
        return [False] * len(values)

    n = len(values)
    flag = [False] * n

    for i in range(2, n):
        window_vals = values[i - 2 : i + 1]
        high_count = sum(
            1 for v in window_vals if v is not None and (v - mean) >= 2.0 * sigma
        )
        low_count = sum(
            1 for v in window_vals if v is not None and (v - mean) <= -2.0 * sigma
        )
        if high_count >= 2:
            for j in range(i - 2, i + 1):
                if values[j] is not None and (values[j] - mean) >= 2.0 * sigma:
                    flag[j] = True
        if low_count >= 2:
            for j in range(i - 2, i + 1):
                if values[j] is not None and (values[j] - mean) <= -2.0 * sigma:
                    flag[j] = True

    return flag


def _rule_shift(values: list[float], mean: float, shift_length: int = 6) -> list[bool]:
    if mean != mean or shift_length <= 1:
        return [False] * len(values)

    n = len(values)
    flag = [False] * n
    run_len = 0
    last_side = None

    for pos in range(n):
        x = values[pos]
        if x is None or x != x or x == mean:
            run_len = 0
            last_side = None
            continue

        side = "above" if x > mean else "below"
        if side == last_side:
            run_len += 1
        else:
            run_len = 1
            last_side = side

        if run_len >= shift_length:
            for j in range(pos - run_len + 1, pos + 1):
                flag[j] = True

    return flag


def _rule_trend(values: list[float], trend_length: int = 6) -> list[bool]:
    if trend_length <= 1:
        return [False] * len(values)

    n = len(values)
    flag = [False] * n
    if n == 0:
        return flag

    up_run = 1
    down_run = 1
    prev = values[0]

    for pos in range(1, n):
        x = values[pos]
        if x is None or x != x or prev is None or prev != prev:
            up_run = 1
            down_run = 1
            prev = x
            continue

        if x > prev:
            up_run += 1
            down_run = 1
        elif x < prev:
            down_run += 1
            up_run = 1
        else:
            up_run = 1
            down_run = 1

        if up_run >= trend_length:
            for j in range(pos - up_run + 1, pos + 1):
                flag[j] = True
        if down_run >= trend_length:
            for j in range(pos - down_run + 1, pos + 1):
                flag[j] = True

        prev = x

    return flag


# ---------------------------------------------------------------
# Variation / assurance classification
# ---------------------------------------------------------------


def _classify_variation(
    is_special_cause: bool,
    is_high: bool,
    direction: str,
) -> str:
    if not is_special_cause:
        return "common_cause"

    if direction == "higher":
        return "improvement_high" if is_high else "concern_low"
    elif direction == "lower":
        return "concern_high" if is_high else "improvement_low"
    else:
        return "neither_high" if is_high else "neither_low"


def _classify_assurance(
    target: float,
    ucl: float,
    lcl: float,
    direction: str,
) -> str:
    if target != target or ucl != ucl or lcl != lcl:
        return ""

    if direction == "higher":
        if target <= lcl:
            return "pass"
        elif target >= ucl:
            return "fail"
        else:
            return "hit_or_miss"
    elif direction == "lower":
        if target >= ucl:
            return "pass"
        elif target <= lcl:
            return "fail"
        else:
            return "hit_or_miss"
    return ""


# ---------------------------------------------------------------
# Main enrichment function
# ---------------------------------------------------------------


def enrich(
    df: pl.DataFrame,
    index_col: str = "Month",
    value_col: str = "Value",
    group_cols: Optional[List[str]] = None,
    direction_col: str = "Direction",
    target_col: str = "TargetValue",
    phase_start_col: str = "PhaseStart",
    min_points: int = 10,
    shift_length: int = 6,
    trend_length: int = 6,
) -> pl.DataFrame:
    """
    Enrich a flat DataFrame with SPC calculations.

    Returns the original DataFrame with added columns:
        phase, mean, sigma, ucl, lcl,
        rule_trend, rule_shift, rule_2of3, rule_astronomical,
        special_cause, special_cause_label,
        variation_status, assurance_status
    """
    # Parse index as dates
    if df.schema[index_col] == pl.Utf8:
        df = df.with_columns(
            pl.col(index_col).str.to_date(format=None, strict=False).alias(index_col)
        )
    elif df.schema[index_col] != pl.Date and df.schema[index_col] != pl.Datetime:
        df = df.with_columns(pl.col(index_col).cast(pl.Date, strict=False))

    # Ensure value col is numeric
    if df.schema[value_col] == pl.Utf8:
        df = df.with_columns(pl.col(value_col).cast(pl.Float64, strict=False))

    # Auto-detect group columns
    if group_cols is None:
        candidates = ["MetricName", "OrgCode"]
        group_cols = [c for c in candidates if c in df.columns]
        if not group_cols:
            df = df.with_columns(pl.lit("Series1").alias("_series"))
            group_cols = ["_series"]

    # Add row index for reassembly
    df = df.with_row_index("_row_idx")

    # Prepare output arrays (one entry per row)
    n_rows = len(df)
    out_phase = [None] * n_rows
    out_mean = [None] * n_rows
    out_sigma = [None] * n_rows
    out_ucl = [None] * n_rows
    out_lcl = [None] * n_rows
    out_rule_trend = [False] * n_rows
    out_rule_shift = [False] * n_rows
    out_rule_2of3 = [False] * n_rows
    out_rule_astronomical = [False] * n_rows
    out_special_cause = [False] * n_rows
    out_special_cause_label = [""] * n_rows
    out_variation_status = [""] * n_rows
    out_assurance_status = [""] * n_rows

    # Process each group
    for group_key, group_df in df.group_by(group_cols):
        # Sort by date within group
        group_df = group_df.sort(index_col)
        row_indices = group_df["_row_idx"].to_list()
        values = group_df[value_col].to_list()
        dates = group_df[index_col].to_list()
        n_points = sum(1 for v in values if v is not None)

        # Direction
        direction = "higher"
        if direction_col in group_df.columns:
            dir_vals = [
                v for v in group_df[direction_col].to_list() if v is not None
            ]
            if dir_vals:
                direction = str(dir_vals[0]).strip().lower()

        # Target
        target_value = float("nan")
        if target_col in group_df.columns:
            tgt_series = group_df[target_col]
            if tgt_series.dtype == pl.Utf8:
                tgt_series = tgt_series.cast(pl.Float64, strict=False)
            tgt_vals = [v for v in tgt_series.to_list() if v is not None]
            if tgt_vals:
                target_value = float(tgt_vals[-1])

        # Phase starts
        phase_starts = None
        if phase_start_col in group_df.columns:
            ps_series = group_df[phase_start_col]
            if ps_series.dtype == pl.Utf8:
                ps_series = ps_series.str.to_date(format=None, strict=False)
            ps_vals = [v for v in ps_series.to_list() if v is not None]
            if ps_vals:
                phase_starts = sorted(set(ps_vals))

        # Assign phases
        phases = _assign_phases(
            pl.Series("dates", dates), phase_starts
        ).to_list()

        for i, ri in enumerate(row_indices):
            out_phase[ri] = phases[i]

        if n_points < min_points:
            for ri in row_indices:
                out_special_cause[ri] = False
                out_special_cause_label[ri] = ""
            continue

        # Per-phase limits and rules
        unique_phases = sorted(set(phases))
        local_trend = [False] * len(row_indices)
        local_shift = [False] * len(row_indices)
        local_2of3 = [False] * len(row_indices)
        local_astro = [False] * len(row_indices)

        for phase_val in unique_phases:
            phase_positions = [i for i, p in enumerate(phases) if p == phase_val]
            phase_values = [values[i] for i in phase_positions]

            mean, sigma, ucl, lcl = _compute_limits(phase_values)

            for i in phase_positions:
                ri = row_indices[i]
                out_mean[ri] = mean
                out_sigma[ri] = sigma
                out_ucl[ri] = ucl
                out_lcl[ri] = lcl

            if mean != mean or sigma != sigma or sigma <= 0:
                continue

            astro = _rule_astronomical(phase_values, ucl, lcl)
            r2of3 = _rule_2of3(phase_values, mean, sigma)
            shift = _rule_shift(phase_values, mean, shift_length)
            trend = _rule_trend(phase_values, trend_length)

            for idx_in_phase, i in enumerate(phase_positions):
                local_astro[i] = astro[idx_in_phase]
                local_2of3[i] = r2of3[idx_in_phase]
                local_shift[i] = shift[idx_in_phase]
                local_trend[i] = trend[idx_in_phase]

        # Write rule flags and classify
        priority = ["trend", "shift", "2of3", "astronomical"]

        for i, ri in enumerate(row_indices):
            out_rule_trend[ri] = local_trend[i]
            out_rule_shift[ri] = local_shift[i]
            out_rule_2of3[ri] = local_2of3[i]
            out_rule_astronomical[ri] = local_astro[i]

            # Special cause label (priority order)
            label = ""
            if local_trend[i]:
                label = "trend"
            elif local_shift[i]:
                label = "shift"
            elif local_2of3[i]:
                label = "2of3"
            elif local_astro[i]:
                label = "astronomical"

            out_special_cause[ri] = bool(label)
            out_special_cause_label[ri] = label

            # Variation
            val = values[i]
            mean_val = out_mean[ri]
            if val is not None and mean_val is not None and mean_val == mean_val:
                is_high = val > mean_val
                out_variation_status[ri] = _classify_variation(
                    bool(label), is_high, direction
                )
            else:
                out_variation_status[ri] = "common_cause"

            # Assurance
            ucl_val = out_ucl[ri]
            lcl_val = out_lcl[ri]
            if ucl_val is not None and lcl_val is not None:
                out_assurance_status[ri] = _classify_assurance(
                    target_value, ucl_val, lcl_val, direction
                )

    # Build result DataFrame
    result = df.with_columns(
        pl.Series("phase", out_phase, dtype=pl.Int64),
        pl.Series("mean", out_mean, dtype=pl.Float64),
        pl.Series("sigma", out_sigma, dtype=pl.Float64),
        pl.Series("ucl", out_ucl, dtype=pl.Float64),
        pl.Series("lcl", out_lcl, dtype=pl.Float64),
        pl.Series("rule_trend", out_rule_trend, dtype=pl.Boolean),
        pl.Series("rule_shift", out_rule_shift, dtype=pl.Boolean),
        pl.Series("rule_2of3", out_rule_2of3, dtype=pl.Boolean),
        pl.Series("rule_astronomical", out_rule_astronomical, dtype=pl.Boolean),
        pl.Series("special_cause", out_special_cause, dtype=pl.Boolean),
        pl.Series("special_cause_label", out_special_cause_label, dtype=pl.Utf8),
        pl.Series("variation_status", out_variation_status, dtype=pl.Utf8),
        pl.Series("assurance_status", out_assurance_status, dtype=pl.Utf8),
    )

    # Drop helper columns
    drop_cols = ["_row_idx"]
    if "_series" in result.columns:
        drop_cols.append("_series")
    result = result.drop(drop_cols)

    return result
