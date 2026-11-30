"""Network validation for IP segments and subnet masks.

Handles all network-related validations including IP format, subnet masks,
reserved IP ranges, overlap detection, and network/broadcast/gateway checks.
"""

import logging
import ipaddress
from typing import List, Dict, Any
from fastapi import HTTPException

from ...config.settings import get_site_pool, get_site_pool_exceptions
from ...config.constants import SubnetConstraints

logger = logging.getLogger(__name__)


class NetworkValidators:
    """Validators for network and IP-related fields"""

    @staticmethod
    def validate_network_address(segment: str) -> ipaddress.IPv4Network:
        """Validate that `segment` is an IPv4 CIDR with an explicit mask, written
        as its network address. Returns the parsed network.

        Format only — no pool containment. Layer 3 segments get the pool check
        on top of this (validate_segment_format); layer 2 subnets do not.
        """
        # First validate that the segment includes explicit subnet mask
        if '/' not in segment:
            raise HTTPException(
                status_code=400,
                detail=f"Invalid network format. Segment must include subnet mask (e.g., '{segment}/24')"
            )

        # Then validate that the segment is in proper network format.
        # ip_network(strict=True) raises a plain ValueError when host bits
        # are set (e.g. "192.168.1.5/24") — which is NOT an AddressValueError,
        # so we must catch ValueError here.
        try:
            ipaddress.ip_network(segment, strict=True)
        except ValueError:
            try:
                correct_format = str(ipaddress.ip_network(segment, strict=False))
            except ValueError:
                logger.warning(f"Invalid IP network format: {segment}")
                raise HTTPException(status_code=400, detail="Invalid IP network format")
            raise HTTPException(
                status_code=400,
                detail=f"Invalid network format. Use network address '{correct_format}' instead of '{segment}'"
            )

        network = ipaddress.ip_network(segment, strict=False)

        # This service is IPv4-only, and `segment` is an unvalidated string
        # on the request model, so a syntactically valid IPv6 CIDR reaches
        # here from any caller. Reject it by name rather than letting it
        # fall through to the pool check: it would report "outside the pool"
        # when the real problem is the address family, and subnet_of across
        # families raises TypeError — which the `except ValueError` in
        # validate_segment_format does not catch, turning a client error into a 500.
        if network.version != 4:
            logger.warning(f"Non-IPv4 segment rejected: {segment}")
            raise HTTPException(
                status_code=400,
                detail=f"Only IPv4 segments are supported, got IPv{network.version} "
                       f"address {segment}."
            )
        return network

    @staticmethod
    def validate_segment_format(segment: str, site: str) -> None:
        """Validate that the segment is a proper network address inside the site's pool.

        Args:
            segment: IP network in CIDR format (e.g., "192.10.1.0/24")
            site: Site name (e.g., "Site1")

        Raises:
            HTTPException: If the segment is malformed or falls outside the site's pool
        """
        logger.debug(f"Validating segment format: '{segment}' for site '{site}'")
        pool = get_site_pool(site)
        # Empty frozenset for an unknown site, so this is safe before the
        # pool-is-None guard below.
        exceptions = get_site_pool_exceptions(site)

        if pool is None:
            logger.error(f"No network pool configured for site '{site}'")
            raise HTTPException(
                status_code=400,
                detail=f"Site '{site}' is not configured. "
                       f"Add it to SITE_NETWORKS with a 'pool' CIDR."
            )

        try:
            network = NetworkValidators.validate_network_address(segment)

            # Enforce that the segment falls inside the site's allocatable pool.
            # A segment equal to the whole pool is permitted (subnet_of is
            # inclusive): it is a legal if pathological allocation, and
            # validate_ip_overlap then blocks every other segment at the site.
            # Both sides are guaranteed IPv4 here — the pool by startup
            # validation, the segment by the check above — so subnet_of is safe.
            #
            # The one documented way out is the site's `pool-exceptions` list,
            # for a legacy network nobody wants to widen the whole pool for. The
            # exemption is EXACT EQUALITY, never subnet_of: `network` is already
            # canonical (strict parsing succeeded above) and IPv4Network hashes
            # on (version, network_address, netmask), so set membership IS that
            # rule — listing a /22 permits that /22 and none of the /24s inside
            # it. It bypasses THIS check only; the mask, reserved-range,
            # broadcast, overlap and uniqueness checks all still run.
            if network in exceptions:
                logger.info(
                    f"Segment {segment} is outside site '{site}' pool {pool} but is "
                    f"listed in that site's SITE_NETWORKS pool-exceptions; allowed"
                )
            elif not network.subnet_of(pool):
                logger.warning(f"Segment {segment} is outside site '{site}' pool {pool}")
                raise HTTPException(
                    status_code=400,
                    detail=f"Segment {segment} is outside site '{site}' network pool {pool}. "
                           f"Every segment at '{site}' must fall inside {pool}, unless it is "
                           f"listed verbatim in that site's \"pool-exceptions\" in "
                           f"SITE_NETWORKS (exact CIDR match — listing a range does not "
                           f"cover the subnets inside it)."
                )

        except ValueError:
            logger.warning(f"Invalid IP network format: {segment}")
            raise HTTPException(status_code=400, detail="Invalid IP network format")

    @staticmethod
    def validate_subnet_mask(segment: str) -> None:
        """Validate subnet mask is within reasonable range"""
        try:
            network = ipaddress.ip_network(segment, strict=False)
            prefix_len = network.prefixlen

            # Typical datacenter subnets: /16 to /31
            # /32 is a host route, not a network
            # /8 to /15 are too large for typical allocations
            #
            # This is the real floor and ceiling, not defence in depth. It used
            # to be the latter — validate_segment_format ran first and rejected
            # anything wider than the site's /16 pool — but a segment admitted
            # via that site's `pool-exceptions` is never bounded by the pool, so
            # this check is all that constrains its mask. settings.py mirrors
            # these bounds when parsing the list, so a dead entry cannot be
            # configured; enforcement stays here.
            if prefix_len < SubnetConstraints.MIN_PREFIX_LENGTH or prefix_len > SubnetConstraints.MAX_PREFIX_LENGTH:
                logger.warning(f"Unusual subnet mask: /{prefix_len}")
                raise HTTPException(
                    status_code=400,
                    detail=f"Subnet mask /{prefix_len} is outside supported range "
                           f"(/{SubnetConstraints.MIN_PREFIX_LENGTH} to /{SubnetConstraints.MAX_PREFIX_LENGTH}). "
                           f"Use /16-/24 for large networks, /25-/29 for smaller subnets, "
                           f"or /30-/31 for point-to-point links (RFC 3021)."
                )

            logger.debug(f"Subnet mask validation passed: /{prefix_len}")
        except ValueError as e:
            raise HTTPException(
                status_code=400,
                detail=f"Invalid network format: {str(e)}"
            )

    @staticmethod
    def validate_no_reserved_ips(segment: str) -> None:
        """Validate that segment doesn't use reserved/special IP ranges"""
        try:
            network = ipaddress.ip_network(segment, strict=False)

            first_octet = int(str(network.network_address).split('.')[0])

            if first_octet == 0:
                raise HTTPException(
                    status_code=400,
                    detail="Cannot use 0.0.0.0/8 network (current network identifier)"
                )

            if first_octet == 127:
                raise HTTPException(
                    status_code=400,
                    detail="Cannot use 127.0.0.0/8 network (loopback addresses)"
                )

            if first_octet == 169 and str(network.network_address).startswith("169.254"):
                raise HTTPException(
                    status_code=400,
                    detail="Cannot use 169.254.0.0/16 network (link-local addresses)"
                )

            if first_octet >= 224:
                raise HTTPException(
                    status_code=400,
                    detail=f"Cannot use {first_octet}.0.0.0/8 network (multicast/reserved range)"
                )

            logger.debug(f"Reserved IP validation passed for {segment}")

        except ipaddress.AddressValueError as e:
            raise HTTPException(
                status_code=400,
                detail=f"Invalid IP network: {str(e)}"
            )

    @staticmethod
    def validate_ip_overlap(new_segment: str, existing_segments: List[Dict[str, Any]]) -> None:
        """
        Validate that a new segment doesn't overlap with existing segments

        Args:
            new_segment: New IP network to validate (e.g., "192.168.1.0/24")
            existing_segments: List of existing segment dictionaries with 'segment' field

        Raises:
            HTTPException: If overlap detected
        """
        try:
            new_network = ipaddress.ip_network(new_segment, strict=False)

            for existing in existing_segments:
                if not existing.get("segment"):
                    continue

                try:
                    existing_network = ipaddress.ip_network(existing["segment"], strict=False)

                    if new_network.overlaps(existing_network):
                        logger.warning(f"IP overlap detected: {new_segment} overlaps with {existing['segment']}")
                        raise HTTPException(
                            status_code=400,
                            detail=f"IP segment {new_segment} overlaps with existing segment {existing['segment']} "
                                   f"(Site: {existing.get('site')}, VLAN: {existing.get('vlan_id')})"
                        )

                except ValueError:
                    logger.warning(f"Skipping invalid existing segment: {existing.get('segment')}")
                    continue

            logger.debug(f"No IP overlap detected for {new_segment}")

        except ValueError as e:
            raise HTTPException(
                status_code=400,
                detail=f"Invalid IP network format: {str(e)}"
            )

    @staticmethod
    def validate_network_broadcast_gateway(segment: str) -> None:
        """
        Validate network has sufficient usable IPs (not just network and broadcast)

        A /31 network has only 2 IPs (both usable in point-to-point)
        A /30 network has 4 IPs (2 usable, 2 for network/broadcast)
        Warn about very small networks
        """
        try:
            network = ipaddress.ip_network(segment, strict=False)
            num_addresses = network.num_addresses

            if num_addresses < 2:
                logger.warning(f"Network too small: {segment} has only {num_addresses} addresses")
                raise HTTPException(
                    status_code=400,
                    detail=f"Network {segment} has fewer than 2 addresses and cannot be used as a subnet."
                )

            logger.debug(f"Network validation passed: {segment} has {num_addresses} addresses")

        except ValueError as e:
            raise HTTPException(
                status_code=400,
                detail=f"Invalid network format: {str(e)}"
            )
