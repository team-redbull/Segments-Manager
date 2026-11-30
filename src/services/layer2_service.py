"""Layer 2 entries: one set of VLAN/subnet pairs on a storage system.

Stored in their own collection (MONGODB_LAYER2_COLLECTION), apart from the
layer 3 segments, and validated only against each other.

- A storage system (storage_name) serves many OpenShift clusters, so it
  appears on many entries.
- A cluster may connect to many storage systems, even of one vendor, through
  one entry per storage system.
- Every subnet is unique across layer 2, so any of an entry's subnets
  identifies it (get, delete, release).

Lifecycle mirrors the segments': Available -> Allocated -> Available, where
cluster_name and owner are allocation state (set by allocate, cleared by
release).
"""

import logging
from typing import Optional, List, Dict, Any

from fastapi import HTTPException
from pymongo.errors import DuplicateKeyError

from ..config.settings import resolve_site
from ..database import STATUS_AVAILABLE, STATUS_ALLOCATED
from ..models.schemas import Layer2Entry, Layer2AllocationRequest, Layer2AllocationResponse
from ..utils.database_utils import DatabaseUtils
from ..utils.validators import Validators
from ..utils.error_handlers import handle_db_errors, retry_on_network_error
from ..utils.logging_decorators import log_operation_timing

logger = logging.getLogger(__name__)

_STATUSES = {s.lower(): s for s in (STATUS_AVAILABLE, STATUS_ALLOCATED)}


class Layer2Service:
    """Service class for layer 2 entries"""

    @staticmethod
    def _canonical_site(site: str) -> str:
        """Validate a site and return its configured spelling, so every stored
        entry uses one spelling and queries can match exactly."""
        Validators.validate_site(site)
        return resolve_site(site)

    @staticmethod
    async def _get_or_404(segment: str) -> Dict[str, Any]:
        """Resolve an entry by any one of its subnets."""
        entry = await DatabaseUtils.get_layer2_entry_by_segment(segment.strip())
        if not entry:
            raise HTTPException(status_code=404, detail=f"No layer 2 entry holds segment {segment}")
        return entry

    @staticmethod
    def _allocation_response(entry: Dict[str, Any]) -> Layer2AllocationResponse:
        return Layer2AllocationResponse(
            vendor=entry["vendor"],
            site=entry["site"],
            storage_name=entry["storage_name"],
            segments=entry["segments"],
            cluster_name=entry["cluster_name"],
            owner=entry["owner"],
            allocated_at=entry["allocated_at"],
        )

    @staticmethod
    def _existing_or_conflict(existing: Dict[str, Any], request: Layer2AllocationRequest) -> Layer2AllocationResponse:
        """Idempotent re-allocation: the same request gets the same entry back;
        a different owner or vendor is a conflict rather than a silent
        overwrite or a silent substitute."""
        for field in ("owner", "vendor"):
            if existing.get(field) != getattr(request, field):
                raise HTTPException(
                    status_code=409,
                    detail=f"Cluster {existing['cluster_name']} already holds layer 2 segments on "
                           f"'{existing['storage_name']}' at {existing['site']} with {field} "
                           f"{existing.get(field)}, not {getattr(request, field)}",
                )
        return Layer2Service._allocation_response(existing)

    @staticmethod
    @handle_db_errors
    @retry_on_network_error(max_retries=3)
    @log_operation_timing("get_layer2_entries", threshold_ms=1000)
    async def get_entries(
        site: Optional[str] = None,
        status: Optional[str] = None,
        vendor: Optional[str] = None,
        owner: Optional[str] = None,
        storage_name: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        """List entries. Filters are exact, except site and status, which are
        case-insensitive like the segments list. An unknown site or status
        matches nothing."""
        if site is not None:
            site = resolve_site(site) or site
        if status is not None:
            status = _STATUSES.get(status.strip().lower(), status)
        return await DatabaseUtils.get_layer2_entries(
            site=site, status=status, vendor=vendor, owner=owner, storage_name=storage_name
        )

    @staticmethod
    @handle_db_errors
    @retry_on_network_error(max_retries=3)
    @log_operation_timing("get_layer2_entry_by_segment", threshold_ms=500)
    async def get_entry(segment: str) -> Dict[str, Any]:
        return await Layer2Service._get_or_404(segment)

    @staticmethod
    @handle_db_errors
    @retry_on_network_error(max_retries=3)
    @log_operation_timing("create_layer2_entry", threshold_ms=2000)
    async def create_entry(entry: Layer2Entry) -> Dict[str, Any]:
        storage_name = entry.storage_name.strip()
        logger.info(f"Creating layer 2 entry: vendor={entry.vendor}, site={entry.site}, storage={storage_name}")

        site = Layer2Service._canonical_site(entry.site)
        Validators.validate_storage_name(storage_name)
        segments = [{"vlan_id": p.vlan_id, "segment": p.segment.strip()} for p in entry.segments]
        Validators.validate_vendor_segment_count(entry.vendor, segments)

        existing = await DatabaseUtils.get_layer2_entries()
        Validators.validate_layer2_pairs(site, segments, existing)

        try:
            await DatabaseUtils.create_layer2_entry({
                "vendor": entry.vendor,
                "site": site,
                "storage_name": storage_name,
                "segments": segments,
            })
        except DuplicateKeyError:
            # Validation passed, so a unique index only fires on a concurrent create.
            raise HTTPException(
                status_code=409,
                detail="Conflicts with a layer 2 entry created concurrently (VLAN or subnet); retry",
            )

        logger.info(f"Created layer 2 entry on {storage_name}: {[s['segment'] for s in segments]}")
        return {
            "message": "Layer 2 entry created",
            "storage_name": storage_name,
            "segments": [s["segment"] for s in segments],
        }

    @staticmethod
    @handle_db_errors
    @retry_on_network_error(max_retries=3)
    @log_operation_timing("delete_layer2_entry", threshold_ms=2000)
    async def delete_entry(segment: str) -> Dict[str, str]:
        entry = await Layer2Service._get_or_404(segment)
        if entry.get("status") == STATUS_ALLOCATED:
            raise HTTPException(status_code=400, detail="Cannot delete an allocated layer 2 entry — release it first")
        if not await DatabaseUtils.delete_available_layer2_entry(entry["_id"]):
            raise HTTPException(status_code=409, detail="Layer 2 entry was allocated concurrently; release it first")
        logger.info(f"Deleted layer 2 entry on {entry['storage_name']} holding {segment}")
        return {"message": "Layer 2 entry deleted"}

    @staticmethod
    @handle_db_errors
    @retry_on_network_error(max_retries=3)
    @log_operation_timing("allocate_layer2_entry", threshold_ms=2000)
    async def allocate(request: Layer2AllocationRequest) -> Layer2AllocationResponse:
        """Allocate any Available entry on the named storage system.

        Idempotent per (cluster_name, site, storage_name) — see _existing_or_conflict.
        """
        logger.info(
            f"Layer 2 allocation request: cluster={request.cluster_name}, site={request.site}, "
            f"vendor={request.vendor}, storage={request.storage_name}, owner={request.owner}"
        )
        site = Layer2Service._canonical_site(request.site)
        cluster_name = request.cluster_name.strip()
        storage_name = request.storage_name.strip()
        Validators.validate_cluster_name(cluster_name)
        Validators.validate_storage_name(storage_name)

        existing = await DatabaseUtils.find_layer2_allocation(cluster_name, site, storage_name)
        if existing:
            return Layer2Service._existing_or_conflict(existing, request)

        try:
            allocated = await DatabaseUtils.allocate_layer2_entry(
                site, request.vendor, storage_name, cluster_name, request.owner
            )
        except DuplicateKeyError:
            # A concurrent request for the same cluster and storage won the
            # race; the partial unique index refused this one, so nothing changed.
            existing = await DatabaseUtils.find_layer2_allocation(cluster_name, site, storage_name)
            if not existing:
                raise HTTPException(status_code=409, detail="Concurrent allocation conflict; retry")
            return Layer2Service._existing_or_conflict(existing, request)

        if not allocated:
            raise HTTPException(
                status_code=503,
                detail=f"No available {request.vendor} layer 2 segments on '{storage_name}' at site: {site}",
            )
        logger.info(
            f"Allocated layer 2 segments {[s['segment'] for s in allocated['segments']]} on "
            f"{storage_name} to {cluster_name} ({request.owner})"
        )
        return Layer2Service._allocation_response(allocated)

    @staticmethod
    @handle_db_errors
    @retry_on_network_error(max_retries=3)
    @log_operation_timing("release_layer2_entry", threshold_ms=2000)
    async def release(segment: str) -> Dict[str, str]:
        """Allocated -> Available, by any one of the entry's subnets.
        Idempotent: an Available entry is a 200 no-op."""
        entry = await Layer2Service._get_or_404(segment)
        if entry.get("status") != STATUS_ALLOCATED:
            return {"message": "Layer 2 entry already released"}
        await DatabaseUtils.release_layer2_entry(entry["_id"])
        logger.info(
            f"Released layer 2 entry on {entry['storage_name']} holding {segment} "
            f"(was {entry.get('cluster_name')})"
        )
        return {"message": "Layer 2 entry released successfully"}
