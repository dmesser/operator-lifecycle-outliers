# Operator Lifecycle Outliers

Detect Red Hat OpenShift operators whose support lifecycle data or FBC (File-Based Catalog) presence does not comply with the rules of their assigned lifecycle tier.

Three scripts cover the three operator lifecycle tiers:

| Script | Tier | Key Rule |
|--------|------|----------|
| `find_rolling_outliers.py` | Rolling Stream | The **latest** version must be supported on every non-EOL OCP release. |
| `find_agnostic_outliers.py` | Platform-Agnostic | **At least one** supported version line must cover each non-EOL OCP release. |
| `find_aligned_outliers.py` | Platform-Aligned | Each non-EOL OCP release must have an operator version whose **support phases align** with that OCP release's phases. |

Each script produces a Markdown report with per-operator details and actionable call-to-actions (CTAs) that tell operator teams exactly what to fix.

## Prerequisites

- **Python 3.10+**
- **`opm`** — the [Operator Package Manager](https://github.com/operator-framework/operator-registry/releases) CLI, used to render FBC catalogs from the Red Hat operator index. If not on `$PATH`, pass `--opm-path`.
- **Network access** to `registry.redhat.io` (for FBC rendering) and `access.redhat.com` (for lifecycle API data).

## Setup

```bash
python -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

## Usage

All three scripts share the same CLI interface:

```
python find_rolling_outliers.py [OPTIONS]
python find_agnostic_outliers.py [OPTIONS]
python find_aligned_outliers.py [OPTIONS]
```

### Common Options

| Flag | Description |
|------|-------------|
| `--resolve-dates` | Resolve free-text phase dates (e.g. "GA of 4.20 + 3 Months") to concrete ISO dates using lifecycle API data and heuristics. |
| `--no-refresh` | Skip refreshing FBC catalogs and API data even when stale (older than 24 hours). |
| `--opm-path PATH` | Path to the `opm` binary. Auto-detected from `$PATH` if not set. |
| `--parallel N`, `-j N` | Number of parallel `opm render` jobs (default: 3). |
| `--min-ocp VER` | Minimum OCP version to check coverage for (default: `4.14` as tier definition went live on 4.14 GA). |
| `--max-ocp VER` | Maximum OCP version to check coverage for (default: latest supported release). |

### Example

```bash
# Full analysis with date resolution, only checking OCP 4.16–4.20
python find_aligned_outliers.py --resolve-dates --min-ocp 4.16 --max-ocp 4.20

# Quick re-run using cached data
python find_rolling_outliers.py --no-refresh --resolve-dates > rolling-report.md
```

## Data Sources

### Red Hat Product Lifecycle API

All product lifecycle data comes from the [Red Hat Product Life Cycles API](https://access.redhat.com/product-life-cycles/api/v1/products). The full response is paginated and fetched with automatic retry (exponential backoff on HTTP 429/5xx). It provides:

- **Product entries** — each entry has a `name`, a `package` field (the OLM package name), and a list of `versions`.
- **Version entries** — each version has a `name` (e.g. "1.5", "3.16"), a `tier` (e.g. "Rolling", "Agnostic", "Aligned"), an `openshift_compatibility` string (comma-separated OCP versions), a `type` ("Full support", "Maintenance", "End of life", etc.), optional `release_cadence`, and a list of `phases`.
- **Phase entries** — each phase has a `name` (e.g. "Full support", "Maintenance support", "Extended update support", "Extended update support Term 2", "Extended update support Term 3"), plus `start_date` / `end_date` fields. Dates may be ISO 8601 timestamps (`2025-02-25T00:00:00.000Z`) or free-text references (`"GA of 4.20 + 3 Months"`).
- **OpenShift Container Platform** is itself a product in the API. Its version entries and phase dates are used to determine which OCP releases are in service and what their lifecycle milestones are.

API responses are cached locally in `product-lifecycle-data.json` and automatically refreshed every 24 hours (unless `--no-refresh` is passed). The cache uses atomic file replacement to avoid corruption.

### OLM File-Based Catalogs (FBC)

FBC catalog exports for each in-service OCP release are stored as `redhat-operator-index-v4.XX.json`. These are rendered from `registry.redhat.io/redhat/redhat-operator-index:v4.XX` using `opm render --migrate`. Note that this can take some time, depending on your internet bandwidth and CPU (up to 15 minutes).

FBC catalogs contain the ground truth of what operators, channels, and bundles are **actually available** in a given OCP release's operator catalog. Each loaded catalog is indexed into a structure of `{package_name: {channels: {channel_name: [bundle_names]}, default_channel: str}}`.

FBC data is used as a second, independent verification layer — the lifecycle API may declare that an operator supports OCP 4.18, but if the operator's bundles aren't actually present in the 4.18 FBC catalog, that's a gap. Catalogs older than 24 hours are re-rendered automatically in parallel using `opm` (unless `--no-refresh`).

## How Coverage Is Determined

Coverage analysis has two independent dimensions: **lifecycle coverage** (declared support via API metadata) and **FBC coverage** (actual presence in OCP catalogs). Both must pass for an operator to be considered fully compliant.

### Step 1: Determine Which OCP Versions to Check

1. The product named "OpenShift Container Platform" is located in the API data.
2. All version entries whose `type` is NOT `"End of life"` are collected — these are the **in-service** OCP versions.
3. The `--min-ocp` / `--max-ocp` CLI flags further narrow this to the **target range**. The default range is 4.14 through the latest in-service release.
4. Only OCP versions in the target range generate coverage failures. Versions outside the range are ignored entirely for violation/CTA purposes.

### Step 2: Identify Operators by Tier

For each product in the API data:

1. Check if the product's `package` field matches any package present in the loaded FBC catalogs. Products without FBC presence are skipped (but listed in the "Unmatched" report at the end).
2. Filter the product's versions to those whose `tier` field matches the script's tier (`"Rolling"`, `"Agnostic"`, or `"Aligned"`).
3. For each matching version, determine if it is **currently supported** (see below).
4. Parse the `openshift_compatibility` string into a set of OCP version strings.
5. Compute the furthest-out support end date across all phases.

#### How "Currently Supported" Is Determined

A version is considered currently supported if **any** of these phases has an end date that is still in the future:

- Full support
- Maintenance support
- Extended update support (EUS Term 1)
- Extended update support Term 2
- Extended update support Term 3

If the end date is a free-text string that cannot be parsed as a date (e.g. `"Release of 1.9"`), the version is optimistically treated as still supported — the assumption being that an unresolved future date means support hasn't ended yet. Using `--resolve-dates` converts most of these to concrete dates for more precise evaluation but it's not perfect. Unresolved dates are printed on stdout.

### Step 3: Lifecycle Coverage Check

The lifecycle coverage check answers: **"According to the API metadata, does this operator claim to support every in-service OCP release?"**

For each operator, the scripts look at the `openshift_compatibility` field of its currently supported version(s). This is a comma-separated list of OCP versions (e.g. `"4.14, 4.16, 4.17, 4.18"`).

- **Rolling stream:** Only the single latest supported version is considered. The set of OCP versions it declares in `openshift_compatibility` is compared against the full target range. Any OCP version in the target range but not in the compatibility list is a **lifecycle gap** (`lc_missing`).
- **Platform-agnostic:** All currently supported versions are considered. Their `openshift_compatibility` sets are unioned. If the union doesn't cover every OCP version in the target range, the missing ones are lifecycle gaps.
- **Platform-aligned:** Lifecycle coverage is checked differently — see the dedicated section below.

### Step 4: FBC Coverage Check

The FBC coverage check answers: **"Is this operator's bundle actually present in each OCP release's FBC catalog?"**

For each currently supported version of the operator, the analysis:

1. **Matches the lifecycle version to an FBC channel.** The lifecycle version string (e.g. `"1.5"` or `"3.16"`) is matched to a channel in the FBC catalog using a heuristic cascade:
   - **Exact channel name patterns:** tries `stable-v1.5`, `stable-1.5`, `v1.5`, `v1.5.x`, `1.5.x`, `1.5`, and `stable-1.5-cluster-scoped`.
   - **Suffix matching:** checks if any channel name ends with `-v1.5`, `-1.5`, `-1.5.x`, etc.
   - **Fallback to generic channels:** searches the default channel, `stable`, and `fast` channels for bundles whose parsed semver version has a matching major.minor.
   - If no channel matches, the version is treated as absent from that catalog.

2. **Identifies the latest bundle.** Within the matched channel across all OCP catalogs, the globally latest bundle is determined by parsing the semver version embedded in the bundle name (e.g. `quay-operator.v3.16.2` → `3.16.2`). The `packaging.version.Version` class is used for comparison to follow [semver](https://semver.org) ordering rules.

3. **Classifies each OCP catalog.** For each OCP version in the target range:
   - **`latest`** — the catalog contains the matched channel AND the globally latest bundle. This counts as **present** (covered).
   - **`outdated`** — the catalog has the channel and some bundles, but not the globally latest bundle. In **strict mode** (rolling stream), this counts as **absent**. In **non-strict mode** (platform-agnostic), this counts as **present** — because the agnostic tier only requires *some* bundle, not the latest. The missing bundle is still reported in the script.
   - **`no_channel`** — the catalog has the package but no matching channel. Absent.
   - **`no_package`** — the package doesn't exist in that catalog at all. Absent.
   - **`no_catalog`** — the FBC catalog file for that OCP version is missing entirely. Absent.

4. **Computes combined FBC coverage.** Across all supported versions, the union of covered OCP versions is computed. Any OCP version in the target range that isn't covered by any version's FBC presence is a **FBC gap** (`combined_missing`).

### Step 5: Determine Overall Compliance

An operator is flagged as having **gaps** if either:
- It has **lifecycle gaps** (OCP versions not covered by `openshift_compatibility`), OR
- It has **FBC gaps** (OCP versions where the expected bundles are missing from the catalog).

## Tier-Specific Analysis Details

### Rolling Stream (`find_rolling_outliers.py`)

The rolling stream tier is the simplest: the operator must have a single latest version that covers everything.

**Classification:**
- Operators with exactly one currently supported version are **single-version** rolling operators.
- Operators with multiple currently supported versions are **multi-version** rolling operators (they should ideally sunset older lines).

**Lifecycle check:** The latest (or only) supported version's `openshift_compatibility` must include every OCP version in the target range.

**FBC check (strict mode):** The exact latest bundle (across all catalogs) must be present in each OCP catalog. If a catalog has an older bundle but not the latest, it's flagged — the rolling model demands the newest bundle everywhere.

**CTAs tell the operator team:**
- Which OCP versions need to be added to `openshift_compatibility` in the lifecycle API data.
- Which FBC catalogs need the operator's channel and/or latest bundle pushed to them.
- For multi-version operators: which older versions to sunset and how to consolidate to a single latest version covering all OCP releases.

### Platform-Agnostic (`find_agnostic_outliers.py`)

The platform-agnostic tier allows multiple concurrent version lines but still requires full OCP coverage.

**Lifecycle check:** The union of `openshift_compatibility` across all currently supported versions must cover every OCP version in the target range. It's acceptable for different OCP versions to be covered by different operator versions.

**FBC check (non-strict mode):** For each supported version, if a matching channel with *any* bundle exists in an OCP catalog, that catalog counts as covered — even if the bundle isn't the globally latest. This is because the agnostic tier doesn't require the latest patch everywhere, only that a supported version line is present.

**Call-to-Action optimisation:** When recommending how to fill coverage gaps, the script:
1. Identifies which OCP versions are uncovered.
2. For each uncovered OCP version, finds the **oldest** currently supported operator version whose support end date outlives the OCP version's effective end date (considering all EUS terms).
3. Prefers extending older operator versions to older OCP releases — because it's generally harder for operator teams to backport newer operator versions (which may rely on newer Kubernetes APIs) to older OCP releases.
4. Avoids redundant recommendations — if version 1.3 already covers OCP 4.12, it won't also recommend pushing 1.4 and 1.5 there.

**Per-version lifecycle and FBC detail tables** show each supported version's OCP compatibility list, its FBC channel, head bundle, and which OCP catalogs it's present/missing in.

### Platform-Aligned (`find_aligned_outliers.py`)

The platform-aligned tier has the most complex analysis. Each OCP release needs a version whose support phases align in time with that OCP release's phases.

**Authoritative operator list:** Unlike the other scripts which discover operators purely from API data, the aligned script uses a hardcoded allow-list (`ALIGNED_PACKAGES`) sourced from the official OpenShift operator lifecycle page. Only operators in this list are analysed.

**Phase alignment check:**

For each currently supported version of an operator:

1. **Build OCP phase lookup.** For every non-EOL OCP version, extract the start and end dates for each of the five alignment phases: Full support, Maintenance support, Extended update support (Term 1), Extended update support Term 2, and Extended update support Term 3.

2. **Build operator phase lookup.** For each operator version, extract the same five phases from the lifecycle API data.

3. **Score alignment against each OCP version.** For every OCP version, compare the operator's phases against OCP's phases using phase-specific rules:
   - **Full support (GA start):** The operator's GA start date must be within **~2 months** (62 days) of the OCP GA start date. The operator can be up to ~4 months earlier or up to ~2 months later.
   - **Maintenance start:** The operator's maintenance start date must be within **~3 months** (92 days) of the OCP maintenance start date. The operator can be up to ~6 months earlier or up to ~3 months later.
   - **EUS end dates (Term 1, 2, 3):** The operator's EUS end date must **exactly match** the OCP release's EUS end date. `N/A` on either side is accepted (the phase may not apply).
   - Only phases that have active (non-N/A) dates on the OCP side are checked.

4. **Pick the best-matching OCP version.** The OCP version with the highest number of matching phases (and fewest mismatches as tiebreaker) is selected as the operator version's "aligned" OCP version.

5. **Verify `openshift_compatibility`.** The aligned OCP version must appear in the operator version's `openshift_compatibility` list. If it doesn't, that's a compatibility gap.

6. **Compute coverage.** The set of OCP versions that have at least one aligned operator version (even with minor phase mismatches) forms the "covered" set. OCP versions in the target range without any alignment are "uncovered."

**Scope filtering:** Only alignments to OCP versions within the `--min-ocp` / `--max-ocp` range (default 4.14+) contribute to issue detection and CTAs. Alignments to out-of-range versions (e.g. 4.12) are still displayed in the report for context but don't trigger violations.

**FBC check for aligned operators:** For each alignment, the script verifies that the operator version's bundles are present in the aligned OCP version's FBC catalog. This is checked independently of the lifecycle phase alignment.

**CTAs tell the team:**
- Which phase dates need correcting (with the expected OCP dates).
- Which `openshift_compatibility` entries need updating.
- Which OCP releases need a new aligned version created.
- Which FBC catalogs are missing the operator's bundles.

## Date Resolution Heuristics (`--resolve-dates`)

Many operator versions use free-text references instead of concrete dates in their support phases. The `--resolve-dates` flag applies heuristics to convert these to ISO dates, which significantly improves the accuracy of support-window calculations and phase alignment scoring.

| Pattern | Example | Resolution |
|---------|---------|------------|
| OCP phase reference | `"End of OCP 4.16 full support"` | Look up the actual end date of OCP 4.16's Full support phase. |
| OCP GA + offset | `"GA of 4.20 + 3 Months"` | Look up OCP 4.20 GA date, add 3 calendar months. |
| Product version release | `"Release of 1.20"` | Look up version 1.20's Full support start date for the same product. |
| Release + offset | `"Release of 1.20 + 1 Month"` | Version 1.20 GA start date plus 1 calendar month. |
| Future release via cadence | `"Release of 2.5"` (not yet released) | Estimate from the previous version's GA date plus the product's `release_cadence` (e.g. "6 Months"). |

Date resolution is applied **in place** to the loaded API data before any analysis runs. This means all downstream checks (support status, phase alignment, end-date comparisons) automatically benefit from the resolved dates.

Without `--resolve-dates`, free-text dates are treated conservatively: if a date can't be parsed, the phase is assumed to still be active (open-ended), and phase alignment comparisons treat the unparseable value as `N/A`.

## Project Structure

```
├── find_rolling_outliers.py       # Rolling stream analysis + CTAs
├── find_agnostic_outliers.py      # Platform-agnostic analysis + CTAs
├── find_aligned_outliers.py       # Platform-aligned analysis + CTAs
├── shared/
│   ├── __init__.py
│   ├── data.py                    # I/O: API fetching, FBC loading, caching, CLI args
│   ├── analysis.py                # Pure logic: version matching, FBC analysis, date parsing
│   └── reporting.py               # Markdown tables, report headers, unmatched report
├── requirements.txt               # Python dependencies
├── product-lifecycle-data.json    # Cached API response (auto-generated)
└── redhat-operator-index-v4.XX.json  # FBC catalog exports (auto-generated)
```

## Output Format

All scripts produce Markdown suitable for terminal viewing (with aligned ASCII tables) or rendering in a browser/GitHub. Output sections include:

- **Report header** — date, all in-service OCP versions, and the reporting range if different.
- **Per-operator sections** — lifecycle coverage tables, FBC presence tables, coverage summaries. Status is marked as `OK` or `ISSUES`/`GAPS`.
- **Call-to-actions** — numbered remediation steps per operator with specific version, channel, and OCP version details.
- **Unmatched operators** — FBC packages present in catalogs but not found in the Product Lifecycle API. These may indicate operators that haven't been onboarded to the lifecycle process yet.
