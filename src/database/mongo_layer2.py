"""
MongoDB Layer 2 Operations

A layer 2 entry is ONE SET of VLAN/subnet pairs connecting a cluster to a
storage system. A storage system (e.g. one PowerFlex cluster) serves many
OpenShift clusters, so it appears on MANY entries — `storage_name` is not a
key. An entry is identified by any of its subnets, each of which is unique
across all layer 2 entries:

    {
        "_id":          ObjectId,      # internal only
        "vendor":       str,           # e.g. "PowerFlex" — fixed at creation
        "site":         str,           # canonical configured site name
        "storage_name": str,           # the storage system (shared by many entries)
        "segments":     [{"vlan_id": int, "segment": str}, ...],
        "status":       "Available" | "Allocated",
        "cluster_name": str | None,    # allocation state
        "owner":        str | None,    # "OCP" | "Redbull" — allocation state
        "allocated_at": datetime | None,
    }

These live in their own collection, apart from the layer 3 segments, and are
validated only against each other. There is no cache here (unlike the
segments list): the collection is small, and every read is fresh.
"""

import logging
from datetime import datetime, timezone
from typing import Optional, List, Dict, Any

from bson import ObjectId
from pymongo import ReturnDocument

from .mongo_client import get_layer2_collection
from .mongo_segments import STATUS_AVAILABLE, STATUS_ALLOCATED

logger = logging.getLogger(__name__)

_SORT = [("site", 1), ("storage_name", 1), ("segments.0.vlan_id", 1)]


def _doc_to_entry(doc: Dict[str, Any]) -> Dict[str, Any]:
    result = dict(doc)
    result["_id"] = str(result["_id"])
    return result


async def get_layer2_entries(
    site: Optional[str] = None,
    status: Optional[str] = None,
    vendor: Optional[str] = None,
    owner: Optional[str] = None,
    storage_name: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """Return layer 2 entries matching every given filter (exact match —
    callers canonicalise site, status, vendor and owner first)."""
    query: Dict[str, Any] = {}
    for field, value in (
        ("site", site), ("status", status), ("vendor", vendor),
        ("owner", owner), ("storage_name", storage_name),
    ):
        if value is not None:
            query[field] = value
    docs = await get_layer2_collection().find(query).sort(_SORT).to_list(length=None)
    return [_doc_to_entry(d) for d in docs]


async def get_layer2_entry_by_segment(segment: str) -> Optional[Dict[str, Any]]:
    """Return the entry holding this subnet (unique across layer 2), or None."""
    doc = await get_layer2_collection().find_one({"segments.segment": segment})
    return _doc_to_entry(doc) if doc else None


async def create_layer2_entry(document: Dict[str, Any]) -> Dict[str, Any]:
    """Insert a new entry. It is born Available, with no cluster or owner.

    Raises pymongo DuplicateKeyError if a unique index rejects it (the caller
    has already validated, so that only happens on a concurrent create).
    """
    col = get_layer2_collection()
    doc = {k: v for k, v in document.items() if k != "_id"}
    doc.update({
        "status": STATUS_AVAILABLE,
        "cluster_name": None,
        "owner": None,
        "allocated_at": None,
    })
    result = await col.insert_one(doc)
    created = await col.find_one({"_id": result.inserted_id})
    return _doc_to_entry(created)


async def delete_available_layer2_entry(entry_id: str) -> bool:
    """Delete an entry (by its resolved internal id) only while it is
    Available — the status condition is part of the delete, so a concurrent
    allocation can't be deleted from under its cluster."""
    result = await get_layer2_collection().delete_one(
        {"_id": ObjectId(entry_id), "status": STATUS_AVAILABLE}
    )
    return result.deleted_count > 0


async def find_layer2_allocation(cluster_name: str, site: str, storage_name: str) -> Optional[Dict[str, Any]]:
    """Return the entry a cluster already holds on this storage system, if any.

    A cluster may connect to many storage systems (even of one vendor), but to
    each one through a single entry."""
    doc = await get_layer2_collection().find_one({
        "cluster_name": cluster_name,
        "site": site,
        "storage_name": storage_name,
        "status": STATUS_ALLOCATED,
    })
    return _doc_to_entry(doc) if doc else None


async def allocate_layer2_entry(
    site: str, vendor: str, storage_name: str, cluster_name: str, owner: str
) -> Optional[Dict[str, Any]]:
    """Atomically take one Available entry on `storage_name` (of `vendor`, at
    `site`) and allocate it.

    find_one_and_update makes the pick and the write one operation, so two
    concurrent callers can never receive the same entry. Raises pymongo
    DuplicateKeyError if this cluster already holds an entry on this storage
    system — the partial unique index on Allocated entries backs up the caller's
    idempotency check against a concurrent duplicate request.
    """
    doc = await get_layer2_collection().find_one_and_update(
        {"site": site, "vendor": vendor, "storage_name": storage_name, "status": STATUS_AVAILABLE},
        {"$set": {
            "status": STATUS_ALLOCATED,
            "cluster_name": cluster_name,
            "owner": owner,
            "allocated_at": datetime.now(timezone.utc),
        }},
        sort=[("segments.0.vlan_id", 1)],
        return_document=ReturnDocument.AFTER,
    )
    return _doc_to_entry(doc) if doc else None


async def release_layer2_entry(entry_id: str) -> bool:
    """Allocated -> Available (by resolved internal id), clearing the
    allocation state (cluster, owner, allocated_at). Returns True if modified."""
    result = await get_layer2_collection().update_one(
        {"_id": ObjectId(entry_id), "status": STATUS_ALLOCATED},
        {"$set": {
            "status": STATUS_AVAILABLE,
            "cluster_name": None,
            "owner": None,
            "allocated_at": None,
        }},
    )
    return result.modified_count > 0


async def _drop_index_if_present(col, name: str) -> None:
    # Checked first: drop_index on a missing index does not reliably raise
    # (it doesn't on Mongo 8), so a bare try/drop would log a drop on every
    # startup. index_information() on a missing collection is just {}.
    if name not in await col.index_information():
        return
    await col.drop_index(name)
    logger.info("Dropped superseded index %s on '%s'", name, col.name)


async def ensure_layer2_indexes() -> None:
    """Create the layer 2 collection's indexes (idempotent)."""
    col = get_layer2_collection()
    # storage_name used to be unique (one entry per storage system). A storage
    # system serves many clusters, so it now appears on many entries; and the
    # allocator now selects by storage_name too.
    await _drop_index_if_present(col, "storage_name_unique")
    await _drop_index_if_present(col, "site_vendor_status_idx")
    # Idempotency used to be one entry per (cluster, site, vendor); a cluster
    # may connect to several storage systems of one vendor, so it is now one
    # entry per (cluster, site, storage system).
    await _drop_index_if_present(col, "cluster_site_vendor_allocated_unique")

    # Multikey: one VLAN per site across all layer 2 entries. A multikey unique
    # index does NOT reject a duplicate inside a single document, so the
    # service also checks an entry's own pairs.
    await col.create_index(
        [("site", 1), ("segments.vlan_id", 1)], unique=True, name="site_vlan_unique"
    )
    # Every subnet belongs to exactly one entry — which is what lets any of an
    # entry's subnets identify it. Partial overlaps are caught by the service.
    await col.create_index("segments.segment", unique=True, name="segment_unique")
    # The atomic allocator's selector.
    await col.create_index(
        [("site", 1), ("vendor", 1), ("storage_name", 1), ("status", 1)],
        name="site_vendor_storage_status_idx",
    )
    # One allocation per (cluster, site, storage system): makes allocate
    # idempotent even under concurrent duplicate requests.
    await col.create_index(
        [("cluster_name", 1), ("site", 1), ("storage_name", 1)],
        unique=True,
        partialFilterExpression={"status": STATUS_ALLOCATED},
        name="cluster_site_storage_allocated_unique",
    )
    logger.info("Indexes ensured on '%s' collection", col.name)
