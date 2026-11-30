"""Layer 2 entries: one storage system and its VLAN/subnet pairs.

Stored in their own collection (MONGODB_LAYER2_COLLECTION), apart from the
layer 3 segments, and validated only against each other. Lifecycle mirrors the
segments': Available -> Allocated -> Available, where cluster_name and owner
are allocation state (set by allocate, cleared by release).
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
    async def _get_or_404(storage_name: str) -> Dict[str, Any]:
        entry = await DatabaseUtils.get_layer2_entry(storage_name.strip())
        if not entry:
            raise HTTPException(status_code=404, detail=f"Layer 2 entry not found: {storage_name}")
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
    def _existing_or_conflict(existing: Dict[str, Any], owner: str) -> Layer2AllocationResponse:
        """Idempotent re-allocation: same owner gets the same entry back; a
        different owner is a conflict rather than a silent overwrite."""
        if existing.get("owner") != owner:
            raise HTTPException(
                status_code=409,
                detail=f"Cluster {existing['cluster_name']} already holds layer 2 entry "
                       f"'{existing['storage_name']}' at {existing['site']} for owner "
                       f"{existing.get('owner')}, not {owner}",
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
    ) -> List[Dict[str, Any]]:
        """List entries. Filters are exact, except site and status, which are
        case-insensitive like the segments list. An unknown site or status
        matches nothing."""
        if site is not None:
            site = resolve_site(site) or site
        if status is not None:
            status = _STATUSES.get(status.strip().lower(), status)
        return await DatabaseUtils.get_layer2_entries(site=site, status=status, vendor=vendor, owner=owner)

    @staticmethod
    @handle_db_errors
    @retry_on_network_error(max_retries=3)
    @log_operation_timing("get_layer2_entry", threshold_ms=500)
    async def get_entry(storage_name: str) -> Dict[str, Any]:
        return await Layer2Service._get_or_404(storage_name)

    @staticmethod
    @handle_db_errors
    @retry_on_network_error(max_retries=3)
    @log_operation_timing("create_layer2_entry", threshold_ms=2000)
    async def create_entry(entry: Layer2Entry) -> Dict[str, str]:
        storage_name = entry.storage_name.strip()
        logger.info(f"Creating layer 2 entry: vendor={entry.vendor}, site={entry.site}, storage={storage_name}")

        site = Layer2Service._canonical_site(entry.site)
        Validators.validate_storage_name(storage_name)
        segments = [{"vlan_id": p.vlan_id, "segment": p.segment.strip()} for p in entry.segments]
        Validators.validate_vendor_segment_count(entry.vendor, segments)

        existing = await DatabaseUtils.get_layer2_entries()
        if any(e.get("storage_name") == storage_name for e in existing):
            raise HTTPException(status_code=400, detail=f"Layer 2 entry '{storage_name}' already exists")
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
                detail="Conflicts with a layer 2 entry created concurrently (storage name, VLAN or subnet); retry",
            )

        logger.info(f"Created layer 2 entry {storage_name}")
        return {"message": "Layer 2 entry created", "storage_name": storage_name}

    @staticmethod
    @handle_db_errors
    @retry_on_network_error(max_retries=3)
    @log_operation_timing("delete_layer2_entry", threshold_ms=2000)
    async def delete_entry(storage_name: str) -> Dict[str, str]:
        entry = await Layer2Service._get_or_404(storage_name)
        if entry.get("status") == STATUS_ALLOCATED:
            raise HTTPException(status_code=400, detail="Cannot delete an allocated layer 2 entry — release it first")
        if not await DatabaseUtils.delete_available_layer2_entry(entry["storage_name"]):
            raise HTTPException(status_code=409, detail="Layer 2 entry was allocated concurrently; release it first")
        logger.info(f"Deleted layer 2 entry {entry['storage_name']}")
        return {"message": "Layer 2 entry deleted"}

    @staticmethod
    @handle_db_errors
    @retry_on_network_error(max_retries=3)
    @log_operation_timing("allocate_layer2_entry", threshold_ms=2000)
    async def allocate(request: Layer2AllocationRequest) -> Layer2AllocationResponse:
        """Allocate any Available entry of the vendor at the site.

        Idempotent per (cluster_name, site, vendor) — see _existing_or_conflict.
        """
        logger.info(
            f"Layer 2 allocation request: cluster={request.cluster_name}, site={request.site}, "
            f"vendor={request.vendor}, owner={request.owner}"
        )
        site = Layer2Service._canonical_site(request.site)
        cluster_name = request.cluster_name.strip()
        Validators.validate_cluster_name(cluster_name)

        existing = await DatabaseUtils.find_layer2_allocation(cluster_name, site, request.vendor)
        if existing:
            return Layer2Service._existing_or_conflict(existing, request.owner)

        try:
            allocated = await DatabaseUtils.allocate_layer2_entry(site, request.vendor, cluster_name, request.owner)
        except DuplicateKeyError:
            # A concurrent request for the same cluster won the race; the
            # partial unique index refused this one, so nothing was changed.
            existing = await DatabaseUtils.find_layer2_allocation(cluster_name, site, request.vendor)
            if not existing:
                raise HTTPException(status_code=409, detail="Concurrent allocation conflict; retry")
            return Layer2Service._existing_or_conflict(existing, request.owner)

        if not allocated:
            raise HTTPException(
                status_code=503,
                detail=f"No available {request.vendor} layer 2 entries at site: {site}",
            )
        logger.info(f"Allocated layer 2 entry {allocated['storage_name']} to {cluster_name} ({request.owner})")
        return Layer2Service._allocation_response(allocated)

    @staticmethod
    @handle_db_errors
    @retry_on_network_error(max_retries=3)
    @log_operation_timing("release_layer2_entry", threshold_ms=2000)
    async def release(storage_name: str) -> Dict[str, str]:
        """Allocated -> Available. Idempotent: an Available entry is a 200 no-op."""
        entry = await Layer2Service._get_or_404(storage_name)
        if entry.get("status") != STATUS_ALLOCATED:
            return {"message": "Layer 2 entry already released"}
        await DatabaseUtils.release_layer2_entry(entry["storage_name"])
        logger.info(f"Released layer 2 entry {entry['storage_name']} (was {entry.get('cluster_name')})")
        return {"message": "Layer 2 entry released successfully"}
