# Agent Guidelines

This file helps LLMs and AI coding assistants make effective changes to this repository.

## Architecture Overview

The project consists of three standalone analysis scripts that share a common `shared/` package:

```
find_rolling_outliers.py    →  shared/data.py
find_agnostic_outliers.py   →  shared/analysis.py
find_aligned_outliers.py    →  shared/reporting.py
```

Each script follows the same structure: `main()` → load data → analyse → report → CTAs → unmatched.

### Module Responsibilities

| Module | Owns | Does NOT own |
|--------|------|--------------|
| `shared/data.py` | All I/O (API, files, `opm`), caching, CLI arg registration, OCP version utilities | Analysis logic, business rules |
| `shared/analysis.py` | Pure analysis functions: tier collection, FBC coverage, date parsing/resolution, version matching | File I/O, report formatting |
| `shared/reporting.py` | Markdown output: tables, headers, FBC summaries, unmatched report | Data loading, analysis decisions |

Keep this separation. If a new function does I/O, it goes in `data.py`. If it computes/decides, it goes in `analysis.py`. If it prints output, it goes in `reporting.py`.

## Coding Conventions

- **Python 3.10+** — no f-string `=` debugging, no `match/case` (keep compatible with 3.10).
- **No type annotations** — the codebase doesn't use them; don't introduce them.
- **Pylint clean** — run `python -m pylint <file>` after changes. The codebase targets 10.00/10. `duplicate-code` across scripts is accepted.
- **Imports** — group as stdlib → third-party → `shared.*`. Keep alphabetical within groups.
- **Constants** — module-level, `UPPER_SNAKE_CASE`. Script-specific constants use a leading underscore (e.g. `_GA_DELAY`).
- **Docstrings** — every public function has a docstring. Use imperative mood. Reference parameter names with double backticks.
- **Comments** — only for non-obvious logic. Never narrate what code does.
- **Output format** — all scripts produce Markdown. Tables use `print_table()` from `reporting.py` which auto-pads columns. Don't use raw `|` formatting.

## Key Patterns

### Adding a New CLI Flag

1. Add the `parser.add_argument()` call to `add_common_cli_args()` in `shared/data.py`.
2. All three scripts automatically inherit it since they call `add_common_cli_args(parser)`.
3. Access via `args.<flag_name>` in each script's `main()`.

### Adding a New Lifecycle Tier Script

1. Copy the structure of an existing script (rolling is simplest).
2. Import from `shared/data.py` (CLI, data loading), `shared/analysis.py` (analysis), `shared/reporting.py` (output).
3. Implement tier-specific analysis in the new script file.
4. Follow the `main()` pattern: parse args → load data → resolve dates → filter OCP range → refresh FBC → analyse → report → CTAs → unmatched.

### Modifying OCP Version Filtering

OCP versions flow through a pipeline:
1. `get_in_service_ocp_versions()` → all non-EOL versions from API.
2. `filter_ocp_range()` → subset based on `--min-ocp` / `--max-ocp`.
3. The filtered set (`in_service`) is passed to all downstream functions.

The aligned script keeps a separate `all_ocp` (unfiltered) for its OCP phase lookup so alignment detection works across all versions, while coverage checks use the filtered set.

### Modifying Date Resolution

Date resolution lives in `resolve_product_dates()` and `_resolve_single_date()` in `shared/analysis.py`. Heuristics are applied in order:
1. OCP phase references ("End of OCP 4.16 full support").
2. OCP GA ± offset ("GA of 4.20 + 3 Months").
3. Same-product version references ("Release of 1.20").
4. Future version estimation via release cadence.

When adding new patterns, add them to `_resolve_single_date()` and follow the existing regex + lookup approach.

### Modifying Platform-Aligned Operator List

The authoritative list of platform-aligned operators lives in `ALIGNED_PACKAGES` at the top of `find_aligned_outliers.py`. This dict maps umbrella product names to lists of OLM package names. Update it when operators are added or removed from the aligned tier.

## Data Flow

```
Product Lifecycle API  ──→  product-lifecycle-data.json  ──→  products_data dict
                                                                    │
registry.redhat.io     ──→  redhat-operator-index-v4.XX.json ──→  fbc_catalogs dict
                                                                    │
                              ┌─────────────────────────────────────┘
                              ▼
                    collect_products_by_tier()  ──→  {pkg: {versions, product_name, ...}}
                              │
                              ▼
                    analyze_operators() / analyze_fbc_coverage() / _analyze_aligned()
                              │
                              ▼
                    results list  ──→  report + CTAs (Markdown to stdout)
```

## Common Pitfalls

- **`in_service` vs `all_ocp`**: In the aligned script, `all_ocp` is the full set of non-EOL versions (for phase lookup), while `in_service` is the CLI-filtered subset (for coverage checks). Don't mix them up.
- **`in_scope` field**: Alignment dicts in the aligned script have an `in_scope` boolean. Only in-scope alignments trigger issues and CTAs. This prevents out-of-range OCP versions from generating false positives.
- **FBC catalogs are large**: Each `redhat-operator-index-v4.XX.json` can be millions of lines. Never read them fully in analysis — they're parsed and indexed on load by `load_fbc_catalogs()`.
- **Date formats**: The API uses ISO 8601 timestamps (`2025-02-25T00:00:00.000Z`). Display dates are `YYYY-MM-DD`. Free-text dates can be anything — always go through `try_parse_date()`.
- **Product name matching**: The API product name may not match the OLM package name. `collect_products_by_tier()` uses multiple heuristics (name, acronym, `olm_operator_package`). Don't assume a 1:1 mapping.

## Testing Changes

There are no automated tests. After making changes:

1. Run pylint: `python -m pylint find_rolling_outliers.py find_agnostic_outliers.py find_aligned_outliers.py shared/data.py shared/analysis.py shared/reporting.py`
2. Run each script with `--no-refresh --resolve-dates` and verify the output is sensible.
3. Spot-check a few operators (quay-operator, nfd, secondary-scheduler-operator are good candidates).
4. Verify totals in the summary lines ("Total: N operator(s)").
