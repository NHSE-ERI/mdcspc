# mdcspc — Full Breakdown

## CLI Commands

**`mdcspc init-config --out <dir>`**
Copies packaged default config templates (metric_config.csv, spc_phase_config.csv, spc_target_config.csv) into target folder. `--force` overwrites.

**`mdcspc explain-config [--config-dir <dir>]`**
Shows where each config file will load from — config_dir override vs packaged default.

**`mdcspc wizard --input <csv> --out-config <dir> [--defaults]`**
Reads MetricName column from input CSV. For each metric, prompts (or uses defaults) for: direction, unit, decimal places, has_target, target_value, chart_mode, use_baseline, baseline_points. Writes metric_config.csv + spc_target_config.csv + spc_phase_config.csv.

**`mdcspc recalc-wizard --config-dir <dir> [--metric X] [--org Y]`**
Interactive. Prompts for: phase start date, annotation text, show on chart (y/N), annotation position (U/L). Appends row to spc_phase_config.csv.

**`mdcspc export-csv --input <csv> --out <dir> [--config-dir] [--chart-mode x_only|xmr] [--quiet] [--value-col] [--index-col] [--title-template] [--y-min] [--y-max] ...`**
Main export pipeline. Produces: summary CSV + PNG charts per series.

**`mdcspc export-sqlite --db <file> --query <sql> --out <dir> [same flags]`**
Same as export-csv but reads from SQLite query result.

---

## Export Pipeline Order (exporter.py)

1. **Load CSV** → pd.read_csv
2. **Auto-detect columns** (auto_detect.py) — scores each column for date-likeness, numeric-likeness, group-likeness
3. **Resolve index/value/group cols** — user overrides > auto-detection > fallback ("Series1" synthetic MetricName)
4. **Clean values** — pd.to_numeric coercion, reject non-numeric
5. **Parse dates** — ISO first, then dayfirst=True fallback, normalize to midnight
6. **Detect group cols** — OrgCode+MetricName > MetricName > OrgCode > synthetic
7. **Load configs** — metric_config, phase_config, target_config from config_dir
8. **Run `analyse_xmr_by_group()`** — groups by group_cols, calls `analyse_xmr()` per series
9. **Build directions_by_group** from metric_config Direction field
10. **Build targets_by_group** from spc_target_config (time-varying via EffectiveFrom)
11. **Run `summarise_xmr_by_group()`** — per-series summary with variation + assurance classification
12. **Write summary CSV**
13. **Generate charts** — one PNG per series, with control lines, coloured points, icons, target line, phase annotations

---

## SPC Engine (xmr.py)

### analyse_xmr() — Single Series Flow

1. **Prepare series** — sort by index, extract value col as float
2. **Low data check** — if n_points < min_points_for_spc (default 10), set all limits NaN, all rules False, attach `low_data_spc=True` warning
3. **Assign phases** — `_assign_phases()` uses searchsorted on phase_starts to label each point phase 1, 2, 3...
4. **Per phase:**
   - Compute baseline mask (mode "all" = every point, mode "first_n" = first N non-null)
   - Compute mean, sigma (MR-bar / 1.128), UCL (mean + 3σ), LCL (mean - 3σ)
   - Apply rules independently within phase
5. **Aggregate** — combine rule flags, assign `special_cause` + `special_cause_label` with priority: trend > shift > 2of3 > astronomical

### The 4 Rules

**1. Astronomical** (`_rule_astronomical`)
- Any point beyond ±3σ (outside UCL/LCL)
- Simplest rule. One point = flag.

**2. 2-of-3** (`_rule_2of3`)
- In any 3 consecutive points, if ≥2 are at or beyond ±2σ from mean AND on same side
- Both flagged points marked (not all 3)
- Includes points beyond 3σ in pattern

**3. Shift** (`_rule_shift`)
- Run of `shift_length` (default 6 in exporter, 8 in raw API) consecutive points ALL above OR ALL below mean
- Points exactly on mean break run
- NaN breaks run
- All points in qualifying run flagged

**4. Trend** (`_rule_trend`)
- Run of `trend_length` (default 6) consecutive points strictly increasing OR strictly decreasing
- Ties break trend
- NaN breaks trend
- All points in qualifying run flagged

### Priority (label assignment)
When multiple rules fire on same point: **trend > shift > 2of3 > astronomical**. First match wins label.

### Key Constants
- Wheeler constant for XmR sigma: MR-bar / **1.128**
- UCL/LCL: mean ± **3.0** × sigma
- 2-of-3 band: ± **2.0** × sigma
- Default min_points_for_spc: **10**
- Exporter uses shift_length=**6**, trend_length=**6** (not XmR API defaults of 8/6)

---

## Variation Classification (7 statuses)

Based on: is_special_cause + is_high (vs mean) + metric direction

| Direction | High SC | Low SC | No SC |
|-----------|---------|--------|-------|
| higher | IMPROVEMENT_HIGH | CONCERN_LOW | COMMON_CAUSE |
| lower | CONCERN_HIGH | IMPROVEMENT_LOW | COMMON_CAUSE |
| neutral | NEITHER_HIGH | NEITHER_LOW | COMMON_CAUSE |

---

## Assurance Classification (4 statuses)

Based on: where target sits relative to process limits (UCL/LCL) in latest phase

| Direction=higher | Condition | Result |
|-----------------|-----------|--------|
| | target ≤ LCL | PASSING |
| | target ≥ UCL | FAILING |
| | LCL < target < UCL | HIT_OR_MISS |

| Direction=lower | Condition | Result |
|-----------------|-----------|--------|
| | target ≥ UCL | PASSING |
| | target ≤ LCL | FAILING |
| | LCL < target < UCL | HIT_OR_MISS |

No target / neutral direction → NO_TARGET

---

## Config System

**metric_config.csv**: MetricName, DisplayName, Direction (higher/lower/neutral), HasTarget, TargetValue, Unit, DecimalPlaces

**spc_phase_config.csv**: OrgCode, MetricName, PhaseStart, Annotation, ShowOnChart, AnnotationPosition (U/L)

**spc_target_config.csv**: OrgCode, MetricName, EffectiveFrom, TargetValue — supports time-varying targets

**Resolution order**: explicit path > config_dir flag > DEFAULT_CONFIG_PATH (monkeypatched) > repo root config/ > packaged resources/config/

---

## Chart Generation

- MDC-style coloured points: grey (common cause), blue (improvement), orange (concern), purple (neutral SC)
- Trend points coloured by trend direction (up/down) + metric direction
- Black mean line, grey dashed UCL/LCL, red target line
- Phase boundaries as vertical lines
- Phase annotation text above UCL or below LCL
- Variation + Assurance icons overlaid top-right
- Percent metrics auto-scaled ×100 if values in [0, 1.2]
- Y-axis formatted with DecimalPlaces from config
