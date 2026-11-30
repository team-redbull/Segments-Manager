"""Validators for layer 2 entries.

A layer 2 entry is validated only against OTHER layer 2 entries — its VLANs
and subnets are independent of the layer 3 segments — and its subnets have no
site-pool containment rule. Each subnet still gets the format, mask,
reserved-range and size checks every layer 3 segment gets.
"""

import ipaddress
import logging
import re
from typing import Any, Dict, List

from fastapi import HTTPException

from ...config.constants import LAYER2_VENDOR_PROFILES, FieldLengths
from .input_validators import InputValidators
from .network_validators import NetworkValidators

logger = logging.getLogger(__name__)


class Layer2Validators:
    """Validators for layer 2 entries"""

    @staticmethod
    def validate_storage_name(storage_name: str) -> None:
        if not storage_name or not storage_name.strip():
            raise HTTPException(status_code=400, detail="Storage name cannot be empty or contain only whitespace")
        if len(storage_name) > FieldLengths.CLUSTER_NAME_MAX:
            raise HTTPException(
                status_code=400,
                detail=f"Storage name too long (max {FieldLengths.CLUSTER_NAME_MAX} characters, got {len(storage_name)})",
            )
        if not re.match(r'^[a-zA-Z0-9_\-\.]+$', storage_name):
            raise HTTPException(
                status_code=400,
                detail="Storage name can only contain letters, numbers, hyphens, underscores, and dots",
            )

    @staticmethod
    def validate_vendor_segment_count(vendor: str, segments: List[Dict[str, Any]]) -> None:
        """The number of VLAN/subnet pairs is the vendor's rule (its profile)."""
        expected = LAYER2_VENDOR_PROFILES[vendor]["segment_count"]
        if len(segments) != expected:
            raise HTTPException(
                status_code=400,
                detail=f"A {vendor} entry needs exactly {expected} segments, got {len(segments)}",
            )

    @staticmethod
    def validate_pairs(site: str, segments: List[Dict[str, Any]], existing_entries: List[Dict[str, Any]]) -> None:
        """Validate an entry's VLAN/subnet pairs on their own, against each
        other, and against every existing layer 2 entry.

        - VLAN IDs are unique per site across layer 2 entries.
        - Subnets may not overlap any layer 2 subnet, at any site (mirrors the
          layer 3 rule, which is global too).
        """
        networks = []
        for pair in segments:
            InputValidators.validate_vlan_id(pair["vlan_id"])
            network = NetworkValidators.validate_network_address(pair["segment"])
            NetworkValidators.validate_subnet_mask(pair["segment"])
            NetworkValidators.validate_no_reserved_ips(pair["segment"])
            NetworkValidators.validate_network_broadcast_gateway(pair["segment"])
            networks.append((pair, network))

        # Within the entry itself — a multikey unique index can't see these.
        seen_vlans = set()
        for i, (pair, network) in enumerate(networks):
            if pair["vlan_id"] in seen_vlans:
                raise HTTPException(status_code=400, detail=f"VLAN {pair['vlan_id']} appears more than once in this entry")
            seen_vlans.add(pair["vlan_id"])
            for other, other_network in networks[i + 1:]:
                if network.overlaps(other_network):
                    raise HTTPException(
                        status_code=400,
                        detail=f"Subnet {pair['segment']} overlaps {other['segment']} in this entry",
                    )

        # Against existing layer 2 entries.
        for entry in existing_entries:
            for existing in entry.get("segments") or []:
                if entry.get("site") == site and existing.get("vlan_id") in seen_vlans:
                    raise HTTPException(
                        status_code=400,
                        detail=f"VLAN {existing['vlan_id']} is already used at site '{site}' "
                               f"by a layer 2 entry on '{entry.get('storage_name')}'",
                    )
                try:
                    existing_network = ipaddress.ip_network(existing.get("segment", ""), strict=False)
                except ValueError:
                    logger.warning(f"Skipping invalid stored layer 2 subnet: {existing.get('segment')}")
                    continue
                for pair, network in networks:
                    if network.overlaps(existing_network):
                        raise HTTPException(
                            status_code=400,
                            detail=f"Subnet {pair['segment']} overlaps {existing['segment']} of a layer 2 entry "
                                   f"on '{entry.get('storage_name')}' (site {entry.get('site')}, VLAN {existing.get('vlan_id')})",
                        )
