"""Validators for layer 2 storage arrays.

An array is validated only against OTHER layer 2 arrays — its VLANs and
networks are independent of the layer 3 segments — and its networks have no
site-pool containment rule. Each network still gets the format, mask,
reserved-range and size checks every layer 3 segment gets.

Cluster subnets are not validated here: the allocator carves them out of the
array's networks, so they are correct by construction.
"""

import logging
import re
from typing import Any, Dict, List

from fastapi import HTTPException

from ...config.constants import LAYER2_VENDOR_PROFILES, FieldLengths
from .input_validators import InputValidators
from .network_validators import NetworkValidators

logger = logging.getLogger(__name__)


class Layer2Validators:
    """Validators for layer 2 storage arrays"""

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
    def validate_owner(owner: str) -> None:
        """Owner is free-form — any team name — but it is stored, filtered on
        and shown as a badge, so it gets the same shape rules as a cluster name.
        Matched exactly (case included): "ocp" and "OCP" are different owners."""
        if not owner or not owner.strip():
            raise HTTPException(status_code=400, detail="Owner cannot be empty or contain only whitespace")
        if len(owner) > FieldLengths.CLUSTER_NAME_MAX:
            raise HTTPException(
                status_code=400,
                detail=f"Owner too long (max {FieldLengths.CLUSTER_NAME_MAX} characters, got {len(owner)})",
            )
        if not re.match(r'^[a-zA-Z0-9_\-\.]+$', owner):
            raise HTTPException(
                status_code=400,
                detail="Owner can only contain letters, numbers, hyphens, underscores, and dots",
            )

    @staticmethod
    def validate_array_networks(
        vendor: str, site: str, networks: List[Dict[str, Any]], existing_arrays: List[Dict[str, Any]]
    ) -> None:
        """Validate an array's VLAN/network pairs against its vendor profile,
        against each other, and against every existing array.

        - count and prefix length come from the vendor profile
        - VLAN IDs are unique per site across arrays (clusters on ONE array
          reuse its VLANs; two arrays at a site may not share one)
        - networks may not overlap any other array's, at any site
        """
        profile = LAYER2_VENDOR_PROFILES[vendor]
        if len(networks) != profile["network_count"]:
            raise HTTPException(
                status_code=400,
                detail=f"A {vendor} array needs exactly {profile['network_count']} networks, got {len(networks)}",
            )

        parsed = []
        for pair in networks:
            InputValidators.validate_vlan_id(pair["vlan_id"])
            network = NetworkValidators.validate_network_address(pair["segment"])
            if network.prefixlen != profile["network_prefix"]:
                raise HTTPException(
                    status_code=400,
                    detail=f"{vendor} array networks are /{profile['network_prefix']}s, got {pair['segment']}",
                )
            NetworkValidators.validate_subnet_mask(pair["segment"])
            NetworkValidators.validate_no_reserved_ips(pair["segment"])
            NetworkValidators.validate_network_broadcast_gateway(pair["segment"])
            parsed.append((pair, network))

        # Within the array itself — a multikey unique index can't see these.
        seen_vlans = set()
        for i, (pair, network) in enumerate(parsed):
            if pair["vlan_id"] in seen_vlans:
                raise HTTPException(status_code=400, detail=f"VLAN {pair['vlan_id']} appears more than once in this array")
            seen_vlans.add(pair["vlan_id"])
            for other, other_network in parsed[i + 1:]:
                if network.overlaps(other_network):
                    raise HTTPException(
                        status_code=400,
                        detail=f"Network {pair['segment']} overlaps {other['segment']} in this array",
                    )

        # Against existing arrays.
        for array in existing_arrays:
            for existing in array.get("networks") or []:
                if array.get("site") == site and existing.get("vlan_id") in seen_vlans:
                    raise HTTPException(
                        status_code=400,
                        detail=f"VLAN {existing['vlan_id']} is already used at site '{site}' "
                               f"by storage array '{array.get('storage_name')}'",
                    )
                try:
                    existing_network = NetworkValidators.validate_network_address(existing.get("segment", ""))
                except HTTPException:
                    logger.warning(f"Skipping invalid stored layer 2 network: {existing.get('segment')}")
                    continue
                for pair, network in parsed:
                    if network.overlaps(existing_network):
                        raise HTTPException(
                            status_code=400,
                            detail=f"Network {pair['segment']} overlaps {existing['segment']} of storage array "
                                   f"'{array.get('storage_name')}' (site {array.get('site')}, VLAN {existing.get('vlan_id')})",
                        )
