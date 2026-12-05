"""Constants and configuration values for Segments Manager.

Centralizes all magic numbers, status values, and configuration constants
used throughout the application.
"""


# The one segment type several clusters may share. A UPI segment's
# `cluster_name` is stored and served as a LIST of cluster names; every other
# type holds exactly one cluster, as a plain string.
MULTI_CLUSTER_TYPE = "UPI"


# Layer 2 vendor profiles: the ONLY place per-vendor rules live. A layer 2
# entry is one storage ARRAY: it exposes `network_count` networks (each a VLAN
# and a /network_prefix), and every cluster attached to it gets one
# /cluster_prefix carved out of each of those networks, on the same VLANs.
# Supporting another vendor means adding a profile here — Layer2Vendor in
# models/schemas.py is derived from these keys; nothing else assumes a count
# or a prefix length.
LAYER2_VENDOR_PROFILES = {
    "PowerFlex": {"network_count": 4, "network_prefix": 16, "cluster_prefix": 24},
}


class SubnetConstraints:
    """Subnet mask constraints. Enforced by NetworkValidators.validate_subnet_mask."""
    # This range is LOAD-BEARING, not a mirror of the pool. It used to be the
    # latter — a segment could at most fill its site's whole /16 pool, so
    # containment already rejected anything wider. A segment admitted via
    # SITE_NETWORKS "pool-exceptions" bypasses containment, so /16 is now the
    # independent floor for that path; settings._parse_pool_exceptions validates
    # listed entries against these same bounds so an unusable one cannot be
    # configured, but this stays the enforcement point.
    MIN_PREFIX_LENGTH = 16   # /16 - Largest allowed subnet
    MAX_PREFIX_LENGTH = 31   # /31 - Smallest allowed (point-to-point, RFC 3021)


class FieldLengths:
    """Maximum field lengths"""
    CLUSTER_NAME_MAX = 100


# Export all constant classes
__all__ = [
    "SubnetConstraints",
    "FieldLengths",
]
