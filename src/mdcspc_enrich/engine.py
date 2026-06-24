"""
Core SPC enrichment engine.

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

from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple, Union

import numpy as np
import pandas as pd


# ---------------------------------------------------------------
# XmR helpers (self-contained, no dependency on mdcspc package)
# ---------------------------------------------------------------


def _assign_phases(
    index: pd.Index,
    phase_starts: Optional[Sequence[pd.Timestamp]],
) -> pd.Series:
    if not phase_starts:
        return pd.Series(1, index=index)

    starts = pd.DatetimeIndex(phase_starts).sort_values().unique()
    positions = starts.searchsorted(index, side="right")
    return pd.Series(1 + positions, index=index)


def _compute_limits(values: pd.Series) -> Tuple[float, float, float, float]:
    baseline = values.dropna()
    if len(baseline) < 2:
        return np.nan, np.nan, np.nan, np.nan

    mean = float(baseline.mean())
    mr = baseline.diff().abs().dropna()
    sigma = float(mr.mean() / 1.128) if len(mr) > 0 else 0.0
    ucl = mean + 3.0 * sigma
    lcl = mean - 3.0 * sigma
    return mean, sigma, ucl, lcl


def _rule_astronomical(values: pd.Series, ucl: float, lcl: float) -> pd.Series:
    if np.isnan(ucl) or np.isnan(lcl):
        return pd.Series(False, index=values.index)
    return (values > ucl) | (values < lcl)


def _rule_2of3(values: pd.Series, mean: float, sigma: float) -> pd.Series:
    if np.isnan(mean) or np.isnan(sigma) or sigma <= 0:
        return pd.Series(False, index=values.index)

    n = len(values)
    flag = pd.Series(False, index=values.index)
    dev = values - mean
    high_band = dev >= 2.0 * sigma
    low_band = dev <= -2.0 * sigma

    for i in range(2, n):
        window = values.index[i - 2 : i + 1]
        hb = high_band.iloc[i - 2 : i + 1]
        lb = low_band.iloc[i - 2 : i + 1]
        if hb.sum() >= 2:
            flag.loc[window[hb]] = True
        if lb.sum() >= 2:
            flag.loc[window[lb]] = True

    return flag.fillna(False)


def _rule_shift(values: pd.Series, mean: float, shift_length: int = 6) -> pd.Series:
    if np.isnan(mean) or shift_length <= 1:
        return pd.Series(False, index=values.index)

    n = len(values)
    flag = pd.Series(False, index=values.index)
    run_len = 0
    last_side = None

    for pos in range(n):
        x = values.iloc[pos]
        if np.isnan(x) or x == mean:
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
                flag.iloc[j] = True

    return flag.fillna(False)


def _rule_trend(values: pd.Series, trend_length: int = 6) -> pd.Series:
    if trend_length <= 1:
        return pd.Series(False, index=values.index)

    n = len(values)
    flag = pd.Series(False, index=values.index)
    if n == 0:
        return flag

    up_run = 1
    down_run = 1
    prev = values.iloc[0]

    for pos in range(1, n):
        x = values.iloc[pos]
        if np.isnan(x) or np.isnan(prev):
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
                flag.iloc[j] = True
        if down_run >= trend_length:
            for j in range(pos - down_run + 1, pos + 1):
                flag.iloc[j] = True

        prev = x

    return flag.fillna(False)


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
    if np.isnan(target) or np.isnan(ucl) or np.isnan(lcl):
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
    df: pd.DataFrame,
    index_col: str = "Month",
    value_col: str = "Value",
    group_cols: Optional[List[str]] = None,
    direction_col: str = "Direction",
    target_col: str = "TargetValue",
    phase_start_col: str = "PhaseStart",
    min_points: int = 10,
    shift_length: int = 6,
    trend_length: int = 6,
) -> pd.DataFrame:
    """
    Enrich a flat DataFrame with SPC calculations.

    Returns the original DataFrame with added columns:
        phase, mean, sigma, ucl, lcl,
        rule_trend, rule_shift, rule_2of3, rule_astronomical,
        special_cause, special_cause_label,
        variation_status, assurance_status
    """
    df = df.copy()

    # Parse index as dates
    df[index_col] = pd.to_datetime(df[index_col], dayfirst=True, errors="coerce")
    df[value_col] = pd.to_numeric(df[value_col], errors="coerce")

    # Auto-detect group columns if not provided
    if group_cols is None:
        candidates = ["MetricName", "OrgCode"]
        group_cols = [c for c in candidates if c in df.columns]
        if not group_cols:
            df["_series"] = "Series1"
            group_cols = ["_series"]

    # Output columns
    for col in ("phase", "mean", "sigma", "ucl", "lcl"):
        df[col] = np.nan
    for col in ("rule_trend", "rule_shift", "rule_2of3", "rule_astronomical", "special_cause"):
        df[col] = False
    for col in ("special_cause_label", "variation_status", "assurance_status"):
        df[col] = ""

    # Process each group
    grouped = df.groupby(group_cols, dropna=False)

    for key, idx in grouped.groups.items():
        group_df = df.loc[idx].sort_values(index_col).copy()
        values = group_df[value_col]
        n_points = int(values.notna().sum())

        # Direction for this series (take first non-null)
        direction = "higher"
        if direction_col in group_df.columns:
            dir_vals = group_df[direction_col].dropna()
            if not dir_vals.empty:
                direction = str(dir_vals.iloc[0]).strip().lower()

        # Target for this series
        target_value = np.nan
        if target_col in group_df.columns:
            tgt_vals = pd.to_numeric(group_df[target_col], errors="coerce").dropna()
            if not tgt_vals.empty:
                target_value = float(tgt_vals.iloc[-1])

        # Phase starts
        phase_starts = None
        if phase_start_col in group_df.columns:
            ps = pd.to_datetime(group_df[phase_start_col], errors="coerce").dropna().unique()
            if len(ps) > 0:
                phase_starts = sorted(ps)

        # Assign phases
        sorted_idx = group_df.index
        date_index = group_df.set_index(index_col).index
        phases = _assign_phases(date_index, phase_starts)

        df.loc[sorted_idx, "phase"] = phases.values

        if n_points < min_points:
            df.loc[sorted_idx, "special_cause"] = False
            df.loc[sorted_idx, "special_cause_label"] = ""
            continue

        # Per-phase limits and rules
        rule_flags = {
            "trend": pd.Series(False, index=sorted_idx),
            "shift": pd.Series(False, index=sorted_idx),
            "2of3": pd.Series(False, index=sorted_idx),
            "astronomical": pd.Series(False, index=sorted_idx),
        }

        for phase_val in sorted(phases.unique()):
            phase_mask_date = phases == phase_val
            phase_positions = sorted_idx[phase_mask_date.values]
            phase_values = df.loc[phase_positions, value_col]

            mean, sigma, ucl, lcl = _compute_limits(phase_values)

            df.loc[phase_positions, "mean"] = mean
            df.loc[phase_positions, "sigma"] = sigma
            df.loc[phase_positions, "ucl"] = ucl
            df.loc[phase_positions, "lcl"] = lcl

            if np.isnan(mean) or np.isnan(sigma) or sigma <= 0:
                continue

            rule_flags["astronomical"].loc[phase_positions] = _rule_astronomical(phase_values, ucl, lcl)
            rule_flags["2of3"].loc[phase_positions] = _rule_2of3(phase_values, mean, sigma)
            rule_flags["shift"].loc[phase_positions] = _rule_shift(phase_values, mean, shift_length)
            rule_flags["trend"].loc[phase_positions] = _rule_trend(phase_values, trend_length)

        # Write rule columns
        for rule_name, flags in rule_flags.items():
            df.loc[sorted_idx, f"rule_{rule_name}"] = flags.values

        # Aggregate special cause (priority: trend > shift > 2of3 > astronomical)
        priority = ["trend", "shift", "2of3", "astronomical"]
        for pos in sorted_idx:
            label = ""
            for rule_name in priority:
                if rule_flags[rule_name].get(pos, False):
                    label = rule_name
                    break
            df.loc[pos, "special_cause"] = bool(label)
            df.loc[pos, "special_cause_label"] = label

        # Variation + assurance for each point
        for pos in sorted_idx:
            val = df.loc[pos, value_col]
            mean_val = df.loc[pos, "mean"]
            sc = bool(df.loc[pos, "special_cause"])

            if pd.notna(val) and pd.notna(mean_val):
                is_high = val > mean_val
                df.loc[pos, "variation_status"] = _classify_variation(sc, is_high, direction)
            else:
                df.loc[pos, "variation_status"] = "common_cause"

            ucl_val = df.loc[pos, "ucl"]
            lcl_val = df.loc[pos, "lcl"]
            df.loc[pos, "assurance_status"] = _classify_assurance(
                target_value, ucl_val, lcl_val, direction
            )

    # Clean up synthetic column
    if "_series" in df.columns:
        df = df.drop(columns=["_series"])

    return df
