"""Data loading, caching, FBC refresh, and CLI helpers.

This module owns all I/O-related functions (API calls, file reads,
``opm`` invocations) as well as simple OCP-version utilities that are
needed *before* the heavier analysis functions in ``analysis.py``.
"""

import json
import os
import shutil
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

# ── Constants ────────────────────────────────────────────────────────────

TODAY = datetime.now(timezone.utc)

PRODUCTS_API_URL = (
    "https://access.redhat.com/product-life-cycles/api/v1/products"
)
PRODUCTS_API_MAX_RETRIES = 5
PRODUCTS_API_INITIAL_BACKOFF = 2  # seconds

PRODUCTS_CACHE_FILE = "product-lifecycle-data.json"

FBC_REGISTRY = "registry.redhat.io/redhat/redhat-operator-index"
FBC_MAX_AGE_HOURS = 24
DEFAULT_OPM_PARALLELISM = 3


# ── Simple OCP-version utilities (no analysis imports) ───────────────────


def parse_ocp_compat(compat_str):
    """Parse an ``openshift_compatibility`` string into a set of versions."""
    if not compat_str or compat_str == "N/A":
        return set()
    return {v.strip() for v in compat_str.split(",") if v.strip()}


def sort_ocp_versions(versions):
    """Sort OCP version strings numerically (e.g. 4.12 < 4.14 < 4.21)."""
    return sorted(
        versions, key=lambda x: [int(p) for p in x.split(".")],
    )


def _ocp_minor(ver_str):
    """Extract the minor component from a ``4.XX`` version string."""
    parts = ver_str.split(".")
    return int(parts[1]) if len(parts) >= 2 else 0


def filter_ocp_range(versions, min_ocp=None, max_ocp=None):
    """Return only OCP versions within ``[min_ocp, max_ocp]``.

    Both bounds are inclusive.  ``None`` means no bound.
    """
    lo = _ocp_minor(min_ocp) if min_ocp else 0
    hi = _ocp_minor(max_ocp) if max_ocp else 9999
    return {v for v in versions if lo <= _ocp_minor(v) <= hi}


# ── Product Lifecycle API ────────────────────────────────────────────────


def fetch_products_from_api():
    """Fetch product lifecycle data from the Red Hat Product Life Cycle API.

    Uses ``requests`` with automatic retry (exponential backoff) on
    transient HTTP errors (429, 500, 502, 503, 504) and connection
    failures.

    Returns the parsed JSON (a dict with a ``'data'`` key).
    """
    retry_strategy = Retry(
        total=PRODUCTS_API_MAX_RETRIES,
        backoff_factor=PRODUCTS_API_INITIAL_BACKOFF,
        status_forcelist=[429, 500, 502, 503, 504],
        raise_on_status=False,
    )
    adapter = HTTPAdapter(max_retries=retry_strategy)
    session = requests.Session()
    session.mount("https://", adapter)
    session.mount("http://", adapter)

    print(
        "  Fetching product lifecycle data…",
        end="", flush=True, file=sys.stderr,
    )
    try:
        resp = session.get(
            PRODUCTS_API_URL,
            headers={"Accept": "application/json"},
            timeout=120,
        )
        resp.raise_for_status()
    except requests.exceptions.RequestException as exc:
        print(" FAILED", file=sys.stderr)
        raise SystemExit(
            "Fatal: Product Life Cycle API request "
            f"failed – {exc}"
        ) from exc

    print(" OK", file=sys.stderr)
    return resp.json()


def load_or_fetch_products(no_refresh, data_dir):
    """Return product lifecycle data, using a local cache when fresh.

    Reads from *PRODUCTS_CACHE_FILE* if it exists and is younger than
    ``FBC_MAX_AGE_HOURS``.  Otherwise fetches from the API and writes
    the result to the cache file.  When *no_refresh* is ``True`` the
    API is never called and only the cache (if present) is used.
    """
    cache = os.path.join(data_dir, PRODUCTS_CACHE_FILE)
    cache_fresh = (
        os.path.exists(cache)
        and not fbc_needs_refresh(cache)
    )

    if cache_fresh or no_refresh:
        if os.path.exists(cache):
            print(
                f"  Using cached {PRODUCTS_CACHE_FILE}",
                file=sys.stderr,
            )
            with open(cache, encoding="utf-8") as fh:
                return json.load(fh)
        if no_refresh:
            raise SystemExit(
                f"Fatal: --no-refresh but {PRODUCTS_CACHE_FILE}"
                " does not exist."
            )

    data = fetch_products_from_api()
    with open(cache, "w", encoding="utf-8") as fh:
        json.dump(data, fh)
    return data


# ── FBC catalog loading ──────────────────────────────────────────────────


def load_fbc_catalog(path):
    """Parse an FBC catalog export, extracting package/channel info.

    FBC files are concatenated pretty-printed JSON objects.  We use
    ``json.JSONDecoder.raw_decode`` to parse them incrementally.

    Returns a dict keyed by package name::

        {
            "pkg_name": {
                "default_channel": "stable",
                "channels": {
                    "stable-v1.2": ["pkg.v1.2.0", "pkg.v1.2.1", ...],
                    ...
                }
            },
            ...
        }
    """
    packages = {}
    with open(path, encoding="utf-8") as fobj:
        content = fobj.read()
    decoder = json.JSONDecoder()
    idx = 0
    length = len(content)
    while idx < length:
        while idx < length and content[idx] in " \t\n\r":
            idx += 1
        if idx >= length:
            break
        obj, end_idx = decoder.raw_decode(content, idx)
        schema = obj.get("schema")
        if schema == "olm.package":
            name = obj["name"]
            packages.setdefault(
                name, {"default_channel": None, "channels": {}},
            )
            packages[name]["default_channel"] = obj.get(
                "defaultChannel",
            )
        elif schema == "olm.channel":
            pkg = obj["package"]
            packages.setdefault(
                pkg, {"default_channel": None, "channels": {}},
            )
            packages[pkg]["channels"][obj["name"]] = [
                e["name"] for e in obj.get("entries", [])
            ]
        idx = end_idx
    return packages


def load_fbc_catalogs(in_service, data_dir):
    """Load FBC catalog files from disk for in-service OCP versions.

    Returns ``(fbc_catalogs, all_fbc_packages)`` where *fbc_catalogs*
    maps OCP version strings to catalog dicts and *all_fbc_packages* is
    the union of all package names across catalogs.
    """
    fbc_catalogs = {}
    all_fbc_packages = set()
    for ocp_ver in sort_ocp_versions(in_service):
        fname = f"redhat-operator-index-v{ocp_ver}.json"
        fpath = os.path.join(data_dir, fname)
        if not os.path.exists(fpath):
            continue
        print(
            f"  Loading FBC catalog {fname}…",
            flush=True, file=sys.stderr,
        )
        catalog = load_fbc_catalog(fpath)
        fbc_catalogs[ocp_ver] = catalog
        all_fbc_packages |= set(catalog.keys())
    print(file=sys.stderr)
    return fbc_catalogs, all_fbc_packages


# ── opm / FBC refresh ───────────────────────────────────────────────────


def find_opm(cli_path=None):
    """Locate the ``opm`` binary.

    Checks *cli_path* first, then falls back to ``$PATH`` discovery.
    Returns the resolved path or ``None``.
    """
    if cli_path:
        if os.path.isfile(cli_path) and os.access(cli_path, os.X_OK):
            return cli_path
        print(
            f"  Warning: --opm-path not executable: {cli_path}",
            file=sys.stderr,
        )
        return None
    return shutil.which("opm")


def fbc_needs_refresh(fpath):
    """Return ``True`` if *fpath* is missing or older than the max age."""
    if not os.path.exists(fpath):
        return True
    mtime = datetime.fromtimestamp(
        os.path.getmtime(fpath), tz=timezone.utc,
    )
    return (TODAY - mtime) > timedelta(hours=FBC_MAX_AGE_HOURS)


def _fetch_single_fbc(opm_path, ocp_version, fpath):
    """Run ``opm render`` for one OCP version.

    Writes to a temporary file and atomically replaces on success.
    Returns ``(ocp_version, success_bool, error_message)``.
    """
    image = f"{FBC_REGISTRY}:v{ocp_version}"
    tmp = fpath + ".tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as out:
            proc = subprocess.run(
                [opm_path, "render", image, "--migrate"],
                stdout=out,
                stderr=subprocess.PIPE,
                timeout=900,
                check=False,
            )
        if proc.returncode != 0:
            err = proc.stderr.decode(
                "utf-8", errors="replace",
            ).strip()[:200]
            return ocp_version, False, err
        os.replace(tmp, fpath)
        return ocp_version, True, ""
    except subprocess.TimeoutExpired:
        return ocp_version, False, "timed out (900s)"
    except OSError as exc:
        return ocp_version, False, str(exc)
    finally:
        try:
            os.unlink(tmp)
        except OSError:
            pass


def refresh_fbc_catalogs(in_service, opm_path, parallelism, data_dir):
    """Fetch FBC catalogs for in-service versions older than max age."""
    to_fetch = []
    for ocp_ver in sort_ocp_versions(in_service):
        fname = f"redhat-operator-index-v{ocp_ver}.json"
        fpath = os.path.join(data_dir, fname)
        if fbc_needs_refresh(fpath):
            to_fetch.append((ocp_ver, fpath))

    if not to_fetch:
        print(
            "  All FBC catalogs are up to date.",
            file=sys.stderr,
        )
        return

    versions_str = ", ".join(v for v, _ in to_fetch)
    print(
        f"  Refreshing {len(to_fetch)} FBC catalog(s) "
        f"[{versions_str}] "
        f"(parallelism: {parallelism})…",
        file=sys.stderr,
    )

    with ThreadPoolExecutor(max_workers=parallelism) as pool:
        futures = {
            pool.submit(
                _fetch_single_fbc, opm_path, ver, fpath,
            ): ver
            for ver, fpath in to_fetch
        }
        for future in as_completed(futures):
            ver, ok, msg = future.result()
            if ok:
                print(
                    f"    Fetched FBC for {ver}",
                    file=sys.stderr,
                )
            else:
                print(
                    f"    Failed to fetch FBC for {ver}: {msg}",
                    file=sys.stderr,
                )
    print(file=sys.stderr)


# ── Shared CLI argument helpers ──────────────────────────────────────────


def add_common_cli_args(parser):
    """Register CLI flags shared by all analysis scripts.

    Adds ``--opm-path``, ``--parallel`` (``-j``), ``--no-refresh``,
    and ``--resolve-dates``.
    """
    parser.add_argument(
        "--opm-path",
        default=None,
        metavar="PATH",
        help=(
            "Path to the opm binary. "
            "Auto-detected from $PATH if not set."
        ),
    )
    parser.add_argument(
        "--parallel", "-j",
        type=int,
        default=DEFAULT_OPM_PARALLELISM,
        metavar="N",
        help=(
            "Number of parallel opm render jobs "
            f"(default: {DEFAULT_OPM_PARALLELISM})."
        ),
    )
    parser.add_argument(
        "--no-refresh",
        action="store_true",
        help=(
            "Skip fetching / refreshing FBC catalogs and "
            "API data even when stale."
        ),
    )
    parser.add_argument(
        "--resolve-dates",
        action="store_true",
        help=(
            "Resolve free-text phase dates (e.g. "
            "'End of OCP 4.12 full support') to actual "
            "dates using OCP lifecycle data."
        ),
    )
    parser.add_argument(
        "--min-ocp",
        default="4.14",
        metavar="VER",
        help=(
            "Minimum OCP version to check coverage for "
            "(default: 4.14)."
        ),
    )
    parser.add_argument(
        "--max-ocp",
        default=None,
        metavar="VER",
        help=(
            "Maximum OCP version to check coverage for "
            "(default: latest supported release)."
        ),
    )


def handle_refresh(args, in_service, data_dir):
    """Conditionally refresh FBC catalogs based on CLI flags.

    Call this from each script's ``main()`` after parsing arguments and
    determining in-service OCP versions.
    """
    if args.no_refresh:
        print(
            "  FBC refresh skipped (--no-refresh).",
            file=sys.stderr,
        )
        return

    opm_path = find_opm(args.opm_path)
    if opm_path:
        print(f"  Using opm: {opm_path}", file=sys.stderr)
        refresh_fbc_catalogs(
            in_service, opm_path, args.parallel, data_dir,
        )
    else:
        print(
            "  opm not found; using existing FBC files.",
            file=sys.stderr,
        )
