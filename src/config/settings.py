import os
import json
import logging
import ipaddress
import sys
from pathlib import Path

from dotenv import load_dotenv

from .constants import SubnetConstraints, LAYER2_VENDOR_PROFILES

# Load .env for local development. Existing environment variables always take
# precedence (load_dotenv never overrides them), so container/Helm deployments
# that inject real env vars are unaffected. This module is the first project
# import on every entry path, so the file is loaded before any os.getenv call.
load_dotenv()

# The deployed version (the chart sets it to the image tag). Served as the
# OpenAPI info.version and in /api/health, so a client can tell which build a
# schema came from.
APP_VERSION = os.getenv("APP_VERSION") or "dev"

# MongoDB Configuration
MONGODB_URL = os.getenv("MONGODB_URL")
MONGODB_DB_NAME = os.getenv("MONGODB_DB_NAME", "segments-manager")
# Collection holding the layer 3 segment documents. Configurable so one database
# can host several independent segment sets (e.g. a scratch collection alongside
# production); the default is what every existing deployment already uses.
#
# MONGODB_LAYER3_COLLECTION is the name. MONGODB_COLLECTION is its old name,
# still honoured so a ConfigMap that predates the rename keeps working — the
# expand/contract window: set both (same value) while images roll, then drop
# the old one. Both set to DIFFERENT values refuses to start: either could be
# the stale one, and guessing would point the app at the wrong collection.
_LAYER3_COLLECTION_ENV = os.getenv("MONGODB_LAYER3_COLLECTION") or None
_LEGACY_COLLECTION_ENV = os.getenv("MONGODB_COLLECTION") or None
if _LAYER3_COLLECTION_ENV and _LEGACY_COLLECTION_ENV:
    if _LAYER3_COLLECTION_ENV != _LEGACY_COLLECTION_ENV:
        error_msg = (
            "CRITICAL CONFIGURATION ERROR: MONGODB_LAYER3_COLLECTION="
            f"'{_LAYER3_COLLECTION_ENV}' and its old name MONGODB_COLLECTION="
            f"'{_LEGACY_COLLECTION_ENV}' are both set and disagree. "
            "Remove MONGODB_COLLECTION."
        )
        print(f"ERROR: {error_msg}", file=sys.stderr)
        raise ValueError(error_msg)
    print(
        "WARNING: MONGODB_COLLECTION is the old name of MONGODB_LAYER3_COLLECTION "
        "(same value set in both). Remove MONGODB_COLLECTION.",
        file=sys.stderr,
    )
elif _LEGACY_COLLECTION_ENV:
    print(
        "WARNING: MONGODB_COLLECTION is deprecated — rename it to "
        "MONGODB_LAYER3_COLLECTION (the value is unchanged).",
        file=sys.stderr,
    )
MONGODB_LAYER3_COLLECTION = _LAYER3_COLLECTION_ENV or _LEGACY_COLLECTION_ENV or "segments"
# Collection holding the layer 2 entries (one document per storage system, with
# its VLAN/subnet pairs). Deliberately separate from MONGODB_LAYER3_COLLECTION: layer 2
# entries have a different shape and a different natural key (storage_name),
# and their VLANs/subnets are NOT checked against the layer 3 segments.
MONGODB_LAYER2_COLLECTION = os.getenv("MONGODB_LAYER2_COLLECTION", "layer2_segments")

# Which /cluster_prefix offsets of a layer 2 network are handed to clusters,
# as an inclusive "FIRST-LAST" range. For a PowerFlex /16 split into /24s the
# offset is the third octet: "2-254" allocates 10.1.2.0/24 .. 10.1.254.0/24
# and never touches .0, .1 or .255. Changing it never moves a cluster that is
# already attached; it only decides where new clusters go. Validated at
# startup against every vendor profile (validate_layer2_cluster_offsets).
LAYER2_CLUSTER_OFFSETS_DEFAULT = "2-254"
LAYER2_CLUSTER_OFFSETS_ENV = (os.getenv("LAYER2_CLUSTER_OFFSETS") or "").strip() or LAYER2_CLUSTER_OFFSETS_DEFAULT


def parse_layer2_cluster_offsets(raw: str):
    """Parse "FIRST-LAST" into (first, last, errors). Never raises; on any
    error the default range is returned alongside the errors, and startup
    refuses to run (validate_layer2_cluster_offsets)."""
    default = tuple(int(x) for x in LAYER2_CLUSTER_OFFSETS_DEFAULT.split("-"))
    parts = [p.strip() for p in raw.split("-")]
    if len(parts) != 2 or not all(p.isdigit() for p in parts):
        return (*default, [f"LAYER2_CLUSTER_OFFSETS={raw!r} is not FIRST-LAST, e.g. \"2-254\""])
    first, last = int(parts[0]), int(parts[1])
    errors = []
    if first > last:
        errors.append(f"LAYER2_CLUSTER_OFFSETS={raw!r}: FIRST ({first}) is greater than LAST ({last})")
    for vendor, profile in LAYER2_VENDOR_PROFILES.items():
        slots = 2 ** (profile["cluster_prefix"] - profile["network_prefix"])
        if last >= slots:
            errors.append(
                f"LAYER2_CLUSTER_OFFSETS={raw!r}: LAST ({last}) is out of range for {vendor} — a "
                f"/{profile['network_prefix']} holds {slots} /{profile['cluster_prefix']}s, offsets 0..{slots - 1}"
            )
    return (*(default if errors else (first, last)), errors)


LAYER2_FIRST_CLUSTER_OFFSET, LAYER2_LAST_CLUSTER_OFFSET, _LAYER2_CLUSTER_OFFSETS_ERRORS = (
    parse_layer2_cluster_offsets(LAYER2_CLUSTER_OFFSETS_ENV)
)


# Subnets of particular storage arrays that are never allocated, even though
# they fall inside LAYER2_CLUSTER_OFFSETS — e.g. a /24 already in use outside
# this service. JSON object, storage_name -> list of CIDRs:
#   {"pflex-s1-01": ["10.1.5.0/24", "10.1.6.0/23"]}
# A cluster takes the SAME offset in every network of its array, so excluding
# 10.1.5.0/24 keeps offset 5 out of every network of that array (10.2.5.0/24,
# ...). A CIDR wider than a cluster subnet excludes every offset it covers; one
# narrower excludes the offset that contains it. A CIDR outside the array's
# networks, or a storage name with no array, excludes nothing. Like the range,
# it never moves an attached cluster.
LAYER2_EXCLUDED_SEGMENTS_ENV = (os.getenv("LAYER2_EXCLUDED_SEGMENTS") or "").strip()


def parse_layer2_excluded_segments(raw: str):
    """Parse the exclusions into ({storage_name: (IPv4Network, ...)}, errors).
    Never raises; startup refuses to run on any error."""
    if not raw:
        return {}, []
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as e:
        return {}, [f"LAYER2_EXCLUDED_SEGMENTS is not valid JSON: {e}"]
    if not isinstance(data, dict):
        return {}, ['LAYER2_EXCLUDED_SEGMENTS must be a JSON object: {"<storage_name>": ["<cidr>", ...]}']
    excluded, errors = {}, []
    for storage_name, cidrs in data.items():
        name = storage_name.strip()
        if not name:
            errors.append("LAYER2_EXCLUDED_SEGMENTS has an empty storage name")
            continue
        if not isinstance(cidrs, list):
            errors.append(f"LAYER2_EXCLUDED_SEGMENTS['{name}'] must be a list of CIDRs")
            continue
        networks = []
        for cidr in cidrs:
            try:
                net = ipaddress.ip_network(str(cidr).strip(), strict=True)
            except ValueError as e:
                errors.append(f"LAYER2_EXCLUDED_SEGMENTS['{name}']: {cidr!r} is not a valid network CIDR ({e})")
                continue
            if net.version != 4:
                errors.append(f"LAYER2_EXCLUDED_SEGMENTS['{name}']: {cidr!r} is not IPv4")
                continue
            networks.append(net)
        if name in excluded:
            errors.append(f"LAYER2_EXCLUDED_SEGMENTS lists storage name '{name}' more than once")
        excluded[name] = tuple(networks)
    return excluded, errors


LAYER2_EXCLUDED_SEGMENTS, _LAYER2_EXCLUDED_SEGMENTS_ERRORS = parse_layer2_excluded_segments(
    LAYER2_EXCLUDED_SEGMENTS_ENV
)


def validate_layer2_config():
    """Fail fast on a bad LAYER2_CLUSTER_OFFSETS or LAYER2_EXCLUDED_SEGMENTS
    rather than allocate from subnets nobody configured."""
    errors = _LAYER2_CLUSTER_OFFSETS_ERRORS + _LAYER2_EXCLUDED_SEGMENTS_ERRORS
    if errors:
        error_msg = (
            "CRITICAL CONFIGURATION ERROR: layer 2 allocation config is invalid!\n"
            + "\n".join(f"  - {e}" for e in errors)
        )
        print(f"ERROR: {error_msg}", file=sys.stderr)
        raise ValueError(error_msg)
    print(
        f"INFO: Layer 2 cluster offsets: {LAYER2_FIRST_CLUSTER_OFFSET}-{LAYER2_LAST_CLUSTER_OFFSET}",
        file=sys.stderr,
    )
    # Named in full: these subnets are unallocatable only because of this env.
    for name, nets in sorted(LAYER2_EXCLUDED_SEGMENTS.items()):
        print(
            f"INFO: Layer 2 excluded segments for '{name}': {', '.join(str(n) for n in nets) or '(none)'}",
            file=sys.stderr,
        )

# When true, skip TLS certificate verification for the MongoDB connection
# (equivalent to "verify: false"). Keeps the connection encrypted but does not
# validate the server certificate/CA — useful for Atlas or self-hosted Mongo
# where the CA chain is unavailable. Do NOT enable in production if avoidable.
MONGODB_TLS_INSECURE = os.getenv("MONGODB_TLS_INSECURE", "false").strip().lower() in (
    "true", "1", "yes", "on",
)

if not MONGODB_URL:
    error_msg = (
        "CRITICAL CONFIGURATION ERROR: MONGODB_URL environment variable is not set!\n"
        "Please set MONGODB_URL in your environment or .env file.\n"
        "Example: export MONGODB_URL='mongodb://localhost:27017'"
    )
    print(f"ERROR: {error_msg}", file=sys.stderr)
    raise ValueError(error_msg)

# NOTE: this service no longer knows about the workflows API. Segment creation
# used to fire a best-effort trigger at it (WORKFLOWS_API_URL), which put the
# creation itself outside Temporal — invisible in the Temporal UI, and silently
# skipped whenever that call failed. The direction is now reversed: the
# segment-connectivity workflow is triggered directly by its caller and calls
# POST /api/segments here as its own first step, so one Temporal run covers the
# whole lifecycle. This service is a plain dependency of that workflow and
# triggers nothing.

# Site Network Configuration — the single source of truth for configured sites.
# SITES is derived from its keys rather than being its own env var, so the two
# can never drift out of sync.
#
# JSON object keyed by site name:
#   {"site1": {"pool": "192.10.0.0/16"}, ...}
#
#   pool       the /16 (or narrower) every segment at that site must fall INSIDE.
#              Read on every create — see NetworkValidators.validate_segment_format.
#   pool-exceptions
#              OPTIONAL list of CIDRs at that site that are accepted even though
#              they fall OUTSIDE `pool`. The escape hatch for a legacy network
#              nobody wants to widen the pool for — widening loosens the rule for
#              every future segment to accommodate one. Matching is EXACT CIDR
#              EQUALITY: listing "172.20.4.0/22" permits that /22 and nothing
#              else, so one entry can never silently authorise the /24s inside
#              it. It bypasses CONTAINMENT ONLY — mask range, reserved ranges,
#              network/broadcast, overlap and vlan/name uniqueness all still run.
#              Startup rejects an entry that overlaps any pool or another entry
#              (see _find_overlaps), and any entry that could never be created
#              anyway (see _parse_pool_exceptions).
#
# In a Helm/Argo CD deployment this comes from the chart's `siteNetworks` value,
# which renders the env var into the ConfigMap. Sub-keys this service does not
# recognise are ignored on purpose — another consumer may own them. (The
# `dell-bmc` / `cisco-bmc` keys used to live here, validated so that no pool
# could collide with an out-of-band management network. They were read by the
# firewall workflow, which no longer exists, so nothing defines them now.)
SITE_NETWORKS_ENV = os.getenv("SITE_NETWORKS", "")

# Superseded by SITE_NETWORKS. Read only to detect a stale ConfigMap; never used.
_LEGACY_SITE_PREFIXES_ENV = os.getenv("SITE_PREFIXES", "")

_POOL_EXCEPTIONS_KEY = "pool-exceptions"

_SITE_NETWORKS_EXAMPLE = (
    'SITE_NETWORKS=\'{"site1": {"pool": "192.10.0.0/16"}, '
    '"site2": {"pool": "193.51.0.0/16"}}\''
)


def parse_site_networks(raw: str):
    """Parse and validate the SITE_NETWORKS JSON topology.

    Returns (networks, pools, exceptions, errors). Never raises — every problem
    is appended to `errors` so startup can report all of them at once. The raise
    happens in validate_site_networks(), not at import: src/app.py already has a
    validate-then-log lifespan, and raising here would make this module
    un-importable (breaking tests and any tooling that reads settings).

    networks    {site: {sub-key: raw value}} — the untouched parsed JSON per site
    pools       {site: IPv4Network} — parsed once here so request validation does
                no re-parsing
    exceptions  {site: frozenset[IPv4Network]} — that site's out-of-pool
                exemptions, parsed once here for the same reason. Present for
                every site in `networks`, empty when the key is absent, so no
                caller needs a default.
    """
    networks: dict = {}
    pools: dict = {}
    exceptions: dict = {}
    errors: list = []

    if not raw.strip():
        errors.append("SITE_NETWORKS is not set")
        return networks, pools, exceptions, errors

    try:
        parsed = json.loads(raw)
    except ValueError as e:
        errors.append(f"SITE_NETWORKS is not valid JSON: {e}")
        # The old format is a comma/colon string, not JSON. Say so explicitly —
        # otherwise a half-migrated ConfigMap just looks like a typo.
        if ":" in raw and "{" not in raw:
            errors.append(
                "the value looks like the legacy SITE_PREFIXES format "
                '("site1:192,site2:193"). It was replaced by the JSON topology below.'
            )
        return networks, pools, exceptions, errors

    if not isinstance(parsed, dict) or not parsed:
        errors.append("SITE_NETWORKS must be a non-empty JSON object keyed by site name")
        return networks, pools, exceptions, errors

    seen_lower: dict = {}
    for site, value in parsed.items():
        if not site or not site.strip():
            errors.append("SITE_NETWORKS contains an empty site name")
            continue

        # Site lookup is case-insensitive (see resolve_site), so two names that
        # differ only in case would make it ambiguous which one wins.
        lower = site.lower()
        if lower in seen_lower:
            errors.append(
                f"sites '{seen_lower[lower]}' and '{site}' differ only by case; "
                f"site lookup is case-insensitive"
            )
            continue
        seen_lower[lower] = site

        if not isinstance(value, dict):
            errors.append(
                f"site '{site}' maps to a {type(value).__name__}, expected an object "
                f'with a "pool" key'
            )
            continue
        if "pool" not in value:
            errors.append(f'site \'{site}\' has no "pool" key')
            continue

        pool = _parse_cidr(site, "pool", value["pool"], errors)
        if pool is not None:
            pools[site] = pool
        # Parsed even when `pool` above failed, so a config that is wrong in both
        # places reports both faults in one run — the promise in the docstring.
        exceptions[site] = _parse_pool_exceptions(site, value, errors)

        networks[site] = value

    errors.extend(_find_overlaps(pools, exceptions))
    return networks, pools, exceptions, errors


def _parse_cidr(site: str, key: str, value, errors: list):
    """Parse one CIDR sub-key, appending a specific message on failure."""
    try:
        # strict=True: "192.10.0.1/16" is an operator error, not something to
        # silently normalise away — the config should say what it means.
        network = ipaddress.ip_network(value, strict=True)
    except (ValueError, TypeError) as e:
        errors.append(f"site '{site}': invalid {key} CIDR {value!r}: {e}")
        return None
    if network.version != 4:
        # The rest of the validation stack is IPv4-only (see the octet handling
        # in NetworkValidators.validate_no_reserved_ips).
        errors.append(f"site '{site}': {key} must be IPv4, got {value!r}")
        return None
    return network


def _sorted_networks(networks):
    """Networks in address order, so every message and log line is stable."""
    return sorted(networks, key=lambda n: (int(n.network_address), n.prefixlen))


def _reserved_range_reason(network):
    """Name the reserved range `network` sits in, or None if it is usable.

    A deliberate mirror of NetworkValidators.validate_no_reserved_ips, which is
    the authority — settings.py cannot import it (network_validators.py imports
    THIS module, so the dependency only goes one way). Duplicated here for one
    reason only: to reject a pool-exceptions entry that could never be created,
    at startup rather than as a mystifying 400 months later. Keep the two in
    step; the request path stays the enforcement point.
    """
    first_octet = int(str(network.network_address).split(".")[0])
    if first_octet == 0:
        return "0.0.0.0/8 (current network identifier)"
    if first_octet == 127:
        return "127.0.0.0/8 (loopback)"
    if first_octet == 169 and str(network.network_address).startswith("169.254"):
        return "169.254.0.0/16 (link-local)"
    if first_octet >= 224:
        return f"{first_octet}.0.0.0/8 (multicast/reserved)"
    return None


def _parse_pool_exceptions(site: str, value: dict, errors: list):
    """Parse one site's `pool-exceptions` into a frozenset of exact networks.

    Membership is tested with `in` at request time, and IPv4Network hashes on
    (version, network_address, netmask) — so set membership IS the exact-equality
    rule the key promises, with no string comparison and no subnet_of.

    Everything that would make an entry DEAD is an error here rather than a
    surprise 400 long after the config was reviewed: a mask outside
    SubnetConstraints or a reserved range would be rejected by
    validate_subnet_mask / validate_no_reserved_ips no matter what this list
    says, and a duplicate states the same exemption twice.
    """
    raw = value.get(_POOL_EXCEPTIONS_KEY)
    if raw is None:
        return frozenset()
    if not isinstance(raw, list):
        errors.append(
            f"site '{site}': \"{_POOL_EXCEPTIONS_KEY}\" must be a JSON list of CIDR "
            f"strings, got a {type(raw).__name__}"
        )
        return frozenset()

    parsed: set = set()
    for index, entry in enumerate(raw):
        # strict=True and the IPv4 check come free with _parse_cidr, and the
        # indexed label points at the offending element rather than the list.
        label = f"{_POOL_EXCEPTIONS_KEY}[{index}]"
        network = _parse_cidr(site, label, entry, errors)
        if network is None:
            continue

        if not (SubnetConstraints.MIN_PREFIX_LENGTH
                <= network.prefixlen <= SubnetConstraints.MAX_PREFIX_LENGTH):
            errors.append(
                f"site '{site}': {label} {network} is a /{network.prefixlen}, outside "
                f"the supported /{SubnetConstraints.MIN_PREFIX_LENGTH}"
                f"-/{SubnetConstraints.MAX_PREFIX_LENGTH} range — no segment with this "
                f"mask can be created, so the entry would be dead"
            )
            continue

        reserved = _reserved_range_reason(network)
        if reserved is not None:
            errors.append(
                f"site '{site}': {label} {network} is in {reserved}, which is rejected "
                f"for every segment — the entry would be dead"
            )
            continue

        if network in parsed:
            errors.append(f"site '{site}': {label} {network} is listed twice")
            continue
        parsed.add(network)

    return frozenset(parsed)


def _find_overlaps(pools: dict, exceptions: dict) -> list:
    """Check that no pool or pool-exception collides with another.

    Two overlapping pools would make site containment ambiguous — not
    detectable anywhere else, and startup is the only place it can be caught.

    That used to be the whole story, because containment bounded every segment.
    It no longer does: a request is admitted by containment OR by an exact match
    against the site's `pool-exceptions`, and the exception path bypasses
    containment entirely. So a mistyped exception is the ONE way a segment can
    now land inside a range another site owns, and the exception checks below
    are the only thing standing in front of it.
    """
    errors = []
    sites = list(pools)

    for i, site_a in enumerate(sites):
        for site_b in sites[i + 1:]:
            if pools[site_a].overlaps(pools[site_b]):
                errors.append(
                    f"site '{site_a}' pool {pools[site_a]} overlaps "
                    f"site '{site_b}' pool {pools[site_b]}"
                )

    for site in sorted(exceptions):
        for exception in _sorted_networks(exceptions[site]):
            # Its own pool: containment already admits anything in there, so the
            # entry exempts nothing. It is still an error, not a warning — a
            # silently redundant entry is how an operator comes to believe a
            # range is exempted when the real permission came from a pool they
            # may later narrow. overlaps() rather than subnet_of() so an entry
            # merely straddling the pool edge is caught as the same mistake.
            own_pool = pools.get(site)
            if own_pool is not None and exception.overlaps(own_pool):
                errors.append(
                    f"site '{site}' {_POOL_EXCEPTIONS_KEY} entry {exception} overlaps "
                    f"that site's own pool {own_pool} — segments inside the pool are "
                    f"already allowed; remove the entry"
                )

            # Another site's pool: validate_ip_overlap is GLOBAL, so a segment
            # created under this exemption would permanently block a range the
            # other site legitimately owns.
            for other_site, other_pool in pools.items():
                if other_site != site and exception.overlaps(other_pool):
                    errors.append(
                        f"site '{site}' {_POOL_EXCEPTIONS_KEY} entry {exception} "
                        f"overlaps site '{other_site}' pool {other_pool}"
                    )

    # Exception vs exception. Exact duplicates within one site are caught in
    # _parse_pool_exceptions; this catches partial and cross-site overlaps,
    # which make it ambiguous which site owns the range.
    flat = [(site, network)
            for site in sorted(exceptions)
            for network in _sorted_networks(exceptions[site])]
    for i, (site_a, net_a) in enumerate(flat):
        for site_b, net_b in flat[i + 1:]:
            if net_a.overlaps(net_b):
                errors.append(
                    f"site '{site_a}' {_POOL_EXCEPTIONS_KEY} entry {net_a} overlaps "
                    f"site '{site_b}' {_POOL_EXCEPTIONS_KEY} entry {net_b}"
                )

    return errors


SITE_NETWORKS, SITE_POOLS, SITE_POOL_EXCEPTIONS, _SITE_NETWORKS_ERRORS = \
    parse_site_networks(SITE_NETWORKS_ENV)
SITES = list(SITE_NETWORKS.keys())


def validate_site_networks():
    """Validate the site topology. Fail fast at startup."""
    # New code against a stale ConfigMap. Fail rather than start with no sites —
    # the alternative is a Healthy pod that rejects every create.
    if _LEGACY_SITE_PREFIXES_ENV and not SITE_NETWORKS_ENV.strip():
        error_msg = (
            "CRITICAL CONFIGURATION ERROR: SITE_PREFIXES is set but SITE_NETWORKS is not.\n"
            "SITE_PREFIXES was replaced by SITE_NETWORKS (a JSON site topology) and is\n"
            "no longer read. This process is running new code against a stale config.\n"
            f"{_SITE_NETWORKS_EXAMPLE}\n"
            "Fix: set SITE_NETWORKS in whatever supplies this deployment's\n"
            "environment — the ConfigMap on Kubernetes, the .env or -e flags\n"
            "elsewhere — and remove SITE_PREFIXES. Under Helm/Argo CD it is the\n"
            "chart's `siteNetworks` value that renders SITE_NETWORKS into the\n"
            "ConfigMap, so a pod seeing this is running a new image against an\n"
            "old chart revision or a hand-edited ConfigMap."
        )
        print(f"ERROR: {error_msg}", file=sys.stderr)
        raise ValueError(error_msg)

    if _SITE_NETWORKS_ERRORS:
        error_msg = (
            "CRITICAL CONFIGURATION ERROR: SITE_NETWORKS is invalid!\n"
            + "\n".join(f"  - {e}" for e in _SITE_NETWORKS_ERRORS)
            + f"\n{_SITE_NETWORKS_EXAMPLE}"
        )
        print(f"ERROR: {error_msg}", file=sys.stderr)
        raise ValueError(error_msg)

    # Both set is the expand/contract rollout window: the ConfigMap carries the
    # old key and the new one while images roll. Warn, don't fail.
    if _LEGACY_SITE_PREFIXES_ENV:
        print(
            "WARNING: SITE_PREFIXES is set and IGNORED (superseded by SITE_NETWORKS). "
            "Remove it from the ConfigMap once every replica is on the new image.",
            file=sys.stderr,
        )

    # Sites with no exemptions render exactly as before. The exempted ones are
    # named in full: an out-of-pool segment is only creatable because of this
    # line's contents, so it must be readable without opening the ConfigMap.
    parts = []
    for site, pool in SITE_POOLS.items():
        entry = f"{site}={pool}"
        listed = SITE_POOL_EXCEPTIONS.get(site) or frozenset()
        if listed:
            entry += (f" (+{len(listed)} pool-exception(s): "
                      + ", ".join(str(n) for n in _sorted_networks(listed)) + ")")
        parts.append(entry)
    print(f"INFO: Site networks validated: {', '.join(parts)}", file=sys.stderr)

    # A typo'd sub-key (e.g. "poool") is silently ignored, so surface it in this
    # log: another consumer may legitimately own a sub-key, but an operator who
    # misspelt one of ours needs to see that it did nothing.
    for site, value in SITE_NETWORKS.items():
        unknown = sorted(set(value) - {"pool", _POOL_EXCEPTIONS_KEY})
        if unknown:
            print(
                f"INFO: site '{site}' has unrecognised SITE_NETWORKS sub-keys "
                f"{unknown} (ignored by this service)",
                file=sys.stderr,
            )


def resolve_site(site: str):
    """Return the canonical configured name for `site`, or None if unknown.

    Lookup is case-insensitive. This is the one place that rule lives — both
    InputValidators.validate_site and the pool lookup go through it, so a
    request for "Site1" cannot pass one and fail the other.
    """
    if site in SITE_NETWORKS:
        return site
    site_lower = site.lower()
    for key in SITE_NETWORKS:
        if key.lower() == site_lower:
            return key
    return None


def get_site_pool(site: str):
    """Return the site's allocatable pool as an IPv4Network, or None if unknown."""
    canonical = resolve_site(site)
    return SITE_POOLS.get(canonical) if canonical else None


def get_site_pool_exceptions(site: str):
    """Return the site's out-of-pool exemptions as a frozenset of IPv4Network.

    Membership is exact CIDR equality — a listed /22 exempts that /22 only, not
    the /24s inside it. An unknown site, or one with no list, gives an empty
    frozenset, so callers need no None handling.
    """
    canonical = resolve_site(site)
    return SITE_POOL_EXCEPTIONS.get(canonical, frozenset()) if canonical else frozenset()


def get_site_networks(site: str):
    """Return the site's raw topology dict (pool, pool-exceptions, ...), or None
    if the site is unknown."""
    canonical = resolve_site(site)
    return SITE_NETWORKS.get(canonical) if canonical else None


# Logging Configuration
# Not configurable. Derived from the package root so the one constant is correct
# in both places the app runs: `/app/data/segments_manager.log` in the container
# (the Dockerfile creates that directory world-writable, so it works whatever UID
# the platform assigns) and `<repo>/data/segments_manager.log` for a local run.
# The old LOG_FILE env var let a deployment point this at /app, which is not
# writable under a non-root securityContext — a ConfigMap key whose only real
# effect was to silently disable file logging and /api/logs.
LOG_FILE = str(Path(__file__).resolve().parents[2] / "data" / "segments_manager.log")

# Not configurable: this service logs at INFO. Nothing below INFO is worth the
# volume in production, and DEBUG on a request path leaks segment data into logs.
LOG_LEVEL = logging.INFO


def setup_logging():
    """Configure logging with a stdout handler and a rotating file handler.

    File logging is best-effort: if the log file cannot be opened (e.g. the
    non-root container user lacks write permission on the target directory),
    the app logs a warning and continues with stdout only instead of crashing.
    """
    from logging.handlers import RotatingFileHandler

    log_format = '%(asctime)s - %(name)s - %(levelname)s - [%(filename)s:%(lineno)d] %(funcName)s() - %(message)s'

    handlers = [logging.StreamHandler(sys.stdout)]
    file_handler_error = None
    try:
        # The container image ships this directory; create it for local runs.
        Path(LOG_FILE).parent.mkdir(parents=True, exist_ok=True)
        handlers.append(RotatingFileHandler(
            LOG_FILE,
            maxBytes=50 * 1024 * 1024,
            backupCount=5,
            encoding='utf-8'
        ))
    except OSError as e:  # includes PermissionError
        file_handler_error = e

    logging.basicConfig(level=LOG_LEVEL, format=log_format, handlers=handlers)
    logger = logging.getLogger(__name__)

    if file_handler_error is not None:
        logger.warning(
            f"File logging disabled: could not open log file '{LOG_FILE}' "
            f"({file_handler_error}). Logging to stdout only, and /api/logs will "
            f"return 404. The path is fixed; make its directory writable by the "
            f"user this process runs as."
        )
    return logger


# Server Configuration
# The bind address is not configurable: in a container the app owns its network
# namespace, so binding anything narrower than every interface only breaks the
# kubelet's probes. The port stays configurable — it has to match the chart's
# service.targetPort.
SERVER_HOST = "0.0.0.0"
SERVER_PORT = int(os.getenv("SERVER_PORT", "8000"))
