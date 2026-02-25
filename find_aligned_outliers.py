#!/usr/bin/env python3
"""
Find Platform-aligned operators whose support phases do not align with
their respective OpenShift releases.

The platform-aligned lifecycle tier requires that, for every non-EOL
OpenShift release starting with **4.14**, the operator has a version
line whose support phases align with the corresponding OCP release:

  - **GA / Full-support start:** within ~2 months of the OCP GA date.
  - **Maintenance start:** within ~3 months of OCP's.
  - **EUS end dates (Term 1 / 2 / 3):** must match.

The aligned OCP version must also appear in the operator version's
``openshift_compatibility`` list.

Data sources:
  - redhat-operator-index-v4.{12..21}.json  (OLM FBC catalog exports)
  - Red Hat Product Life Cycle API
    (https://access.redhat.com/product-life-cycles/api/v1/products)
"""

import argparse
import os
from datetime import timedelta

from shared.data import (
    add_common_cli_args,
    filter_ocp_range,
    handle_refresh,
    load_fbc_catalogs,
    load_or_fetch_products,
    sort_ocp_versions,
)
from shared.analysis import (
    analyze_fbc_coverage,
    collect_api_packages,
    collect_products_by_tier,
    get_in_service_ocp_versions,
    iter_ocp_versions,
    resolve_product_dates,
    try_parse_date,
)
from shared.reporting import (
    fbc_status_reason,
    get_ocp_effective_end_dates,
    print_fbc_detail_table,
    print_report_header,
    print_table,
    report_operator_section,
    report_unmatched,
)

DATA_DIR = os.path.dirname(os.path.abspath(__file__))

# ── Authoritative set of platform-aligned operator packages ──────────────
# Source: openshift-operators-lifecycle.html (Platform Aligned section).
# Keys are umbrella product names; values list every OLM package that
# ships under that product and must follow the aligned lifecycle.
ALIGNED_PACKAGES = {
    "OpenShift Data Foundation": [
        "odf-operator",
        "odf-multicluster-orchestrator",
        "odr-cluster-operator",
        "odr-hub-operator",
    ],
    "Red Hat Advanced Cluster Management for Kubernetes": [
        "advanced-cluster-management",
        "multicluster-engine",
    ],
    "Red Hat Quay": [
        "quay-operator",
        "container-security-operator",
        "quay-bridge-operator",
    ],
    "AWS EFS CSI Driver Operator": ["aws-efs-csi-driver-operator"],
    "CIFS/SMB CSI Driver Operator": ["smb-csi-driver-operator"],
    "ClusterResourceOverride Operator": ["clusterresourceoverride"],
    "fence agents remediation": ["fence-agents-remediation"],
    "GCP Filestore CSI Driver Operator": [
        "gcp-filestore-csi-driver-operator",
    ],
    "Ingress Node Firewall Operator": ["ingress-node-firewall"],
    "Kubernetes NMState Operator": ["kubernetes-nmstate-operator"],
    "Lifecycle Agent Operator": ["lifecycle-agent"],
    "local storage operator": ["local-storage-operator"],
    "logical volume manager storage": ["lvms-operator"],
    "machine deletion remediation": ["machine-deletion-remediation"],
    "MetalLB operator": ["metallb-operator"],
    "node feature discovery operator": ["nfd"],
    "node health check": ["node-healthcheck-operator"],
    "node maintenance": ["node-maintenance-operator"],
    "numaresources-operator": ["numaresources-operator"],
    "PTP Operator": ["ptp-operator"],
    "Red Hat OpenShift support for Windows Containers": [
        "windows-machine-config-operator",
    ],
    "Red Hat OpenShift Virtualization": ["kubevirt-hyperconverged"],
    "secrets store CSI driver operator": [
        "secrets-store-csi-driver-operator",
    ],
    "self node remediation": ["self-node-remediation"],
    "SR-IOV Network Operator": ["sriov-network-operator"],
    "topology aware lifecycle manager": [
        "topology-aware-lifecycle-manager",
    ],
    "vertical pod autoscaler operator": ["vertical-pod-autoscaler"],
}

_ALLOWED_ALIGNED = frozenset(
    pkg for pkgs in ALIGNED_PACKAGES.values() for pkg in pkgs
)

# ── Phase alignment constants ────────────────────────────────────────────

ALIGNMENT_PHASES = (
    "Full support",
    "Maintenance support",
    "Extended update support",
    "Extended update support Term 2",
    "Extended update support Term 3",
)

_PHASE_SHORT = {
    "Full support": "Full",
    "Maintenance support": "Maint",
    "Extended update support": "EUS",
    "Extended update support Term 2": "EUS T2",
    "Extended update support Term 3": "EUS T3",
}

_GA_DELAY = timedelta(days=62)      # ~2 months
_MAINT_DELAY = timedelta(days=92)   # ~3 months


# ── Phase helpers ────────────────────────────────────────────────────────


def _extract_phases(version_entry):
    """Extract ``{phase_name: (start_str, end_str)}`` for alignment phases."""
    result = {}
    for phase in version_entry.get("phases", []):
        name = phase.get("name", "")
        if name in ALIGNMENT_PHASES:
            result[name] = (
                phase.get("start_date") or "N/A",
                phase.get("end_date") or "N/A",
            )
    return result


def _phase_active(dates):
    """Return True if a phase tuple has at least one non-N/A date."""
    return bool(dates) and any(
        d not in ("N/A", "", None) for d in dates
    )


def _norm(s):
    """Normalise a date string for comparison."""
    return (s or "N/A").strip()


def _fmt_date(s):
    """Format a date string for display (strip time component)."""
    if not s or s == "N/A":
        return "N/A"
    parsed = try_parse_date(s)
    return parsed.strftime("%Y-%m-%d") if parsed else s


def _fmt_end(dt):
    """Format a datetime as ``YYYY-MM-DD`` or ``"open"``."""
    return dt.strftime("%Y-%m-%d") if dt else "open"


def _within_delay(op_d, ocp_d, max_delay):
    """True when the operator date is close to OCP's.

    N/A on the operator side is accepted.  When both are concrete
    the operator may be up to ``2 × max_delay`` **earlier** or up to
    ``max_delay`` **later** than OCP.
    """
    o, r = _norm(op_d), _norm(ocp_d)
    if o in ("N/A", r):
        return True
    op_dt = try_parse_date(op_d)
    ocp_dt = try_parse_date(ocp_d)
    if op_dt and ocp_dt:
        delta = op_dt - ocp_dt
        return -2 * max_delay <= delta <= max_delay
    return False


def _end_matches(op_e, ocp_e):
    """True when operator end date matches OCP end date.

    Accepted when the dates are identical, when the operator side
    is N/A, or when the OCP side is N/A.
    """
    o, r = _norm(op_e), _norm(ocp_e)
    return o in ("N/A", r) or r == "N/A"


def _check_phase(pname, op, ocp):
    """Phase-aware single-date check.

    - **Full support:** GA start within ``_GA_DELAY`` (~2 months).
    - **Maintenance:** start within ``_MAINT_DELAY`` (~3 months).
    - **EUS / EUS T2 / T3:** end date must match.
    """
    if pname == "Full support":
        return _within_delay(op[0], ocp[0], _GA_DELAY)
    if pname == "Maintenance support":
        return _within_delay(op[0], ocp[0], _MAINT_DELAY)
    return _end_matches(op[1], ocp[1])


def _score_alignment(op_phases, ocp_phases):
    """Score how well operator phases match OCP phases.

    Returns ``(matches, total_checked, mismatches_list)``.  Only phases
    with active dates on the OCP side are considered.

    Comparison rules per phase:

    - **Full support (GA start):** within ~2 months delay.
    - **Maintenance start:** within ~3 months delay.
    - **EUS end dates:** must match the aligned OCP release.
    """
    matches, total = 0, 0
    mismatches = []
    for pname in ALIGNMENT_PHASES:
        ocp = ocp_phases.get(pname)
        if not _phase_active(ocp):
            continue
        total += 1
        op = op_phases.get(pname)
        if not _phase_active(op):
            mismatches.append(
                (pname, "N/A", "N/A", ocp[0], ocp[1]),
            )
            continue
        if _check_phase(pname, op, ocp):
            matches += 1
        else:
            mismatches.append(
                (pname, op[0], op[1], ocp[0], ocp[1]),
            )
    return matches, total, mismatches


# ── Lookups ──────────────────────────────────────────────────────────────


def _build_ocp_phase_lookup(products_data, in_service):
    """Build ``{ocp_ver: {phase: (start, end)}}`` for in-service OCP."""
    lookup = {}
    for ver_name, ver in iter_ocp_versions(products_data):
        if ver_name in in_service:
            lookup[ver_name] = _extract_phases(ver)
    return lookup


def _build_op_phases_lookup(products_data):
    """Build ``{pkg: {ver_name: phases}}`` for Aligned-tier operators."""
    lookup = {}
    for product in products_data.get("data", []):
        pkg = product.get("package")
        if not pkg:
            continue
        for ver in product.get("versions", []):
            if ver.get("tier") == "Aligned":
                lookup.setdefault(pkg, {})[ver["name"]] = (
                    _extract_phases(ver)
                )
    return lookup


def _find_aligned_ocp(op_phases, ocp_phase_lookup):
    """Find the best-matching OCP version for an operator version.

    Returns ``(ocp_ver, matches, total, mismatches)`` or
    ``(None, 0, 0, [])`` when no phase matches at all.
    """
    best = (None, 0, 0, [])
    for ocp_ver in sort_ocp_versions(ocp_phase_lookup):
        mc, tot, mm = _score_alignment(
            op_phases, ocp_phase_lookup[ocp_ver],
        )
        if tot == 0:
            continue
        if (mc > best[1]
                or (mc == best[1]
                    and len(mm) < len(best[3]))):
            best = (ocp_ver, mc, tot, mm)
    return best if best[1] > 0 else (None, 0, 0, [])


# ── Analysis ─────────────────────────────────────────────────────────────


def _has_fbc_align_gap(alignments, fbc):
    """True if any aligned version is missing from its OCP catalog."""
    for a in alignments:
        ocp = a["aligned_ocp"]
        if not ocp:
            continue
        fv = fbc["per_version"].get(a["version"], {})
        if ocp not in fv.get("present_in", set()):
            return True
    return False


def _compute_alignments(supported, pkg_phases,
                        ocp_phases, in_service):
    """Build alignment dicts for each supported version.

    An OCP version is considered *covered* as soon as an operator
    version is aligned to it, even if there are minor phase-date
    mismatches (those are reported separately as fix-up items).
    """
    alignments, covered = [], set()
    seen = set()
    for sv in supported:
        if sv["name"] in seen:
            continue
        seen.add(sv["name"])
        op_ph = pkg_phases.get(sv["name"], {})
        ocp_ver, mc, tot, mm = _find_aligned_ocp(
            op_ph, ocp_phases,
        )
        alignments.append({
            "version": sv["name"],
            "aligned_ocp": ocp_ver,
            "match_count": mc,
            "total_phases": tot,
            "mismatches": mm,
            "in_scope": ocp_ver in in_service if ocp_ver else False,
            "compat_ok": (
                ocp_ver in sv["ocp_compat"]
                if ocp_ver else None
            ),
            "ocp_compat": sv["ocp_compat"],
            "support_ends": sv["support_ends"],
        })
        if ocp_ver and ocp_ver in in_service:
            covered.add(ocp_ver)
    return alignments, covered


def _analyze_aligned(products, fbc_catalogs, in_service,
                     ocp_phases, op_phases):
    """Run alignment and FBC analysis for platform-aligned operators."""
    results = []
    for pkg in sorted(products):
        info = products[pkg]
        supported = [
            v for v in info["versions"] if v["supported"]
        ]
        if not supported:
            continue
        alignments, covered = _compute_alignments(
            supported, op_phases.get(pkg, {}),
            ocp_phases, in_service,
        )
        uncovered = in_service - covered
        fbc = analyze_fbc_coverage(
            fbc_catalogs, pkg, supported, in_service,
            strict=True,
        )
        scoped = [a for a in alignments if a["in_scope"]]
        results.append({
            "pkg": pkg,
            "product_name": info["product_name"],
            "supported_versions": supported,
            "alignments": alignments,
            "covered_ocp": covered,
            "uncovered_ocp": uncovered,
            "has_issues": (
                bool(uncovered)
                or any(a["mismatches"] for a in scoped)
                or any(
                    a["compat_ok"] is False
                    for a in scoped
                )
                or _has_fbc_align_gap(scoped, fbc)
            ),
            "fbc": fbc,
        })
    return results


# ── Reporting helpers ────────────────────────────────────────────────────


def _alignment_label(a):
    """Return a short label like ``✓ 3/3`` or ``⚠ 2/3``."""
    if a["aligned_ocp"] is None:
        return "(none)"
    if a["mismatches"]:
        return f"⚠ {a['match_count']}/{a['total_phases']}"
    return f"✓ {a['match_count']}/{a['total_phases']}"


def _print_mismatch_table(a):
    """Print phase-mismatch detail table for one version alignment."""
    if not a["mismatches"]:
        return
    print(
        f"**Phase mismatches for v{a['version']} → "
        f"OCP {a['aligned_ocp']}:**"
    )
    print()
    headers = [
        "Phase", "Operator Start", "Operator End",
        "OCP Start", "OCP End",
    ]
    rows = []
    for pname, op_s, op_e, ocp_s, ocp_e in a["mismatches"]:
        rows.append([
            _PHASE_SHORT.get(pname, pname),
            _fmt_date(op_s), _fmt_date(op_e),
            _fmt_date(ocp_s), _fmt_date(ocp_e),
        ])
    print_table(headers, rows)
    print()


def _print_fbc_section(item, in_service):
    """Print FBC table and alignment-specific status."""
    print_fbc_detail_table(item, in_service)

    fbc = item["fbc"]
    ok_list, miss_list = [], []
    for a in item["alignments"]:
        if not a["in_scope"]:
            continue
        ocp = a["aligned_ocp"]
        fv = fbc["per_version"].get(a["version"], {})
        if ocp in fv.get("present_in", set()):
            ok_list.append(ocp)
        else:
            miss_list.append(ocp)

    ok_str = (
        ", ".join(sort_ocp_versions(ok_list))
        if ok_list else "(none)"
    )
    if miss_list:
        print(f"**FBC (aligned catalogs):** {ok_str}  ")
        print(
            "**FBC MISSING (aligned):** "
            f"{', '.join(sort_ocp_versions(miss_list))}"
        )
    else:
        print(
            f"**FBC (aligned catalogs):** {ok_str} -- OK"
        )
    print()


def _report_operator(item, in_service):
    """Print the full Markdown section for one aligned operator."""
    status = "ISSUES" if item["has_issues"] else "OK"
    print(
        f"### {item['product_name']} "
        f"(`{item['pkg']}`) -- {status}"
    )
    print()

    headers = [
        "Version", "Aligned To", "Alignment",
        "OCP Compatibility", "Support Ends",
    ]
    rows = []
    for a in item["alignments"]:
        ocp = a["aligned_ocp"] or "(none)"
        compat_str = (
            ", ".join(sort_ocp_versions(a["ocp_compat"]))
            if a["ocp_compat"] else "N/A"
        )
        rows.append([
            a["version"], ocp, _alignment_label(a),
            compat_str, a["support_ends"],
        ])
    print_table(headers, rows)
    print()

    for a in item["alignments"]:
        if not a["in_scope"]:
            continue
        _print_mismatch_table(a)
        if a["compat_ok"] is False:
            print(
                f"**⚠ v{a['version']} aligns to OCP "
                f"{a['aligned_ocp']} but it is not in "
                "`openshift_compatibility`.**"
            )
            print()

    covered = sort_ocp_versions(
        item["covered_ocp"] & in_service,
    )
    uncovered = sort_ocp_versions(item["uncovered_ocp"])
    if uncovered:
        if covered:
            print(
                "**Aligned coverage (in-service):** "
                f"{', '.join(covered)}  "
            )
        print(
            f"**Uncovered OCP:** {', '.join(uncovered)}"
        )
    else:
        print(
            "**Aligned coverage (in-service):** "
            f"{', '.join(covered)} -- OK"
        )
    print()

    _print_fbc_section(item, in_service)
    return item["has_issues"]


def _report_all(results, in_service):
    """Print the main analysis section for aligned operators."""
    report_operator_section(
        "Platform-Aligned Operators",
        "Operators with the platform-aligned lifecycle tier.  "
        "Each non-EOL OCP release (4.14+) should have an operator "
        "version whose GA is within ~2 months, maintenance starts "
        "within ~3 months, and EUS end dates match.",
        results, in_service, _report_operator,
    )


# ── Call-to-action helpers ───────────────────────────────────────────────


def _print_fix_phases(num, item):
    """Print CTA for fixing phase mismatches."""
    bad = [a for a in item["alignments"]
           if a["in_scope"] and a["mismatches"]]
    if not bad:
        return 0
    print(
        f"{num}. **Fix phase alignment** — update "
        "lifecycle data to match OCP phase dates:"
    )
    for a in bad:
        for pname, op_s, op_e, ocp_s, ocp_e in a["mismatches"]:
            short = _PHASE_SHORT.get(pname, pname)
            print(
                f"   - v{a['version']} → OCP "
                f"{a['aligned_ocp']}: {short} should be "
                f"{_fmt_date(ocp_s)}–{_fmt_date(ocp_e)} "
                f"(currently "
                f"{_fmt_date(op_s)}–{_fmt_date(op_e)})"
            )
    return 1


def _print_fix_compat(num, item):
    """Print CTA for fixing openshift_compatibility."""
    bad = [
        a for a in item["alignments"]
        if a["in_scope"] and a["compat_ok"] is False
    ]
    if not bad:
        return 0
    print(
        f"{num}. **Update `openshift_compatibility`** — "
        "add the aligned OCP version:"
    )
    for a in bad:
        print(
            f"   - v{a['version']}: add OCP "
            f"{a['aligned_ocp']}"
        )
    return 1


def _print_add_versions(num, item, ocp_ends):
    """Print CTA for adding versions for uncovered OCP releases."""
    uncovered = sort_ocp_versions(item["uncovered_ocp"])
    if not uncovered:
        return 0
    print(
        f"{num}. **Add aligned versions** for uncovered "
        "OCP releases:"
    )
    for ocp_ver in uncovered:
        end_str = _fmt_end(ocp_ends.get(ocp_ver))
        print(
            f"   - OCP {ocp_ver} (ends {end_str}): create "
            "a version with matching phase dates"
        )
    return 1


def _print_fbc_cta(num, item, ocp_ends):
    """Print CTA for shipping bundles to aligned FBC catalogs."""
    fbc = item["fbc"]
    lines = []
    for a in item["alignments"]:
        if not a["in_scope"]:
            continue
        ocp = a["aligned_ocp"]
        fv = fbc["per_version"].get(a["version"], {})
        if ocp in fv.get("present_in", set()):
            continue
        detail = fv.get("ocp_detail", {}).get(ocp, {})
        reason = fbc_status_reason(detail)
        end_str = _fmt_end(ocp_ends.get(ocp))
        ch = fv.get("channel") or "?"
        lines.append(
            f"   - v{a['version']} via channel `{ch}` "
            f"→ OCP {ocp} (ends {end_str}): {reason}"
        )
    if not lines:
        return 0
    print(
        f"{num}. **Ship to FBC catalogs** — ensure "
        "bundles are present for aligned OCP releases:"
    )
    for line in lines:
        print(line)
    return 1


def _cta_aligned(item, ocp_ends):
    """Print call-to-action for one aligned operator."""
    if not item["has_issues"]:
        return

    print(
        f"### `{item['pkg']}` ({item['product_name']})"
    )
    print()

    parts = []
    for a in item["alignments"]:
        ocp = a["aligned_ocp"] or "none"
        parts.append(
            f"v{a['version']} → {ocp} "
            f"({_alignment_label(a)})"
        )
    print(f"**Current state:** {', '.join(parts)}.")
    print()
    print("**Required actions:**")
    print()

    n = 1
    n += _print_fix_phases(n, item)
    n += _print_fix_compat(n, item)
    n += _print_add_versions(n, item, ocp_ends)
    _print_fbc_cta(n, item, ocp_ends)

    print()


def _report_cta(results, ocp_ends):
    """Print the call-to-action section for aligned operators."""
    flagged = [r for r in results if r["has_issues"]]

    print("## Call to Action")
    print()
    print(
        "*Specific remediation steps for each operator team.  "
        "The platform-aligned tier requires that each operator "
        "version's GA is within ~2 months of the aligned OCP "
        "release, maintenance starts within ~3 months, "
        "and EUS end dates match (4.14+ only).*"
    )
    print()

    if not flagged:
        print("*(no actions required)*")
        print()
        return

    for item in flagged:
        _cta_aligned(item, ocp_ends)

    print("---")
    print()
    print(
        f"**Total:** {len(flagged)} operator(s) require action"
    )
    print()


# ── Entry point ──────────────────────────────────────────────────────────


def _parse_args():
    """Parse command-line arguments."""
    parser = argparse.ArgumentParser(
        description=(
            "Find platform-aligned operators whose support "
            "phases do not match the aligned OCP release."
        ),
    )
    add_common_cli_args(parser)
    return parser.parse_args()


def main():
    """Fetch lifecycle and FBC data, analyse alignment, print reports."""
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
        "Platform-Aligned Operator OCP Coverage Report",
        in_service, all_ocp,
    )

    fbc_catalogs, all_fbc_packages = load_fbc_catalogs(
        in_service, DATA_DIR,
    )
    aligned = {
        pkg: info
        for pkg, info in collect_products_by_tier(
            products_data, all_fbc_packages, "Aligned",
        ).items()
        if pkg in _ALLOWED_ALIGNED
    }
    ocp_phases = _build_ocp_phase_lookup(
        products_data, all_ocp,
    )
    op_phases = _build_op_phases_lookup(products_data)
    results = _analyze_aligned(
        aligned, fbc_catalogs, in_service,
        ocp_phases, op_phases,
    )

    ocp_ends = get_ocp_effective_end_dates(products_data)

    _report_all(results, in_service)
    _report_cta(results, ocp_ends)

    api_packages = collect_api_packages(products_data)
    report_unmatched(
        all_fbc_packages, api_packages, fbc_catalogs,
    )


if __name__ == "__main__":
    main()
