#!/usr/bin/env python3
"""
Find Platform-agnostic operators whose combined supported versions do
not cover all OpenShift releases that are currently in service (not End
of life).

Unlike the rolling-stream tier, the platform-agnostic tier allows
multiple concurrently supported version lines.  The requirement is
that, for every non-EOL OpenShift release, at least one supported
version line of the operator covers it.

Data sources:
  - redhat-operator-index-v4.{12..21}.json  (OLM FBC catalog exports)
  - Red Hat Product Life Cycle API
    (https://access.redhat.com/product-life-cycles/api/v1/products)
"""

import argparse
import os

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
    get_ocp_effective_end_dates,
    print_fbc_summary,
    print_lifecycle_summary,
    print_report_header,
    report_operator_section,
    report_unmatched,
)

DATA_DIR = os.path.dirname(os.path.abspath(__file__))


# ── Analysis ─────────────────────────────────────────────────────────────


# ── Reporting helpers ────────────────────────────────────────────────────


def _report_operator(item, in_service):
    """Print the full Markdown section for one agnostic operator.

    Returns ``True`` if the operator has gaps.
    """
    status = "GAPS" if item["has_gap"] else "OK"
    print(
        f"### {item['product_name']} "
        f"(`{item['pkg']}`) -- {status}"
    )
    print()
    print_lifecycle_summary(item, in_service)
    print_fbc_summary(item, in_service)
    return item["has_gap"]


def _report_all(results, in_service):
    """Print the main analysis section for agnostic operators."""
    report_operator_section(
        "Platform-Agnostic Operators",
        "Operators with the platform-agnostic lifecycle tier.  "
        "Multiple concurrent version lines are expected; at least "
        "one must cover each non-EOL OCP release.",
        results, in_service, _report_operator,
    )


# ── Call-to-action helpers ───────────────────────────────────────────────


def _fmt_end(dt):
    """Format a datetime as ``YYYY-MM-DD`` or ``"open"``."""
    return dt.strftime("%Y-%m-%d") if dt else "open"


def _assign_versions_to_ocp(supported, ocp_versions, ocp_ends):
    """Assign each OCP release to the oldest version that outlives it.

    Prefers older operator versions for older OCP releases to minimise
    the number of expansions teams need to make.  Returns
    ``(ver_to_ocp, no_candidate)``.
    """
    ver_to_ocp = {}
    no_candidate = []
    for ocp_ver in sort_ocp_versions(ocp_versions):
        ocp_end = ocp_ends.get(ocp_ver)
        candidates = []
        for sv in supported:
            end_dt = sv.get("support_end_dt")
            if sv.get("support_end_open"):
                candidates.append((float("inf"), sv))
            elif end_dt and ocp_end and end_dt >= ocp_end:
                candidates.append((end_dt.timestamp(), sv))
        if candidates:
            candidates.sort(key=lambda c: c[0])
            ver_to_ocp.setdefault(
                candidates[0][1]["name"], [],
            ).append(ocp_ver)
        else:
            no_candidate.append(ocp_ver)
    return ver_to_ocp, no_candidate


def _print_lc_action(num, item, in_service, ocp_ends):
    """Print date-aware lifecycle CTA for an agnostic operator."""
    lc_miss = sort_ocp_versions(item["lc_missing"])
    has_any_lc = any(
        sv["ocp_compat"] for sv in item["supported_versions"]
    )

    if not has_any_lc:
        svc = ", ".join(sort_ocp_versions(in_service))
        print(
            f"{num}. **Update lifecycle data:** set "
            "`openshift_compatibility` for at least one "
            f"supported version to cover all in-service "
            f"releases: {svc}."
        )
        return

    supported = item["supported_versions"]
    ver_to_ocp, no_candidate = _assign_versions_to_ocp(
        supported, lc_miss, ocp_ends,
    )

    print(
        f"{num}. **Update lifecycle data:** extend "
        "`openshift_compatibility`:"
    )
    for vname in sorted(ver_to_ocp):
        sv = next(
            s for s in supported if s["name"] == vname
        )
        ocp_strs = [
            f"{v} (ends {_fmt_end(ocp_ends.get(v))})"
            for v in sort_ocp_versions(ver_to_ocp[vname])
        ]
        print(
            f"   - v{vname} "
            f"(ends {_fmt_end(sv['support_end_dt'])}) "
            f"→ add OCP {', '.join(ocp_strs)}"
        )
    if no_candidate:
        ocp_strs = [
            f"{v} (ends {_fmt_end(ocp_ends.get(v))})"
            for v in sort_ocp_versions(no_candidate)
        ]
        print(
            f"   - ⚠ No version outlives OCP "
            f"{', '.join(ocp_strs)} — "
            "extend support on a version first."
        )


def _collect_fbc_items(item, fbc_miss, ocp_ends):
    """Build list of ``(sv, channel, ocp_ver, reason)`` for FBC CTA.

    For each missing OCP release picks the oldest version that
    outlives it, minimising the number of FBC expansions.
    """
    ocp_candidates = {}
    for sv in item["supported_versions"]:
        fv = item["fbc"]["per_version"].get(sv["name"], {})
        ch = fv.get("channel")
        if not ch:
            continue
        absent = fv.get("absent_from", set())
        for ocp_ver in fbc_miss:
            if ocp_ver not in absent:
                continue
            ocp_end = ocp_ends.get(ocp_ver)
            end_dt = sv.get("support_end_dt")
            if sv.get("support_end_open"):
                ts = float("inf")
            elif end_dt and ocp_end and end_dt >= ocp_end:
                ts = end_dt.timestamp()
            else:
                continue
            detail = fv.get("ocp_detail", {}).get(ocp_ver, {})
            prev = ocp_candidates.get(ocp_ver)
            if prev is None or ts < prev[0]:
                ocp_candidates[ocp_ver] = (
                    ts, sv, ch, fbc_status_reason(detail),
                )
    return [
        (sv, ch, ocp_ver, reason)
        for ocp_ver in sort_ocp_versions(ocp_candidates)
        for _, sv, ch, reason in [ocp_candidates[ocp_ver]]
    ]


def _print_fbc_action(num, item, ocp_ends):
    """Print date-aware FBC shipping CTA for an agnostic operator."""
    fbc_miss = sort_ocp_versions(
        item["fbc"]["combined_missing"],
    )
    ver_items = _collect_fbc_items(item, fbc_miss, ocp_ends)

    if ver_items:
        print(
            f"{num}. **Ship to FBC catalogs** — "
            "ensure bundles are present:"
        )
        for sv, ch, ocp_ver, reason in ver_items:
            ocp_end = _fmt_end(ocp_ends.get(ocp_ver))
            print(
                f"   - v{sv['name']} "
                f"(ends {_fmt_end(sv['support_end_dt'])}) "
                f"via channel `{ch}` "
                f"→ OCP {ocp_ver} (ends {ocp_end}): "
                f"{reason}"
            )
    elif fbc_miss:
        miss_strs = [
            f"{v} (ends {_fmt_end(ocp_ends.get(v))})"
            for v in fbc_miss
        ]
        print(
            f"{num}. **Ship to FBC catalogs** for OCP "
            f"{', '.join(miss_strs)} — no version with "
            "sufficient support outlives these releases."
        )


def _print_patch_update_action(num, item, ocp_ends):
    """Print CTA for OCP releases with outdated bundles."""
    lines = []
    for sv in item["supported_versions"]:
        fv = item["fbc"]["per_version"].get(sv["name"], {})
        ch = fv.get("channel")
        head = fv.get("latest_bundle")
        if not ch or not head:
            continue
        for ocp_ver, detail in sorted(fv.get("ocp_detail", {}).items()):
            if detail.get("status") != "outdated":
                continue
            current = detail.get("bundle", "?")
            ocp_end = _fmt_end(ocp_ends.get(ocp_ver))
            lines.append(
                f"   - v{sv['name']} channel `{ch}` "
                f"→ OCP {ocp_ver} (ends {ocp_end}): "
                f"push `{head}` "
                f"(currently has `{current}`)"
            )
    if lines:
        print(
            f"{num}. **Update patch versions** in existing "
            "FBC catalogs:"
        )
        for line in lines:
            print(line)


def _ver_end_label(sv):
    """Return ``"v1.5 (ends 2027-08-03)"`` for CTA headers."""
    end_dt = sv.get("support_end_dt")
    tag = _fmt_end(end_dt)
    return f"v{sv['name']} (ends {tag})"


def _cta_agnostic(item, in_service, ocp_ends):
    """Print call-to-action for one agnostic operator."""
    if not item["has_gap"]:
        _print_patch_only_cta(item, ocp_ends)
        return

    print(
        f"### `{item['pkg']}` ({item['product_name']})"
    )
    print()

    ver_list = ", ".join(
        _ver_end_label(sv)
        for sv in item["supported_versions"]
    )
    print(
        f"**Current state:** {len(item['supported_versions'])} "
        f"supported version(s): {ver_list}."
    )
    print()
    print("**Required actions:**")
    print()

    lc_miss = item["lc_missing"]
    fbc_miss = item["fbc"]["combined_missing"]

    n = 1
    if lc_miss:
        _print_lc_action(n, item, in_service, ocp_ends)
        n += 1

    if fbc_miss:
        _print_fbc_action(n, item, ocp_ends)
        n += 1

    _print_patch_update_action(n, item, ocp_ends)

    print()


def _print_patch_only_cta(item, ocp_ends):
    """Print a CTA section when only patch updates are needed."""
    lines = []
    for sv in item["supported_versions"]:
        fv = item["fbc"]["per_version"].get(sv["name"], {})
        ch = fv.get("channel")
        head = fv.get("latest_bundle")
        if not ch or not head:
            continue
        for ocp_ver, detail in sorted(
            fv.get("ocp_detail", {}).items(),
        ):
            if detail.get("status") != "outdated":
                continue
            current = detail.get("bundle", "?")
            ocp_end = _fmt_end(ocp_ends.get(ocp_ver))
            lines.append(
                f"   - v{sv['name']} channel `{ch}` "
                f"→ OCP {ocp_ver} (ends {ocp_end}): "
                f"push `{head}` "
                f"(currently has `{current}`)"
            )
    if not lines:
        return
    print(
        f"### `{item['pkg']}` ({item['product_name']})"
    )
    print()
    print(
        "**Required actions:**"
    )
    print()
    print(
        "1. **Update patch versions** in existing "
        "FBC catalogs:"
    )
    for line in lines:
        print(line)
    print()


def _report_cta(results, in_service, ocp_ends):
    """Print the call-to-action section for agnostic operators."""
    flagged = [r for r in results if r["has_gap"]]

    print("## Call to Action")
    print()
    print(
        "*Specific remediation steps for each operator team.  "
        "The platform-agnostic tier requires that at least one "
        "supported version of each operator covers every non-EOL "
        "OpenShift release.*"
    )
    print()

    if not flagged and not any(
        _has_outdated_bundles(r) for r in results
    ):
        print("*(no actions required)*")
        print()
        return

    action_count = 0
    for item in results:
        if item["has_gap"] or _has_outdated_bundles(item):
            _cta_agnostic(item, in_service, ocp_ends)
            action_count += 1

    print("---")
    print()
    print(
        f"**Total:** {action_count} operator(s) require action"
    )
    print()


def _has_outdated_bundles(item):
    """Return True if any version has outdated bundles in FBC."""
    for sv in item["supported_versions"]:
        fv = item["fbc"]["per_version"].get(sv["name"], {})
        for detail in fv.get("ocp_detail", {}).values():
            if detail.get("status") == "outdated":
                return True
    return False


# ── Entry point ──────────────────────────────────────────────────────────


def _parse_args():
    """Parse command-line arguments."""
    parser = argparse.ArgumentParser(
        description=(
            "Find platform-agnostic operators whose combined "
            "supported versions do not cover all in-service "
            "OCP releases."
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
        "Platform-Agnostic Operator OCP Coverage Report",
        in_service, all_ocp,
    )

    fbc_catalogs, all_fbc_packages = load_fbc_catalogs(
        in_service, DATA_DIR,
    )
    agnostic = collect_products_by_tier(
        products_data, all_fbc_packages, "Agnostic",
    )
    results = analyze_operators(
        agnostic, fbc_catalogs, in_service,
        strict_fbc=False,
    )

    ocp_ends = get_ocp_effective_end_dates(products_data)

    _report_all(results, in_service)
    _report_cta(results, in_service, ocp_ends)

    api_packages = collect_api_packages(products_data)
    report_unmatched(
        all_fbc_packages, api_packages, fbc_catalogs,
    )


if __name__ == "__main__":
    main()
