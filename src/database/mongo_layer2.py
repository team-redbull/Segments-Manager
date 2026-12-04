"""
MongoDB Layer 2 Operations

A layer 2 entry is ONE STORAGE ARRAY (e.g. a PowerFlex) and every cluster
attached to it:

    {
        "_id":          ObjectId,      # internal only
        "vendor":       str,           # e.g. "PowerFlex"
        "site":         str,           # canonical configured site name
        "storage_name": str,           # natural key (unique)
                                       # a cluster is on at most ONE array per vendor
        "networks":     [{"vlan_id": int, "segment": str}, ...],   # the array's
                                       # own networks — PowerFlex: four /16s
        "clusters": [                  # attached clusters (allocation state)
            {
                "cluster_name": str,
                "allocated_at": datetime,
                "segments":     [{"vlan_id": int, "segment": str}, ...],
                                       # one subnet carved out of each network,
                                       # on that network's VLAN — PowerFlex: /24s
            },
        ],
    }

VLANs repeat across an array's clusters by design: each cluster reuses the
array's VLANs, with its own subnets. There is no stored status — an array is
"Allocated" while it has clusters (derived by the service).

These live in their own collection, apart from the layer 3 segments, and are
validated only against each other. There is no cache here (unlike the
segments list): the collection is small, and every read is fresh.
"""

import logging
from typing import Optional, List, Dict, Any

from bson import ObjectId

from .mongo_client import get_layer2_collection

logger = logging.getLogger(__name__)

_SORT = [("site", 1), ("storage_name", 1)]


def _doc_to_array(doc: Dict[str, Any]) -> Dict[str, Any]:
    result = dict(doc)
    result["_id"] = str(result["_id"])
    result.setdefault("clusters", [])
    return result


async def get_layer2_arrays(query: Optional[Dict[str, Any]] = None) -> List[Dict[str, Any]]:
    """Return arrays matching a Mongo query (built by the service)."""
    docs = await get_layer2_collection().find(query or {}).sort(_SORT).to_list(length=None)
    return [_doc_to_array(d) for d in docs]


async def get_layer2_array(storage_name: str) -> Optional[Dict[str, Any]]:
    doc = await get_layer2_collection().find_one({"storage_name": storage_name})
    return _doc_to_array(doc) if doc else None


async def create_layer2_array(document: Dict[str, Any]) -> Dict[str, Any]:
    """Insert a new array with no clusters attached.

    Raises pymongo DuplicateKeyError if a unique index rejects it (the caller
    has already validated, so that only happens on a concurrent create).
    """
    col = get_layer2_collection()
    doc = {k: v for k, v in document.items() if k != "_id"}
    doc["clusters"] = []
    result = await col.insert_one(doc)
    return _doc_to_array(await col.find_one({"_id": result.inserted_id}))


async def delete_empty_layer2_array(storage_name: str) -> bool:
    """Delete an array only while no cluster is attached — the condition is
    part of the delete, so a concurrent attach can't be deleted from under it."""
    result = await get_layer2_collection().delete_one(
        {"storage_name": storage_name, "clusters.0": {"$exists": False}}
    )
    return result.deleted_count > 0


async def attach_layer2_cluster(array_id: str, cluster: Dict[str, Any]) -> bool:
    """Push a cluster onto an array, ATOMICALLY conditioned on the cluster not
    being attached yet and none of its subnets being taken. Returns False when
    a concurrent attach got there first (the caller re-reads and retries).

    Raises pymongo DuplicateKeyError if the cluster is attached to another
    array of the same vendor (array_vendor_cluster_unique)."""
    subnets = [s["segment"] for s in cluster["segments"]]
    result = await get_layer2_collection().update_one(
        {
            "_id": ObjectId(array_id),
            "clusters.cluster_name": {"$ne": cluster["cluster_name"]},
            "clusters.segments.segment": {"$nin": subnets},
        },
        {"$push": {"clusters": cluster}},
    )
    return result.modified_count > 0


async def detach_layer2_cluster(storage_name: str, cluster_name: str) -> bool:
    """Remove a cluster from an array. Returns True if it was attached."""
    result = await get_layer2_collection().update_one(
        {"storage_name": storage_name},
        {"$pull": {"clusters": {"cluster_name": cluster_name}}},
    )
    return result.modified_count > 0


# ---------------------------------------------------------------------------
# Startup: indexes
# ---------------------------------------------------------------------------

# Every index an earlier layer 2 model created. Dropped (if present) on startup.
_SUPERSEDED_INDEXES = (
    "storage_name_unique",                    # v0.1.16: one doc per storage system
    "site_vendor_status_idx",                 # v0.1.16
    "cluster_site_vendor_allocated_unique",   # v0.1.16
    "site_vlan_unique",                       # v0.1.16-19: on segments.vlan_id
    "segment_unique",                         # v0.1.16-19: on segments.segment
    "site_vendor_storage_status_idx",         # v0.1.19
    "cluster_site_storage_allocated_unique",  # v0.1.19
)


async def _drop_index_if_present(col, name: str) -> None:
    # Checked first: drop_index on a missing index does not reliably raise
    # (it doesn't on Mongo 8), so a bare try/drop would log a drop on every
    # startup. index_information() on a missing collection is just {}.
    if name not in await col.index_information():
        return
    await col.drop_index(name)
    logger.info("Dropped superseded index %s on '%s'", name, col.name)


async def ensure_layer2_indexes() -> None:
    """Drop superseded indexes and create the array indexes (idempotent)."""
    col = get_layer2_collection()
    # Clusters used to carry an `owner`; it was dropped from the API, so
    # unset it from stored clusters rather than keep serving it on GET.
    result = await col.update_many(
        {"clusters.owner": {"$exists": True}}, {"$unset": {"clusters.$[].owner": ""}},
    )
    if result.modified_count:
        logger.info(f"Removed the retired `owner` from clusters of {result.modified_count} layer 2 array(s)")
    # An earlier model's unique index on {site, segments.vlan_id} would see
    # every array as (site, null) and refuse a second array at a site.
    for name in _SUPERSEDED_INDEXES:
        await _drop_index_if_present(col, name)

    await col.create_index("storage_name", unique=True, name="array_storage_name_unique")
    # Multikey: an array VLAN is unique per site across arrays. A multikey
    # unique index does NOT reject a duplicate inside one document, so the
    # service also checks an array's own networks.
    await col.create_index(
        [("site", 1), ("networks.vlan_id", 1)], unique=True, name="array_site_vlan_unique",
    )
    # Exact-duplicate backstop; partial overlaps are checked by the service.
    await col.create_index(
        "networks.segment", unique=True, name="array_network_unique"
    )
    await col.create_index("clusters.cluster_name", name="array_cluster_idx")
    # A cluster attaches to at most ONE array per vendor. Multikey unique
    # indexes compare across documents (exactly this rule) but not within one
    # (the attach condition covers that). Partial: an array with no clusters
    # would index as (vendor, null), so two empty arrays would collide.
    await col.create_index(
        [("vendor", 1), ("clusters.cluster_name", 1)], unique=True,
        partialFilterExpression={"clusters.cluster_name": {"$exists": True}},
        name="array_vendor_cluster_unique",
    )
    logger.info("Indexes ensured on '%s' collection", col.name)
