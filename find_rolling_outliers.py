#!/usr/bin/env python3
"""
Find Rolling-stream operators whose currently supported versions do not
cover all OpenShift releases that are currently in service (not End of life).

Operators with multiple supported version lines in parallel are reported
separately from single-version rolling operators.  The multi-version
analysis considers the union of OCP compatibility across all currently
supported versions.

Data sources:
  - redhat-operator-index-v4.{12..21}.json  (OLM FBC catalog exports)
  - Red Hat Product Life Cycle API
    (https://access.redhat.com/product-life-cycles/api/v1/products)
"""

import argparse
import os

from packaging.version import Version, InvalidVersion

from shared.data import (
    add_common_cli_args,
    filter_ocp_range,
    handle_refresh,
    load_fbc_catalogs,
    load_or_fetch_products,
    sort_ocp_versions,
)
from shared.analysis import (
    analyze_operators,
    collect_api_packages,
    collect_products_by_tier,
    get_in_service_ocp_versions,
    resolve_product_dates,
)
from shared.reporting import (
    fbc_status_reason,
    fmt_fbc_missing,
    print_fbc_summary,
    print_lifecycle_summary,
    print_report_header,
    print_table,
    report_operator_section,
    report_unmatched,
)

DATA_DIR = os.path.dirname(os.path.abspath(__file__))


# ── Classification ───────────────────────────────────────────────────────


def _classify_operators(results):
    """Split analysis results into single/multi-version buckets.

    Returns ``(single_version_outliers, multi_version_results)``.
    """
    single = [
        r for r in results
        if len(r["supported_versions"]) == 1 and r["has_gap"]
    ]
    multi = [
        r for r in results
        if len(r["supported_versions"]) > 1
    ]
    return single, multi


# ── Reporting helpers ────────────────────────────────────────────────────


def _build_single_row(item):
    """Build one data row for the single-version table."""
    lv = item["latest_version"]
    fbc = item["fbc"]
    fbc_ver = fbc["per_version"].get(lv, {})
    lc_miss = sort_ocp_versions(item["lc_missing"])
    fbc_miss = sort_ocp_versions(fbc["combined_missing"])

    ch = fbc_ver.get("channel") or "---"
    head = fbc_ver.get("latest_bundle") or "---"

    if not item["ocp_compat"]:
        lc_str = "N/A"
    else:
        lc_str = ", ".join(lc_miss) if lc_miss else "---"

    if fbc_miss:
        fbc_detail = [
            fmt_fbc_missing(fbc_ver.get("ocp_detail", {}), v)
            for v in fbc_miss
        ]
        fbc_str = ", ".join(fbc_detail)
    else:
        fbc_str = "---"

    return [
        item["product_name"],
        f"`{item['pkg']}`",
        lv,
        item["support_ends"],
        lc_str,
        ch,
        f"`{head}`",
        fbc_str,
    ]


def _report_single_version(outliers):
    """Print the single-version section as a Markdown table."""
    print("## Single-Version Rolling Stream Operators with Gaps")
    print()
    print("*Operators with one currently supported version.*")
    print()

    if not outliers:
        print("*(none)*")
        print()
        return

    headers = [
        "Operator", "Package", "Version",
        "Support Ends", "LC Missing",
        "FBC Channel", "FBC Head", "FBC Missing",
    ]
    rows = [_build_single_row(item) for item in outliers]
    print_table(headers, rows)

    print()
    print(
        f"**Total:** {len(outliers)} "
        "single-version operator(s) with gaps"
    )
    print()


def _report_multi_item(item, in_service):
    """Print Markdown section for one multi-version operator.

    Returns ``True`` if the operator has gaps in either dimension.
    """
    has_lc_gaps = bool(item["lc_missing"])
    has_fbc_gaps = bool(item["fbc"]["combined_missing"])
    has_gap = has_lc_gaps or has_fbc_gaps
    status = "GAPS" if has_gap else "OK"

    print(
        f"### {item['product_name']} "
        f"(`{item['pkg']}`) -- {status}"
    )
    print()

    print_lifecycle_summary(item, in_service)
    print_fbc_summary(item, in_service)

    return has_gap


def _report_multi_version(results, in_service):
    """Print the multi-version section as Markdown."""
    report_operator_section(
        "Multi-Version Rolling Stream Operators",
        "Operators with multiple version lines "
        "supported in parallel.",
        results, in_service, _report_multi_item,
    )


# ── Call-to-action helpers ───────────────────────────────────────────────


def _latest_version(supported):
    """Return the version dict with the highest parseable version number.

    Falls back to the first entry when no version string can be parsed.
    """
    best = None
    best_ver = None
    for sv in supported:
        try:
            ver = Version(sv["name"])
        except InvalidVersion:
            continue
        if best_ver is None or ver > best_ver:
            best = sv
            best_ver = ver
    return best or supported[0]


def _print_lc_action(num, lv, ocp_compat, lc_miss, in_service):
    """Print a numbered lifecycle-data update action item."""
    if not ocp_compat:
        svc_str = ", ".join(sort_ocp_versions(in_service))
        print(
            f"{num}. **Update lifecycle data** for v{lv}: "
            "set `openshift_compatibility` to all "
            f"in-service releases: {svc_str}."
        )
    else:
        print(
            f"{num}. **Update lifecycle data** for v{lv}: "
            f"add OCP {', '.join(lc_miss)} to "
            "`openshift_compatibility`."
        )


def _print_fbc_action(num, ch, head, fbc_ver, missing):
    """Print a numbered FBC shipping action item with per-OCP detail."""
    print(
        f"{num}. **Ship to FBC catalogs** — add/update "
        f"channel `{ch}` with bundle `{head}` "
        "(or newer) in:"
    )
    ocp_detail = fbc_ver.get("ocp_detail", {})
    for ocp_ver in missing:
        detail = ocp_detail.get(ocp_ver, {})
        reason = fbc_status_reason(detail)
        print(f"   - OCP {ocp_ver}: {reason}")


def _cta_single(item, in_service):
    """Print call-to-action for one single-version operator."""
    lv = item["latest_version"]
    fbc_ver = item["fbc"]["per_version"].get(lv, {})
    ch = fbc_ver.get("channel")
    head = fbc_ver.get("latest_bundle")
    lc_miss = sort_ocp_versions(item["lc_missing"])
    fbc_miss = sort_ocp_versions(item["fbc"]["combined_missing"])

    ch_str = f"`{ch}`" if ch else "unknown"
    print(
        f"### `{item['pkg']}` ({item['product_name']})"
    )
    print()
    print(
        f"**Current state:** Single supported version "
        f"v{lv} via channel {ch_str}."
    )
    print()
    print("**Required actions:**")
    print()

    n = 1
    if lc_miss:
        _print_lc_action(
            n, lv, item["ocp_compat"], lc_miss, in_service,
        )
        n += 1

    if fbc_miss and ch and head:
        _print_fbc_action(n, ch, head, fbc_ver, fbc_miss)
        n += 1

    if n == 1:
        print("*(no actions required)*")
    print()


def _cta_multi(item, in_service):
    """Print call-to-action for one multi-version operator."""
    supported = item["supported_versions"]
    latest = _latest_version(supported)
    lv = latest["name"]
    older = [sv for sv in supported if sv["name"] != lv]
    fbc_ver = item["fbc"]["per_version"].get(lv, {})
    ch = fbc_ver.get("channel")
    head = fbc_ver.get("latest_bundle")
    lc_miss = sort_ocp_versions(
        in_service - latest["ocp_compat"],
    )
    fbc_absent = sort_ocp_versions(
        fbc_ver.get("absent_from", set()),
    )

    print(
        f"### `{item['pkg']}` ({item['product_name']})"
    )
    print()
    ver_list = ", ".join(
        f"v{sv['name']}" for sv in supported
    )
    print(
        f"**Current state:** {len(supported)} concurrently "
        f"supported versions: {ver_list}."
    )
    print()
    print("**Required actions:**")
    print()

    n = 1
    if older:
        names = ", ".join(f"v{sv['name']}" for sv in older)
        print(
            f"{n}. **Sunset older versions** {names} — "
            "transition to single latest version "
            f"v{lv}."
        )
        n += 1

    if lc_miss:
        _print_lc_action(
            n, lv, latest["ocp_compat"], lc_miss, in_service,
        )
        n += 1

    if fbc_absent and ch and head:
        _print_fbc_action(n, ch, head, fbc_ver, fbc_absent)
        n += 1

    if n == 1:
        print("*(no actions required)*")
    print()


def _report_cta(single, multi, in_service):
    """Print the call-to-action section for all flagged operators."""
    print("## Call to Action")
    print()
    print(
        "*Specific remediation steps for each operator team. "
        "The rolling stream tier requires the latest version "
        "of each operator to be supported across all non-EOL "
        "OpenShift releases.*"
    )
    print()

    count = 0
    for item in single:
        _cta_single(item, in_service)
        count += 1

    for item in multi:
        _cta_multi(item, in_service)
        count += 1

    if count == 0:
        print("*(no actions required)*")
        print()
    else:
        print("---")
        print()
        print(
            f"**Total:** {count} operator(s) require action"
        )
        print()


# ── Entry point ──────────────────────────────────────────────────────────


def _parse_args():
    """Parse command-line arguments."""
    parser = argparse.ArgumentParser(
        description=(
            "Find rolling-stream operators whose supported "
            "versions do not cover all in-service OCP releases."
        ),
    )
    add_common_cli_args(parser)
    return parser.parse_args()


def main():
    """Fetch lifecycle and FBC data, analyse gaps, and print reports."""
    args = _parse_args()
    products_data = load_or_fetch_products(
        args.no_refresh, DATA_DIR,
    )
    if args.resolve_dates:
        resolve_product_dates(products_data)
    all_ocp = get_in_service_ocp_versions(products_data)
    in_service = filter_ocp_range(
        all_ocp, args.min_ocp, args.max_ocp,
    )
    handle_refresh(args, in_service, DATA_DIR)
    print_report_header(
        "Rolling Stream Operator OCP Coverage Report",
        in_service, all_ocp,
    )

    fbc_catalogs, all_fbc_packages = load_fbc_catalogs(
        in_service, DATA_DIR,
    )
    rolling = collect_products_by_tier(
        products_data, all_fbc_packages, "Rolling",
    )
    results = analyze_operators(
        rolling, fbc_catalogs, in_service,
    )
    single, multi = _classify_operators(results)

    _report_single_version(single)
    _report_multi_version(multi, in_service)
    _report_cta(single, multi, in_service)

    api_packages = collect_api_packages(products_data)
    report_unmatched(
        all_fbc_packages, api_packages, fbc_catalogs,
    )


if __name__ == "__main__":
    main()
