"""
MongoDB Layer 2 Operations

A layer 2 entry is ONE storage system and the VLAN/subnet pairs it uses:

    {
        "_id":          ObjectId,      # internal only
        "vendor":       str,           # e.g. "PowerFlex" — fixed at creation
        "site":         str,           # canonical configured site name
        "storage_name": str,           # natural key (unique + immutable)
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

from pymongo import ReturnDocument

from .mongo_client import get_layer2_collection
from .mongo_segments import STATUS_AVAILABLE, STATUS_ALLOCATED

logger = logging.getLogger(__name__)

_SORT = [("site", 1), ("storage_name", 1)]


def _doc_to_entry(doc: Dict[str, Any]) -> Dict[str, Any]:
    result = dict(doc)
    result["_id"] = str(result["_id"])
    return result


async def get_layer2_entries(
    site: Optional[str] = None,
    status: Optional[str] = None,
    vendor: Optional[str] = None,
    owner: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """Return layer 2 entries matching every given filter (exact match —
    callers canonicalise site, status, vendor and owner first)."""
    query: Dict[str, Any] = {}
    for field, value in (("site", site), ("status", status), ("vendor", vendor), ("owner", owner)):
        if value is not None:
            query[field] = value
    docs = await get_layer2_collection().find(query).sort(_SORT).to_list(length=None)
    return [_doc_to_entry(d) for d in docs]


async def get_layer2_entry(storage_name: str) -> Optional[Dict[str, Any]]:
    """Return one entry by its storage name (unique index), or None."""
    doc = await get_layer2_collection().find_one({"storage_name": storage_name})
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


async def delete_available_layer2_entry(storage_name: str) -> bool:
    """Delete an entry only while it is Available — the status condition is
    part of the delete, so a concurrent allocation can't be deleted from under
    its cluster. Returns True if a document was deleted."""
    result = await get_layer2_collection().delete_one(
        {"storage_name": storage_name, "status": STATUS_AVAILABLE}
    )
    return result.deleted_count > 0


async def find_layer2_allocation(cluster_name: str, site: str, vendor: str) -> Optional[Dict[str, Any]]:
    """Return the entry a cluster already holds for (site, vendor), if any."""
    doc = await get_layer2_collection().find_one({
        "cluster_name": cluster_name,
        "site": site,
        "vendor": vendor,
        "status": STATUS_ALLOCATED,
    })
    return _doc_to_entry(doc) if doc else None


async def allocate_layer2_entry(
    site: str, vendor: str, cluster_name: str, owner: str
) -> Optional[Dict[str, Any]]:
    """Atomically take one Available entry of `vendor` at `site` and allocate it.

    find_one_and_update makes the pick and the write one operation, so two
    concurrent callers can never receive the same entry. Raises pymongo
    DuplicateKeyError if this cluster already holds an entry for (site, vendor)
    — the partial unique index on Allocated entries backs up the caller's
    idempotency check against a concurrent duplicate request.
    """
    doc = await get_layer2_collection().find_one_and_update(
        {"site": site, "vendor": vendor, "status": STATUS_AVAILABLE},
        {"$set": {
            "status": STATUS_ALLOCATED,
            "cluster_name": cluster_name,
            "owner": owner,
            "allocated_at": datetime.now(timezone.utc),
        }},
        sort=[("storage_name", 1)],
        return_document=ReturnDocument.AFTER,
    )
    return _doc_to_entry(doc) if doc else None


async def release_layer2_entry(storage_name: str) -> bool:
    """Allocated -> Available, clearing the allocation state (cluster, owner,
    allocated_at). Returns True if the entry was modified."""
    result = await get_layer2_collection().update_one(
        {"storage_name": storage_name, "status": STATUS_ALLOCATED},
        {"$set": {
            "status": STATUS_AVAILABLE,
            "cluster_name": None,
            "owner": None,
            "allocated_at": None,
        }},
    )
    return result.modified_count > 0


async def ensure_layer2_indexes() -> None:
    """Create the layer 2 collection's indexes (idempotent)."""
    col = get_layer2_collection()
    await col.create_index("storage_name", unique=True, name="storage_name_unique")
    # Multikey: one VLAN per site across all layer 2 entries. A multikey unique
    # index does NOT reject a duplicate inside a single document, so the
    # service also checks an entry's own pairs.
    await col.create_index(
        [("site", 1), ("segments.vlan_id", 1)], unique=True, name="site_vlan_unique"
    )
    # Exact-duplicate backstop; partial overlaps are caught by the service.
    await col.create_index("segments.segment", unique=True, name="segment_unique")
    # The atomic allocator's selector.
    await col.create_index(
        [("site", 1), ("vendor", 1), ("status", 1)], name="site_vendor_status_idx"
    )
    # One allocation per (cluster, site, vendor): makes allocate idempotent
    # even under concurrent duplicate requests.
    await col.create_index(
        [("cluster_name", 1), ("site", 1), ("vendor", 1)],
        unique=True,
        partialFilterExpression={"status": STATUS_ALLOCATED},
        name="cluster_site_vendor_allocated_unique",
    )
    logger.info("Indexes ensured on '%s' collection", col.name)
