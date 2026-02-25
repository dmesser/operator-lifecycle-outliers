"""OCP version handling, bundle/channel matching, FBC analysis, and
product lifecycle helpers.

All functions here are pure (no I/O) except for the dependency on
``TODAY`` from :mod:`shared.data`.
"""

import calendar
import re
import sys
from datetime import datetime

from packaging.version import Version, InvalidVersion

from shared.data import TODAY, parse_ocp_compat

# ── OCP in-service version discovery ─────────────────────────────────────

OCP_PRODUCT_NAME = "OpenShift Container Platform"


def get_in_service_ocp_versions(products_data):
    """Extract in-service OCP minor versions from the lifecycle API data.

    Looks for the product named *OpenShift Container Platform 4* and
    returns the set of version names whose type is NOT ``End of life``.
    """
    in_service = set()
    for product in products_data.get("data", []):
        if product.get("name") != OCP_PRODUCT_NAME:
            continue
        for version in product.get("versions", []):
            if version["type"] != "End of life":
                in_service.add(version["name"])
        break
    if not in_service:
        raise SystemExit(
            "Fatal: Could not find any in-service versions for "
            f"'{OCP_PRODUCT_NAME}' in the API response."
        )
    return in_service


# ── Bundle version parsing ───────────────────────────────────────────────

_BUNDLE_VER_RE = re.compile(r"\.v?(\d+(?:\.\d+)+(?:[-._].+)?)\s*$")


def parse_bundle_version(bundle_name):
    """Extract a :class:`~packaging.version.Version` from a bundle name.

    The raw version string is located via regex, then normalised by
    ``packaging``.  Returns ``None`` when no valid version can be
    parsed.

    Examples::

        'web-terminal.v1.15.0'                → Version('1.15.0')
        'update-service-operator.v5.0.0'      → Version('5.0.0')
        'web-terminal.v1.10.0-0.1720402943.p' → Version('1.10.0')
        'custom-metrics-autoscaler.v2.18.1-1' → Version('2.18.1.post1')
    """
    match = _BUNDLE_VER_RE.search(bundle_name)
    if not match:
        return None
    raw = match.group(1)
    ver = _try_parse_version(raw)
    if ver is not None:
        return ver
    cleaned = re.sub(r"[-._](0\.\d+\.p|opr\.\d+)$", "", raw)
    if cleaned != raw:
        ver = _try_parse_version(cleaned)
        if ver is not None:
            return ver
    num_match = re.match(r"(\d+(?:\.\d+)+)", raw)
    if num_match:
        return _try_parse_version(num_match.group(1))
    return None


def _try_parse_version(text):
    """Return a ``Version`` or ``None``."""
    try:
        return Version(text)
    except InvalidVersion:
        return None


# ── Bundle / channel helpers ─────────────────────────────────────────────


def find_latest_bundle(bundles):
    """Return the bundle name with the highest version.

    Pre-release / dev bundles are deprioritised so that official
    releases are preferred when available.
    """
    if not bundles:
        return None
    scored = []
    for bnd in bundles:
        ver = parse_bundle_version(bnd)
        if ver is None:
            continue
        scored.append(
            (ver.is_prerelease or ver.is_devrelease, ver, bnd),
        )
    if not scored:
        return bundles[-1]
    scored.sort(
        key=lambda t: (not t[0], t[1]), reverse=True,
    )
    return scored[0][2]


def _fallback_channel_match(channels, default_ch, lv_major, lv_minor):
    """Strategy 3: search generic channels for version-matching bundles."""
    major_only = lv_minor is None

    seen = set()
    candidates = []
    for cname in [default_ch, "stable", "fast"]:
        if cname and cname in channels and cname not in seen:
            candidates.append(cname)
            seen.add(cname)
    for cname in channels:
        if (cname not in seen
                and "preview" not in cname.lower()
                and "candidate" not in cname.lower()):
            candidates.append(cname)
            seen.add(cname)

    for ch_name in candidates:
        filtered = []
        for bnd in channels[ch_name]:
            ver = parse_bundle_version(bnd)
            if ver is None:
                continue
            if major_only and ver.major == lv_major:
                filtered.append(bnd)
            elif (not major_only
                  and ver.major == lv_major
                  and ver.minor == lv_minor):
                filtered.append(bnd)
        if filtered:
            return ch_name, filtered

    return None, []


def match_lifecycle_to_channel(pkg_data, lifecycle_version):
    """Find the FBC channel and matching bundles for a lifecycle version.

    Applies heuristics in decreasing specificity:

    1. Exact channel name patterns.
    2. Suffix matching on channel names.
    3. Fall back to generic channels and filter by bundle version.

    Returns ``(channel_name, [bundle_names])`` or ``(None, [])``.
    """
    lv = lifecycle_version.strip()
    channels = pkg_data["channels"]

    parts = lv.split(".")
    try:
        lv_major = int(parts[0])
    except (ValueError, IndexError):
        return None, []
    lv_minor = (
        int(parts[1])
        if len(parts) >= 2 and parts[1].isdigit() else None
    )

    exact = [
        f"stable-v{lv}", f"stable-{lv}", f"v{lv}", f"v{lv}.x",
        f"{lv}.x", lv, f"stable-{lv}-cluster-scoped",
    ]
    if lv_minor is None:
        exact.append(f"{lv_major}.x")
    for pattern in exact:
        if pattern in channels:
            return pattern, channels[pattern]

    suffixes = [f"-v{lv}", f"-{lv}", f"-{lv}.x", f"-v{lv}.x"]
    if lv_minor is not None:
        suffixes += [
            f"-{lv}-cluster-scoped",
            f"-v{lv}-cluster-scoped",
        ]
    for ch in channels:
        for sfx in suffixes:
            if ch.endswith(sfx):
                return ch, channels[ch]

    return _fallback_channel_match(
        channels, pkg_data.get("default_channel"),
        lv_major, lv_minor,
    )


# ── FBC coverage analysis ───────────────────────────────────────────────


def _collect_global_bundles(fbc_catalogs, pkg_name, lv):
    """Scan all catalogs for bundles matching the lifecycle version."""
    all_bundles = []
    best_channel = None
    for ocp_ver in sorted(fbc_catalogs):
        cat = fbc_catalogs[ocp_ver]
        if pkg_name not in cat:
            continue
        ch, bundles = match_lifecycle_to_channel(cat[pkg_name], lv)
        if ch:
            best_channel = best_channel or ch
            all_bundles.extend(bundles)
    return best_channel, all_bundles


def _analyze_version_coverage(fbc_catalogs, pkg_name, lv, in_service):
    """Analyse FBC coverage for one lifecycle version across catalogs.

    Returns a dict with channel, latest_bundle, present_in,
    absent_from, has_bundle, and per-OCP ocp_detail.
    ``has_bundle`` includes OCP versions that have *any* matching
    bundle (even if not the global latest).
    """
    best_channel, all_bundles = _collect_global_bundles(
        fbc_catalogs, pkg_name, lv,
    )
    latest = find_latest_bundle(all_bundles)
    ocp_detail = {}
    present_in = set()
    absent_from = set()
    has_bundle = set()

    for ocp_ver in in_service:
        detail, is_present = _classify_ocp_ver(
            fbc_catalogs, pkg_name, lv, ocp_ver, latest,
        )
        ocp_detail[ocp_ver] = detail
        if is_present:
            present_in.add(ocp_ver)
            has_bundle.add(ocp_ver)
        else:
            absent_from.add(ocp_ver)
            if detail.get("status") == "outdated":
                has_bundle.add(ocp_ver)

    return {
        "channel": best_channel,
        "latest_bundle": latest,
        "present_in": present_in,
        "absent_from": absent_from,
        "has_bundle": has_bundle,
        "ocp_detail": ocp_detail,
    }


def _classify_ocp_ver(fbc_catalogs, pkg_name, lv, ocp_ver, latest):
    """Return ``(detail_dict, is_present)`` for one OCP version."""
    if ocp_ver not in fbc_catalogs:
        return {"status": "no_catalog"}, False

    cat = fbc_catalogs[ocp_ver]
    if pkg_name not in cat:
        return {"status": "no_package"}, False

    ch, bundles = match_lifecycle_to_channel(cat[pkg_name], lv)
    if not ch:
        return {"status": "no_channel"}, False

    local_latest = find_latest_bundle(bundles)
    if latest and latest in bundles:
        return {
            "status": "latest", "channel": ch, "bundle": latest,
        }, True

    return {
        "status": "outdated", "channel": ch,
        "bundle": local_latest,
    }, False


def analyze_fbc_coverage(fbc_catalogs, pkg_name,
                         supported_versions, in_service,
                         strict=True):
    """Check FBC presence for each lifecycle version across catalogs.

    When *strict* is ``True`` (rolling-stream default) an OCP catalog
    is only counted as covered if it contains the **exact latest
    bundle** for a version line.  When ``False`` (platform-agnostic)
    any matching bundle — even an older one — is sufficient.

    *fbc_catalogs* is ``{ocp_version: load_fbc_catalog() result}``.
    *supported_versions* is the list of enriched lifecycle version dicts
    (must have a ``"name"`` key with the major.minor version string).
    """
    per_version = {}
    combined_present = set()

    for sv in supported_versions:
        result = _analyze_version_coverage(
            fbc_catalogs, pkg_name, sv["name"], in_service,
        )
        if strict:
            combined_present |= result["present_in"]
        else:
            combined_present |= result["has_bundle"]
        per_version[sv["name"]] = result

    return {
        "per_version": per_version,
        "combined_present": combined_present,
        "combined_missing": in_service - combined_present,
    }


def try_parse_date(date_str):
    """Try to parse an ISO date string.  Returns *datetime* or *None*."""
    if not date_str or date_str == "N/A":
        return None
    try:
        return datetime.fromisoformat(
            date_str.replace("Z", "+00:00"),
        )
    except (ValueError, TypeError):
        return None


def is_version_currently_supported(version_entry):
    """Determine whether a product version is still under support.

    A version is supported if ANY of its support phases has an end date
    that is either still in the future or expressed as an open-ended
    string (e.g. ``"Release of 1.9"``).
    """
    phases_to_check = [
        "Extended update support Term 3",
        "Extended update support Term 2",
        "Extended update support",
        "Maintenance support",
        "Full support",
    ]
    for phase in version_entry.get("phases", []):
        if phase["name"] not in phases_to_check:
            continue
        end_date_str = phase.get("end_date")
        if not end_date_str or end_date_str == "N/A":
            continue
        parsed = try_parse_date(end_date_str)
        if parsed is not None:
            if parsed > TODAY:
                return True
        else:
            return True
    return False


def get_support_end_dt(version_entry):
    """Return ``(latest_end_datetime | None, has_open_ended_bool)``."""
    best_dt = None
    has_open = False
    for phase in version_entry.get("phases", []):
        pname = phase["name"]
        if not (pname.startswith("Full")
                or pname.startswith("Maintenance")
                or pname.startswith("Extended")):
            continue
        end_str = phase.get("end_date", "")
        if not end_str or end_str == "N/A":
            continue
        parsed = try_parse_date(end_str)
        if parsed is not None:
            if best_dt is None or parsed > best_dt:
                best_dt = parsed
        else:
            has_open = True
    return best_dt, has_open


def get_support_end_summary(version_entry):
    """Return a human-readable summary of the latest support end date."""
    end_dt, has_open = get_support_end_dt(version_entry)
    if has_open:
        for phase in version_entry.get("phases", []):
            pname = phase["name"]
            if not (pname.startswith("Full")
                    or pname.startswith("Maintenance")
                    or pname.startswith("Extended")):
                continue
            end_str = phase.get("end_date", "")
            if end_str and try_parse_date(end_str) is None:
                return end_str
    if end_dt:
        return end_dt.strftime("%Y-%m-%d")
    return "unknown"


def collect_products_by_tier(products_data, all_fbc_packages, tier):
    """Identify operators of a given lifecycle *tier* from the API data.

    Returns a dict keyed by package name::

        {
            "pkg_name": {
                "product_name": "Human Name",
                "versions": [<enriched version dicts>],
            },
            ...
        }
    """
    products = {}
    for product in products_data.get("data", []):
        pkg = product.get("package")
        if not pkg or pkg not in all_fbc_packages:
            continue
        tier_versions = [
            v for v in product.get("versions", [])
            if v.get("tier") == tier
        ]
        if not tier_versions:
            continue

        enriched = []
        for ver in tier_versions:
            compat = parse_ocp_compat(
                ver.get("openshift_compatibility"),
            )
            end_dt, end_open = get_support_end_dt(ver)
            enriched.append({
                "name": ver["name"],
                "ocp_compat": compat,
                "supported": is_version_currently_supported(ver),
                "support_ends": get_support_end_summary(ver),
                "support_end_dt": end_dt,
                "support_end_open": end_open,
            })
        if not enriched:
            continue

        if pkg not in products:
            products[pkg] = {
                "product_name": product["name"],
                "versions": enriched,
            }
    return products


def analyze_operators(products, fbc_catalogs, in_service,
                      strict_fbc=True):
    """Run FBC and lifecycle analysis for operators of any tier.

    When *strict_fbc* is ``True`` (rolling-stream) the FBC check
    requires the exact latest bundle in each catalog.  When ``False``
    (platform-agnostic) any matching bundle counts as covered.

    Returns a list of result dicts with combined coverage and gap
    indicators.  Each result contains ``supported_versions``,
    ``combined_compat``, ``lc_missing``, ``fbc``, and ``has_gap``.
    Single-version items also include ``latest_version``,
    ``ocp_compat``, and ``support_ends`` for convenience.
    """
    results = []
    for pkg in sorted(products):
        info = products[pkg]
        supported = [
            v for v in info["versions"] if v["supported"]
        ]
        if not supported:
            continue

        combined_compat = set()
        for sv in supported:
            combined_compat |= sv["ocp_compat"]

        lc_missing = in_service - combined_compat
        fbc = analyze_fbc_coverage(
            fbc_catalogs, pkg, supported, in_service,
            strict=strict_fbc,
        )

        entry = {
            "pkg": pkg,
            "product_name": info["product_name"],
            "supported_versions": supported,
            "combined_compat": combined_compat,
            "lc_missing": lc_missing,
            "fbc": fbc,
            "has_gap": bool(lc_missing)
            or bool(fbc["combined_missing"]),
        }
        if len(supported) == 1:
            entry["latest_version"] = supported[0]["name"]
            entry["ocp_compat"] = supported[0]["ocp_compat"]
            entry["support_ends"] = supported[0]["support_ends"]

        results.append(entry)
    return results


def collect_api_packages(products_data):
    """Return the set of all package names from the lifecycle API."""
    return {
        product["package"]
        for product in products_data.get("data", [])
        if product.get("package")
    }


_PHASE_KEY_MAP = {
    "Full support": "full_end",
    "Maintenance support": "maint_end",
    "Extended update support": "eus_end",
}


def iter_ocp_versions(products_data):
    """Yield ``(version_name, version_obj)`` for each OCP 4 version."""
    for product in products_data.get("data", []):
        if product.get("name") != OCP_PRODUCT_NAME:
            continue
        for ver in product.get("versions", []):
            yield ver.get("name", ""), ver
        break


def _build_ocp_date_lookup(products_data):
    """Build ``{version: {ga, full_end, maint_end, eus_end}}`` from OCP."""
    lookup = {}
    for ver_name, ver in iter_ocp_versions(products_data):
        info = {}
        for phase in ver.get("phases", []):
            pname = phase.get("name", "")
            if (pname == "Full support"
                    and phase.get("start_date_format") == "date"):
                parsed = try_parse_date(phase["start_date"])
                if parsed:
                    info["ga"] = parsed
            key = _PHASE_KEY_MAP.get(pname)
            if key and phase.get("end_date_format") == "date":
                parsed = try_parse_date(phase["end_date"])
                if parsed:
                    info[key] = parsed
        if info:
            lookup[ver_name] = info
    return lookup


def _add_months(dt, months):
    """Add *months* calendar months to *dt*, clamping to month-end."""
    month = dt.month - 1 + months
    year = dt.year + month // 12
    month = month % 12 + 1
    day = min(dt.day, calendar.monthrange(year, month)[1])
    return dt.replace(year=year, month=month, day=day)


def _get_version_ga(version_obj):
    """Extract a version's GA date from its phases."""
    for phase in version_obj.get("phases", []):
        if phase["name"] == "Full support":
            parsed = try_parse_date(phase.get("start_date", ""))
            if parsed:
                return parsed
    for phase in version_obj.get("phases", []):
        if phase["name"] == "General availability":
            parsed = try_parse_date(phase.get("end_date", ""))
            if parsed:
                return parsed
    return None


def _build_product_version_dates(product):
    """Build ``{version_name: ga_datetime}`` for a product."""
    result = {}
    for ver in product.get("versions", []):
        ga = _get_version_ga(ver)
        if ga:
            result[ver["name"]] = ga
    return result


def _parse_cadence(cadence_str):
    """Parse a ``release_cadence`` string into months or ``None``."""
    if not cadence_str:
        return None
    text = cadence_str.strip().lower()
    if text in ("not specified", ""):
        return None
    match = re.match(r"(\d+)\s*(months?|years?)", text)
    if match:
        val = int(match.group(1))
        return val * 12 if match.group(2).startswith("year") else val
    return None


def _try_parse_ver(name):
    """Try to parse a version string, handling ``.x`` suffixes."""
    try:
        return Version(name)
    except InvalidVersion:
        cleaned = re.sub(r"\.x$", ".0", name)
        try:
            return Version(cleaned)
        except InvalidVersion:
            return None


def _lookup_version_ga(ver_name, ver_dates, cadence_months):
    """Look up or estimate the GA date for *ver_name*.

    Falls back to cadence-based estimation from the latest known
    prior version if it is exactly one minor or patch bump behind.
    """
    if ver_name in ver_dates:
        return ver_dates[ver_name]
    if not cadence_months:
        return None
    target = _try_parse_ver(ver_name)
    if target is None:
        return None
    prev_ver, prev_ga = _find_latest_prior(target, ver_dates)
    if prev_ver is None:
        return None
    if target.major != prev_ver.major:
        return None
    minor_diff = target.minor - prev_ver.minor
    is_next = (minor_diff == 1
               or (minor_diff == 0
                   and target.micro - prev_ver.micro == 1))
    return _add_months(prev_ga, cadence_months) if is_next else None


def _find_latest_prior(target, ver_dates):
    """Return ``(Version, ga_datetime)`` for the latest version before *target*."""
    best_ver, best_ga = None, None
    for vname, ga in ver_dates.items():
        parsed = _try_parse_ver(vname)
        if parsed is not None and parsed < target:
            if best_ver is None or parsed > best_ver:
                best_ver, best_ga = parsed, ga
    return best_ver, best_ga


def _find_next_version_ga(current_name, ver_dates, cadence_months):
    """Return the GA date of the version immediately after *current_name*."""
    current = _try_parse_ver(current_name)
    if current is None:
        return None
    after = []
    for vname, ga in ver_dates.items():
        parsed = _try_parse_ver(vname)
        if parsed is not None and parsed > current:
            after.append((parsed, ga))
    if after:
        after.sort(key=lambda x: x[0])
        return after[0][1]
    current_ga = ver_dates.get(current_name)
    if current_ga and cadence_months:
        return _add_months(current_ga, cadence_months)
    return None


def _get_ocp_cadence(products_data):
    """Return the OCP release cadence string from the API data."""
    for product in products_data.get("data", []):
        name = product.get("name", "")
        if name in (OCP_PRODUCT_NAME, "OpenShift Container Platform"):
            cadence = product.get("release_cadence", "")
            if cadence:
                return cadence
    return ""


def _build_product_index(products_data):
    """Build ``{lowercase_name: {"ver_dates": {…}, "cadence": N}}``."""
    index = {}
    for product in products_data.get("data", []):
        name = product.get("name", "")
        if not name:
            continue
        ver_dates = _build_product_version_dates(product)
        cadence = _parse_cadence(product.get("release_cadence", ""))
        index[name.lower()] = {
            "ver_dates": ver_dates, "cadence": cadence,
        }
    return index


def _find_product_by_ref(name_ref, product_index):
    """Find a product by name reference (exact / substring / acronym)."""
    ref = name_ref.lower().strip()
    if ref in product_index:
        return product_index[ref]
    best, best_len = None, float("inf")
    for name, entry in product_index.items():
        if ref in name and len(name) < best_len:
            best, best_len = entry, len(name)
    if best is not None:
        return best
    ref_compact = ref.replace(" ", "")
    for name, entry in product_index.items():
        words = name.split()
        if len(words) >= 2:
            acronym = "".join(w[0] for w in words)
            if acronym in (ref, ref_compact):
                return entry
    return None


_FREEFORM_DATE_FORMATS = [
    "%d %B %Y", "%d %b %Y",
    "%B %d, %Y", "%b %d, %Y",
    "%B %d %Y", "%b %d %Y",
]


def _try_parse_freeform_date(text):
    """Try to parse a free-form date like ``1 August 2025``."""
    for fmt in _FREEFORM_DATE_FORMATS:
        try:
            return datetime.strptime(text.strip(), fmt)
        except ValueError:
            pass
    return None


# OCP-specific patterns (checked first)
_RE_END_OF_OCP_PHASE = re.compile(
    r"(?i)end\s+of\s+OCP\s+(4\.\d+)\s+(full|maintenance)\s+support",
)
_RE_END_OF_OCP_BARE = re.compile(
    r"(?i)end\s+of\s+OCP\s+(4\.\d+)\b",
)
_RE_SUPPORT_ENDS = re.compile(
    r"(?i)(4\.\d+)\s+(full|maintenance)\s+support\s+ends",
)
_RE_GA_OF_PLUS_MONTHS = re.compile(
    r"(?i)GA\s+of\s+(4\.\d+)\s*\+\s*(\d+)\s*months?",
)
_RE_VER_GA_PLUS_MONTHS = re.compile(
    r"(?i)(4\.\d+)\s+GA\s*\+\s*(\d+)\s*months?",
)
_RE_VER_PLUS_MONTHS = re.compile(
    r"(?i)\b(4\.\d+)\s*\+\s*(\d+)\s*months?",
)
_RE_WITH_RELEASE = re.compile(
    r"(?i)(?:with\s+(?:the\s+)?)?release\s+of\s+(4\.\d+)",
)

# Cross-product: "Release of <ProductName> X.Y [+ N months]"
_RE_RELEASE_OF_NAMED = re.compile(
    r"(?i)release\s+of\s+((?:[a-zA-Z][\w-]*\s+)+)"
    r"(\d+\.\d+(?:\.\d+)?)"
    r"(?:\s*\+\s*(\d+)\s*months?)?",
)

# "At <ProductName> X.Y GA"
_RE_AT_PRODUCT_GA = re.compile(
    r"(?i)at\s+((?:[a-zA-Z][\w-]*\s+)+)"
    r"(\d+\.\d+(?:\.\d+)?)\s+GA",
)

# Self-referential: "[until|with [the]] release [of] X.Y [+ N months]"
_RE_RELEASE_OF_VER = re.compile(
    r"(?i)(?:(?:until|with(?:\s+the)?)\s+)?release\s*(?:of\s+)?"
    r"(\d+\.\d+(?:\.\d+)?)"
    r"(?:\s*\+\s*(\d+)\s*months?)?",
)

# "GA of X.Y + N months" for any version (non-OCP fallback)
_RE_GA_OF_ANY_PLUS = re.compile(
    r"(?i)GA\s+of\s+(\d+\.\d+(?:\.\d+)?)\s*\+\s*(\d+)\s*months?",
)

# "Next release [of <Product>] [+ N months] [OR <fallback-date>]"
_RE_NEXT_RELEASE = re.compile(
    r"(?i)next\s+release(?:\s+of\s+(.+?))?"
    r"(?:\s*\+\s*(\d+)\s*months?)?"
    r"(?:\s+OR\s+(.+))?$",
)


def _fmt_iso(dt):
    """Format a datetime as an ISO date string for the lifecycle API."""
    return dt.strftime("%Y-%m-%dT%H:%M:%S.000Z")


def _resolve_phase_end(m, ctx):
    """Resolve ``End of OCP 4.X <phase> support`` or ``4.X <phase> ends``."""
    ver, phase = m.group(1), m.group(2).lower()
    key = "full_end" if phase == "full" else "maint_end"
    return ctx["ocp_dates"].get(ver, {}).get(key)


def _resolve_bare_end(m, ctx):
    """Resolve ``End of OCP 4.X`` (no phase qualifier)."""
    return ctx["ocp_dates"].get(m.group(1), {}).get("maint_end")


def _resolve_ga_plus(m, ctx):
    """Resolve ``GA of 4.X + N months`` (with future OCP estimation)."""
    ver = m.group(1)
    ga = ctx["ocp_dates"].get(ver, {}).get("ga")
    if not ga:
        ga = _lookup_version_ga(
            ver, ctx["ocp_ver_dates"], ctx["ocp_cadence"],
        )
    return _add_months(ga, int(m.group(2))) if ga else None


def _resolve_release(m, ctx):
    """Resolve ``with (the) release of 4.X`` (with future estimation)."""
    ver = m.group(1)
    ga = ctx["ocp_dates"].get(ver, {}).get("ga")
    if ga:
        return ga
    return _lookup_version_ga(
        ver, ctx["ocp_ver_dates"], ctx["ocp_cadence"],
    )


def _resolve_named_release(m, ctx):
    """Resolve ``Release of <Product> X.Y [+ N months]``."""
    name_ref = m.group(1).strip()
    ver, months = m.group(2), int(m.group(3)) if m.group(3) else 0
    entry = _find_product_by_ref(name_ref, ctx["product_index"])
    if entry:
        ga = _lookup_version_ga(
            ver, entry["ver_dates"], entry["cadence"],
        )
        if ga:
            return _add_months(ga, months) if months else ga
    ga = _lookup_version_ga(
        ver, ctx["self_ver_dates"], ctx["self_cadence"],
    )
    if ga:
        return _add_months(ga, months) if months else ga
    return None


def _resolve_at_ga(m, ctx):
    """Resolve ``At <Product> X.Y GA``."""
    name_ref = m.group(1).strip()
    ver = m.group(2)
    entry = _find_product_by_ref(name_ref, ctx["product_index"])
    if entry:
        ga = _lookup_version_ga(
            ver, entry["ver_dates"], entry["cadence"],
        )
        if ga:
            return ga
    return _lookup_version_ga(
        ver, ctx["self_ver_dates"], ctx["self_cadence"],
    )


def _resolve_self_release(m, ctx):
    """Resolve ``Release [of] X.Y [+ N months]`` (self-referential)."""
    ver, months = m.group(1), int(m.group(2)) if m.group(2) else 0
    ga = _lookup_version_ga(
        ver, ctx["self_ver_dates"], ctx["self_cadence"],
    )
    if ga:
        return _add_months(ga, months) if months else ga
    return None


def _resolve_self_ga_plus(m, ctx):
    """Resolve ``GA of X.Y + N months`` (non-OCP fallback)."""
    ver, months = m.group(1), int(m.group(2))
    ga = _lookup_version_ga(
        ver, ctx["self_ver_dates"], ctx["self_cadence"],
    )
    return _add_months(ga, months) if ga else None


def _resolve_next_release(m, ctx):
    """Resolve ``Next release [of …] [+ N months] [OR <date>]``."""
    months = int(m.group(2)) if m.group(2) else 0
    fallback_str = m.group(3)
    ga = _find_next_version_ga(
        ctx["current_version"],
        ctx["self_ver_dates"],
        ctx["self_cadence"],
    )
    if ga:
        return _add_months(ga, months) if months else ga
    if fallback_str:
        parsed = _try_parse_freeform_date(fallback_str)
        if parsed:
            return parsed
    return None


_RESOLVE_RULES = [
    # OCP-specific (highest priority)
    (_RE_END_OF_OCP_PHASE,  _resolve_phase_end),
    (_RE_SUPPORT_ENDS,      _resolve_phase_end),
    (_RE_END_OF_OCP_BARE,   _resolve_bare_end),
    (_RE_GA_OF_PLUS_MONTHS, _resolve_ga_plus),
    (_RE_VER_GA_PLUS_MONTHS, _resolve_ga_plus),
    (_RE_VER_PLUS_MONTHS,   _resolve_ga_plus),
    (_RE_WITH_RELEASE,      _resolve_release),
    # Cross-product named references
    (_RE_RELEASE_OF_NAMED,  _resolve_named_release),
    (_RE_AT_PRODUCT_GA,     _resolve_at_ga),
    # Self-referential product version references
    (_RE_RELEASE_OF_VER,    _resolve_self_release),
    (_RE_GA_OF_ANY_PLUS,    _resolve_self_ga_plus),
    # Next release
    (_RE_NEXT_RELEASE,      _resolve_next_release),
]


def _resolve_single_date(date_str, ctx):
    """Try to resolve a free-text date string to an ISO date.

    Returns the ISO date string if resolved, otherwise the original string.
    Patterns are checked from most specific to least specific.
    """
    stripped = date_str.strip()
    for pattern, handler in _RESOLVE_RULES:
        m = pattern.search(stripped)
        if m:
            result = handler(m, ctx)
            if result is not None:
                return _fmt_iso(result)
    return date_str


def _resolve_phase_dates(version_obj, ctx):
    """Try to resolve string-format dates in every phase of *version_obj*.

    Returns ``(resolved_count, [unresolved_strings])``.
    """
    resolved = 0
    missed = []
    for phase in version_obj.get("phases", []):
        for field, fmt_field in (
            ("start_date", "start_date_format"),
            ("end_date", "end_date_format"),
        ):
            if phase.get(fmt_field) != "string":
                continue
            original = phase.get(field, "")
            if not original or original.strip() == "N/A":
                continue
            result = _resolve_single_date(original, ctx)
            if result != original:
                phase[field] = result
                phase[fmt_field] = "date"
                resolved += 1
            else:
                missed.append(original)
    return resolved, missed


def resolve_product_dates(products_data):
    """Replace free-text phase dates with resolved ISO dates in-place.

    Walks every product / version / phase and resolves ``start_date`` and
    ``end_date`` fields whose corresponding ``*_date_format`` is
    ``"string"``.  Prints a summary to stderr.
    """
    ocp_dates = _build_ocp_date_lookup(products_data)
    base_ctx = {
        "ocp_dates": ocp_dates,
        "ocp_ver_dates": {
            v: d["ga"] for v, d in ocp_dates.items() if "ga" in d
        },
        "ocp_cadence": _parse_cadence(_get_ocp_cadence(products_data)),
        "product_index": _build_product_index(products_data),
    }
    resolved_count = 0
    unresolved = []
    for product in products_data.get("data", []):
        self_dates = _build_product_version_dates(product)
        cadence = _parse_cadence(product.get("release_cadence", ""))
        for ver in product.get("versions", []):
            ctx = {
                **base_ctx,
                "self_ver_dates": self_dates,
                "self_cadence": cadence,
                "current_version": ver.get("name", ""),
            }
            count, missed = _resolve_phase_dates(ver, ctx)
            resolved_count += count
            unresolved.extend(missed)
    print(
        f"Date resolution: {resolved_count} resolved, "
        f"{len(unresolved)} unresolved",
        file=sys.stderr,
    )
    if unresolved:
        for entry in sorted(set(unresolved)):
            print(f"  unresolved: {entry}", file=sys.stderr)
