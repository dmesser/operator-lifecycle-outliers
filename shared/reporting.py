"""Reporting utilities shared by all analysis scripts.

Provides Markdown table rendering, FBC gap formatting, and the
"unmatched operators" report section.
"""

from shared.analysis import (
    get_support_end_dt,
    iter_ocp_versions,
    parse_bundle_version,
)
from shared.data import TODAY, sort_ocp_versions


def print_table(headers, rows):
    """Print a Markdown table with columns padded to the widest cell.

    Produces tables that are both valid Markdown and visually aligned
    in fixed-width terminal output.
    """
    col_widths = [len(h) for h in headers]
    for row in rows:
        for i, cell in enumerate(row):
            col_widths[i] = max(col_widths[i], len(cell))

    def fmt(cells):
        parts = [
            f" {c:<{col_widths[i]}} "
            for i, c in enumerate(cells)
        ]
        return "|" + "|".join(parts) + "|"

    print(fmt(headers))
    print(
        "|"
        + "|".join("-" * (w + 2) for w in col_widths)
        + "|"
    )
    for row in rows:
        print(fmt(row))


def fmt_fbc_missing(ocp_detail, ocp_ver):
    """Format a single missing OCP version with the FBC reason."""
    detail = ocp_detail.get(ocp_ver, {})
    status = detail.get("status", "unknown")
    if status in ("no_catalog", "no_package"):
        return f"{ocp_ver} (no pkg)"
    if status == "no_channel":
        return f"{ocp_ver} (no ch)"
    if status == "outdated":
        bundle = detail.get("bundle")
        if bundle:
            ver = parse_bundle_version(bundle)
            if ver:
                return f"{ocp_ver} (has {ver})"
        return f"{ocp_ver} (outdated)"
    return ocp_ver


def fbc_status_reason(detail):
    """Return a human-readable reason for an FBC gap (for CTAs)."""
    status = detail.get("status", "unknown")
    if status in ("no_catalog", "no_package"):
        return "package not present in catalog"
    if status == "no_channel":
        return "package exists but has no matching channel"
    if status == "outdated":
        bundle = detail.get("bundle")
        if bundle:
            ver = parse_bundle_version(bundle)
            if ver:
                return f"has outdated bundle (v{ver})"
        return "has outdated bundle"
    return "unknown"


def build_fbc_detail_row(fbc, lv, in_service):
    """Build one row for the per-version FBC detail table."""
    fv = fbc["per_version"].get(lv, {})
    ch = fv.get("channel") or "---"
    head = fv.get("latest_bundle") or "---"
    fv_present = sort_ocp_versions(
        fv.get("present_in", set()) & in_service,
    )
    fv_absent = sort_ocp_versions(fv.get("absent_from", set()))

    present_str = (
        ", ".join(fv_present) if fv_present else "(none)"
    )
    if fv_absent:
        absent_detail = [
            fmt_fbc_missing(fv.get("ocp_detail", {}), v)
            for v in fv_absent
        ]
        absent_str = ", ".join(absent_detail)
    else:
        absent_str = "---"

    return [lv, ch, f"`{head}`", present_str, absent_str]


def print_lifecycle_summary(item, in_service):
    """Print the lifecycle table and combined-coverage summary.

    Works for both rolling multi-version and agnostic operators.
    """
    headers = [
        "Version", "OCP Support (Lifecycle)", "Support Ends",
    ]
    rows = []
    for sv in item["supported_versions"]:
        if sv["ocp_compat"]:
            ocp_str = ", ".join(
                sort_ocp_versions(sv["ocp_compat"]),
            )
        else:
            ocp_str = "N/A"
        rows.append([sv["name"], ocp_str, sv["support_ends"]])
    print_table(headers, rows)
    print()

    has_any_lc = any(
        sv["ocp_compat"] for sv in item["supported_versions"]
    )
    covered = sort_ocp_versions(
        item["combined_compat"] & in_service,
    )
    lc_miss = sort_ocp_versions(item["lc_missing"])

    if not has_any_lc:
        print(
            "**Lifecycle:** N/A "
            "(no OCP compatibility data in lifecycle API)"
        )
    elif lc_miss:
        print(
            "**Lifecycle combined (in-service):** "
            f"{', '.join(covered)}  "
        )
        print(f"**Lifecycle MISSING:** {', '.join(lc_miss)}")
    else:
        print(
            "**Lifecycle combined (in-service):** "
            f"{', '.join(covered)} -- OK"
        )
    print()


def print_fbc_detail_table(item, in_service):
    """Print the per-version FBC detail table (no summary line)."""
    fbc = item["fbc"]
    headers = [
        "Version", "FBC Channel", "FBC Head",
        "Present In", "Missing From",
    ]
    rows = [
        build_fbc_detail_row(fbc, sv["name"], in_service)
        for sv in item["supported_versions"]
    ]
    print_table(headers, rows)
    print()


def print_fbc_summary(item, in_service):
    """Print the FBC table and combined-coverage summary.

    Works for both rolling multi-version and agnostic operators.
    """
    print_fbc_detail_table(item, in_service)

    fbc = item["fbc"]
    fbc_combined = sort_ocp_versions(
        fbc["combined_present"] & in_service,
    )
    fbc_miss = sort_ocp_versions(fbc["combined_missing"])
    fbc_str = (
        ", ".join(fbc_combined) if fbc_combined else "(none)"
    )
    if fbc_miss:
        print(f"**FBC combined (in-service):** {fbc_str}  ")
        print(f"**FBC MISSING:** {', '.join(fbc_miss)}")
    else:
        print(
            f"**FBC combined (in-service):** {fbc_str} -- OK"
        )
    print()


def report_operator_section(title, description, results,
                            in_service, report_fn):
    """Print a Markdown section for a group of operators.

    *report_fn(item, in_service)* is called for each item and must
    return ``True`` when the item has issues.  The total label is
    derived from *title* automatically.
    """
    print(f"## {title}")
    print()
    print(f"*{description}*")
    print()

    if not results:
        print("*(none)*")
        print()
        return

    issue_count = 0
    ok_count = 0
    for item in results:
        if report_fn(item, in_service):
            issue_count += 1
        else:
            ok_count += 1

    label = title.lower().replace(
        " operators", " operator(s)",
    )
    print("---")
    print()
    print(
        f"**Total:** {len(results)} {label} "
        f"({issue_count} with gaps, {ok_count} OK)"
    )
    print()


def print_report_header(title, in_service, all_in_service=None):
    """Print the standard Markdown report header."""
    print(f"# {title}")
    print()
    print(f"**Date:** {TODAY.strftime('%Y-%m-%d')}")
    print()
    if all_in_service is None:
        all_in_service = in_service
    all_list = ", ".join(sort_ocp_versions(all_in_service))
    print(f"**OpenShift versions in service:** {all_list}")
    if in_service != all_in_service:
        scoped = ", ".join(sort_ocp_versions(in_service))
        print(f"**Reporting on:** {scoped}")
    print()
    print("---")
    print()


def report_unmatched(all_fbc_packages, api_packages, fbc_catalogs):
    """Print FBC packages that have no lifecycle API entry."""
    unmatched = sorted(all_fbc_packages - api_packages)

    print("## Operators Without Lifecycle API Data")
    print()
    print(
        "*Packages present in FBC catalogs but not found "
        "in the Product Lifecycle API.*"
    )
    print()

    if not unmatched:
        print("*(none)*")
        print()
        return

    headers = ["Package", "Present in OCP Catalogs"]
    rows = []
    for pkg in unmatched:
        present_in = sort_ocp_versions([
            ver for ver, cat in fbc_catalogs.items()
            if pkg in cat
        ])
        rows.append([f"`{pkg}`", ", ".join(present_in)])

    print_table(headers, rows)
    print()
    print(
        f"**Total:** {len(unmatched)} "
        "package(s) without lifecycle API data"
    )
    print()


def get_ocp_effective_end_dates(products_data):
    """Build ``{ocp_ver: datetime}`` with each release's latest end date.

    Uses :func:`~shared.analysis.get_support_end_dt` to scan *all*
    support phases (including EUS Term 2 / Term 3) so the returned
    date represents the absolute latest point at which the OCP release
    is still under any form of support.
    """
    lookup = {}
    for ver_name, ver in iter_ocp_versions(products_data):
        if ver.get("type") == "End of life":
            continue
        end_dt, _ = get_support_end_dt(ver)
        if end_dt is not None:
            lookup[ver_name] = end_dt
    return lookup
