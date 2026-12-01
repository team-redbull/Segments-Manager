from typing import List, Optional, Literal, Union
from datetime import datetime
from pydantic import BaseModel, Field, model_validator

from ..config.constants import MULTI_CLUSTER_TYPE, LAYER2_VENDOR_PROFILES

# ONE inventory type. An MCE's inventory network was briefly split by how a
# server's BMC is driven — INVENTORY_REDFISH and INVENTORY_IPMI — on the
# reasoning that Ironic reaches a Redfish BMC on one network and a UCS-managed
# blade over IPMI on another. That is reverted: the team runs ONE inventory
# scope per cluster, and two scopes to keep in step per MCE is inventory nobody
# wanted to maintain. A caller identifies an MCE's inventory network by its
# CLUSTER NAME alone, which the (cluster_name, site, type) allocation
# idempotency already makes unique.
SegmentType = Literal["MCE", "INVENTORY", "HC", "PXE", "UPI", "HUB"]


class Segment(BaseModel):
    """A segment definition, as created (POST /api/segments and /bulk).

    There is no `type`: a segment is not born as any particular kind. The type
    is ALLOCATION state, like cluster_name — POST /api/segments/allocate stamps
    the requested type onto the segment it hands out, and release clears it
    again. Sending one here is rejected (extra="forbid").
    """
    site: str = Field(..., description="Site name (must be one of the configured sites)", examples=["site1"])
    vlan_id: int = Field(ge=1, le=4094, description="VLAN ID (1-4094)", examples=[100])
    epg_name: str = Field(..., description="Endpoint Group name", examples=["EPG_PROD_01"])
    segment: str = Field(..., description="Network segment in CIDR notation (must fall inside the site's configured pool)", examples=["192.10.1.0/24"])
    dhcp: bool = Field(default=True, description="Enable DHCP for this segment")
    cluster_name: Optional[str] = Field(default=None, description="Cluster name if allocated, None if available", examples=["cluster-prod-01"])
    allocated_at: Optional[datetime] = Field(default=None, description="Timestamp when segment was allocated")

    model_config = {
        "extra": "forbid",
        "json_schema_extra": {
            "examples": [
                {
                    "site": "site1",
                    "vlan_id": 100,
                    "epg_name": "EPG_PROD_01",
                    "segment": "192.168.1.0/24",
                    "dhcp": True
                }
            ]
        }
    }


class SegmentAllocationRequest(BaseModel):
    """Request for POST /api/segments/allocate.

    `type` is required — an allocator must never have to guess which kind of
    segment the caller wants. Available segments carry no type, so it does not
    narrow the pool: any Available segment at the site is handed out and
    becomes this type. It also scopes the idempotency check, so one cluster can
    hold e.g. an MCE and an HC segment at the same site.
    """
    cluster_name: str = Field(..., description="Name of the cluster requesting allocation", examples=["cluster-prod-01"])
    site: str = Field(..., description="Site where the segment should be allocated", examples=["site1"])
    type: SegmentType = Field(..., description="Type of segment to allocate", examples=["MCE"])

    model_config = {
        "extra": "forbid",
        "json_schema_extra": {
            "examples": [
                {
                    "cluster_name": "cluster-prod-01",
                    "site": "site1",
                    "type": "MCE"
                }
            ]
        }
    }


class SegmentAllocationResponse(BaseModel):
    vlan_id: int = Field(..., description="Allocated VLAN ID", examples=[100])
    cluster_name: Union[str, List[str]] = Field(
        ...,
        description="Cluster name — a list of cluster names for a UPI segment, which several clusters may share",
        examples=["cluster-prod-01"],
    )
    site: str = Field(..., description="Site name", examples=["site1"])
    type: SegmentType = Field(..., description="Type the segment was allocated as", examples=["MCE"])
    segment: str = Field(..., description="Allocated network segment", examples=["192.168.1.0/24"])
    epg_name: str = Field(..., description="Endpoint Group name", examples=["EPG_PROD_01"])
    allocated_at: datetime = Field(..., description="Allocation timestamp")

    model_config = {
        "json_schema_extra": {
            "examples": [
                {
                    "vlan_id": 100,
                    "cluster_name": "cluster-prod-01",
                    "site": "site1",
                    "type": "MCE",
                    "segment": "192.168.1.0/24",
                    "epg_name": "EPG_PROD_01",
                    "allocated_at": "2024-01-15T10:30:00Z"
                }
            ]
        }
    }


class SegmentDhcpUpdate(BaseModel):
    """Update request keyed by the segment's natural key (its CIDR).

    `dhcp` is the only in-place-editable segment field — identity fields
    (site, vlan_id, epg_name, segment) are immutable after creation, and
    lifecycle fields (status, cluster_name, type, ...) are server-managed.
    """
    segment: str = Field(..., description="Network segment in CIDR notation (unique per segment)", examples=["192.168.1.0/24"])
    dhcp: bool = Field(..., description="New DHCP setting for this segment")

    model_config = {
        "extra": "forbid",
        "json_schema_extra": {
            "examples": [
                {
                    "segment": "192.168.1.0/24",
                    "dhcp": True
                }
            ]
        }
    }


class SegmentClustersUpdate(BaseModel):
    """Request for PUT /api/segments/clusters — a manual allocation edit.

    Assigning a cluster allocates the segment, so it needs the `type` to
    allocate it AS, exactly like POST /api/segments/allocate: an Allocated
    segment always has a type and an Available one never does. Releasing (empty
    or omitted cluster_name) clears the type, so sending one there is refused
    rather than silently dropped.

    For type UPI, cluster_name may be a list: UPI segments are shared by
    several clusters. PUT replaces — the list sent IS the segment's new cluster
    list, so to add a cluster send the current list plus the new name. A list
    for any other type is refused; those hold exactly one cluster.
    """
    segment: str = Field(..., description="Network segment in CIDR notation (unique per segment)", examples=["192.168.1.0/24"])
    cluster_name: Optional[Union[str, List[str]]] = Field(
        default=None,
        description=(
            "Cluster name to assign — or, for type UPI only, a list of cluster names that replaces "
            "the current list; empty or omitted releases the segment"
        ),
        examples=["cluster-prod-01", ["cluster-upi-01", "cluster-upi-02"]],
    )
    type: Optional[SegmentType] = Field(
        default=None,
        description="Type to allocate the segment as — required with a cluster_name, forbidden without one",
        examples=["HC"],
    )

    @model_validator(mode="after")
    def _type_goes_with_cluster(self) -> "SegmentClustersUpdate":
        names = self.cluster_name if isinstance(self.cluster_name, list) else [self.cluster_name or ""]
        assigning = any(name.strip() for name in names)
        # an empty list assigns nothing — it releases, like an empty string
        if assigning and isinstance(self.cluster_name, list) and self.type != MULTI_CLUSTER_TYPE:
            raise ValueError(f"a list of cluster names is only accepted for type {MULTI_CLUSTER_TYPE}")
        if assigning and self.type is None:
            raise ValueError("type is required when assigning a cluster_name")
        if not assigning and self.type is not None:
            raise ValueError("type is only accepted with a cluster_name — releasing clears it")
        return self

    model_config = {
        "extra": "forbid",
        "json_schema_extra": {
            "examples": [
                {
                    "segment": "192.168.1.0/24",
                    "cluster_name": "cluster-prod-01",
                    "type": "HC"
                }
            ]
        }
    }


class SegmentRelease(BaseModel):
    """Request for POST /api/segments/release, keyed by the segment CIDR.

    The CIDR is globally unique, so it alone identifies the allocation — no
    site or type is needed (or accepted). `cluster_name` is optional and
    applies to UPI segments only: it removes that one cluster from the shared
    segment, which returns to Available when its last cluster leaves. Without
    it the whole segment is released, whatever its type.
    """
    segment: str = Field(..., description="Network segment in CIDR notation (unique per segment)", examples=["192.168.1.0/24"])
    cluster_name: Optional[str] = Field(
        default=None,
        description="UPI segments only: release just this cluster from the segment",
        examples=["cluster-upi-01"],
    )

    model_config = {
        "extra": "forbid",
        "json_schema_extra": {
            "examples": [
                {
                    "segment": "192.168.1.0/24"
                }
            ]
        }
    }



# ---------------------------------------------------------------------------
# Layer 2 — storage arrays and the clusters attached to them
# (their own collection; see src/database/mongo_layer2.py)
# ---------------------------------------------------------------------------

# Derived from the vendor profiles so a vendor can't be accepted here without a
# profile describing its networks (and vice versa).
Layer2Vendor = Literal[tuple(LAYER2_VENDOR_PROFILES)]  # type: ignore[valid-type]

class Layer2SegmentPair(BaseModel):
    """One VLAN and the subnet carried on it. Kept as a pair so the two can
    never drift apart (separate lists of VLANs and subnets would be matched by
    position)."""
    vlan_id: int = Field(ge=1, le=4094, description="VLAN ID (1-4094)", examples=[108])
    segment: str = Field(..., description="Subnet in CIDR notation", examples=["10.1.0.0/16"])

    model_config = {"extra": "forbid"}


class Layer2Array(BaseModel):
    """A storage array as created (POST /api/layer2-segments).

    `networks` are the array's own VLAN/subnet pairs — for PowerFlex exactly
    four /16s (LAYER2_VENDOR_PROFILES). Clusters are NOT given here: they are
    attached by POST /api/layer2-segments/allocate, which carves each cluster's
    subnets out of these networks.
    """
    vendor: Layer2Vendor = Field(..., description="Storage vendor", examples=["PowerFlex"])
    site: str = Field(..., description="Site name (must be one of the configured sites)", examples=["site1"])
    storage_name: str = Field(..., description="Storage array name — unique, the array's identifier", examples=["pflex-s1-01"])
    networks: List[Layer2SegmentPair] = Field(..., min_length=1, description="The array's VLAN/network pairs")

    model_config = {
        "extra": "forbid",
        "json_schema_extra": {
            "examples": [
                {
                    "vendor": "PowerFlex",
                    "site": "site1",
                    "storage_name": "pflex-s1-01",
                    "networks": [
                        {"vlan_id": 7, "segment": "10.1.0.0/16"},
                        {"vlan_id": 42, "segment": "10.2.0.0/16"},
                        {"vlan_id": 108, "segment": "10.3.0.0/16"},
                        {"vlan_id": 215, "segment": "10.4.0.0/16"},
                    ],
                }
            ]
        },
    }


class Layer2AllocationRequest(BaseModel):
    """Request for POST /api/layer2-segments/allocate: attach a cluster to a
    storage array.

    The cluster gets one subnet carved out of each of the array's networks (the
    lowest free one, at the same offset in every network), on the array's
    VLANs. Idempotent per (storage_name, cluster_name): attaching an attached
    cluster returns its existing segments — or 409 if it was attached for a
    different owner. A cluster can be on only ONE array per vendor: 409 if it
    is attached to another array of this vendor. `site` and `vendor` must match
    the array's.
    """
    cluster_name: str = Field(..., description="Cluster to attach", examples=["ocp4-prod-a"])
    site: str = Field(..., description="The array's site", examples=["site1"])
    vendor: Layer2Vendor = Field(..., description="The array's vendor", examples=["PowerFlex"])
    storage_name: str = Field(..., description="Storage array to attach the cluster to", examples=["pflex-s1-01"])
    owner: str = Field(
        ...,
        description="Who the cluster's segments are allocated for — any name (letters, numbers, "
                    "hyphens, underscores, dots); matched exactly, case included",
        examples=["OCP"],
    )

    model_config = {
        "extra": "forbid",
        "json_schema_extra": {
            "examples": [
                {"cluster_name": "ocp4-prod-a", "site": "site1", "vendor": "PowerFlex",
                 "storage_name": "pflex-s1-01", "owner": "OCP"}
            ]
        },
    }


class Layer2AllocationResponse(BaseModel):
    vendor: Layer2Vendor
    site: str
    storage_name: str
    cluster_name: str
    owner: str
    allocated_at: datetime
    segments: List[Layer2SegmentPair]


class Layer2Release(BaseModel):
    """Request for POST /api/layer2-segments/release: detach a cluster from an
    array (its subnets become free again). Idempotent."""
    storage_name: str = Field(..., description="Storage array name", examples=["pflex-s1-01"])
    cluster_name: str = Field(..., description="Cluster to detach", examples=["ocp4-prod-a"])

    model_config = {
        "extra": "forbid",
        "json_schema_extra": {"examples": [{"storage_name": "pflex-s1-01", "cluster_name": "ocp4-prod-a"}]},
    }
