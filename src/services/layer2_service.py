"""Layer 2: storage arrays and the clusters attached to them.

Stored in their own collection (MONGODB_LAYER2_COLLECTION), apart from the
layer 3 segments, and validated only against each other.

- An ARRAY (storage_name, unique) exposes its vendor's networks — PowerFlex:
  four VLAN -> /16 pairs.
- Many clusters attach to one array; each gets one /24 carved out of each of
  the array's networks, on the same VLANs. The allocator picks the lowest
  offset free in every network, so a cluster's four subnets line up
  (10.1.N.0/24, 10.2.N.0/24, ...). N runs over LAYER2_CLUSTER_OFFSETS
  (default 2-254), so the first and last /24s of a network are never
  handed out, minus the offsets LAYER2_EXCLUDED_SEGMENTS lists for the
  array.
- A cluster attaches to at most ONE array per vendor (it may have arrays of
  other vendors). Enforced by a unique index, so concurrent attaches of one
  cluster to two arrays of a vendor can't both succeed.
"""

import asyncio
import ipaddress
import logging
import random
from typing import Optional, List, Dict, Any

from fastapi import HTTPException
from pymongo.errors import DuplicateKeyError

from ..config.constants import LAYER2_VENDOR_PROFILES
from ..config.settings import (
    resolve_site, LAYER2_FIRST_CLUSTER_OFFSET, LAYER2_LAST_CLUSTER_OFFSET, LAYER2_EXCLUDED_SEGMENTS,
)
from ..database import STATUS_AVAILABLE, STATUS_ALLOCATED
from ..models.schemas import Layer2Array, Layer2AllocationRequest, Layer2AllocationResponse
from ..utils.database_utils import DatabaseUtils
from ..utils.validators import Validators
from ..utils.error_handlers import handle_db_errors, retry_on_network_error
from ..utils.logging_decorators import log_operation_timing
from ..utils.time_utils import get_current_utc

logger = logging.getLogger(__name__)

_STATUSES = {s.lower(): s for s in (STATUS_AVAILABLE, STATUS_ALLOCATED)}

# A concurrent attach to the same array can take the offset this call chose;
# the attach is conditional, so the loser re-reads and picks again. Every racer
# picks the same lowest offset, so each round has one winner: retry generously,
# with a small growing random backoff so the racers spread out.
_ATTACH_ATTEMPTS = 30
_ATTACH_BACKOFF_S = 0.01


def _range_slots() -> range:
    """LAYER2_CLUSTER_OFFSETS, inclusive (default 2-254 — for a /16 split into
    /24s, 10.1.2.0/24 .. 10.1.254.0/24). Startup has checked it fits every
    vendor's network."""
    return range(LAYER2_FIRST_CLUSTER_OFFSET, LAYER2_LAST_CLUSTER_OFFSET + 1)


def _offsets_covered(array: Dict[str, Any], subnets) -> set:
    """Every /cluster_prefix offset that any of `subnets` overlaps, in any of
    the array's networks. A subnet narrower than a cluster's covers the one
    offset containing it; a wider one, every offset it spans."""
    profile = LAYER2_VENDOR_PROFILES[array["vendor"]]
    shift = 32 - profile["cluster_prefix"]
    networks = [ipaddress.ip_network(n["segment"]) for n in array["networks"]]

    covered = set()
    for sub in subnets:
        for net in networks:
            if sub.version == net.version and sub.overlaps(net):
                base = int(net.network_address)
                lo = max(int(sub.network_address), base)
                hi = min(int(sub.broadcast_address), int(net.broadcast_address))
                covered.update(range((lo - base) >> shift, ((hi - base) >> shift) + 1))
    return covered


def _used_offsets(array: Dict[str, Any]) -> set:
    """Every offset taken by an attached cluster."""
    return _offsets_covered(array, [
        ipaddress.ip_network(pair["segment"], strict=False)
        for cluster in array.get("clusters") or []
        for pair in cluster.get("segments") or []
    ])


def _excluded_offsets(array: Dict[str, Any]) -> set:
    """The offsets LAYER2_EXCLUDED_SEGMENTS keeps out of this array — in every
    network, since a cluster takes the same offset in all of them."""
    return _offsets_covered(array, LAYER2_EXCLUDED_SEGMENTS.get(array["storage_name"], ()))


def _slots(array: Dict[str, Any]) -> List[int]:
    """The offsets this array may hand out, lowest first: the configured range
    minus the array's exclusions."""
    excluded = _excluded_offsets(array)
    return [o for o in _range_slots() if o not in excluded]


def _with_derived(array: Dict[str, Any]) -> Dict[str, Any]:
    """Add the read-only fields the API serves: status (Allocated while any
    cluster is attached), and the array's cluster capacity."""
    clusters = array.get("clusters") or []
    if array.get("vendor") in LAYER2_VENDOR_PROFILES:
        slots = _slots(array)
        capacity = len(slots)
        # count taken slots, not clusters: a cluster attached outside the
        # allocatable offsets (before the range or exclusions were set or
        # changed) does not use one up
        free = len(set(slots) - _used_offsets(array))
    else:
        capacity = free = 0
    return {
        **array,
        "status": STATUS_ALLOCATED if clusters else STATUS_AVAILABLE,
        "capacity": capacity,
        "free": free,
    }


def _carve(array: Dict[str, Any]) -> Optional[List[Dict[str, Any]]]:
    """The subnets for the next cluster: the lowest offset free in EVERY
    network, one /cluster_prefix per network on that network's VLAN.
    None when the array is full."""
    profile = LAYER2_VENDOR_PROFILES[array["vendor"]]
    shift = 32 - profile["cluster_prefix"]
    networks = [ipaddress.ip_network(n["segment"]) for n in array["networks"]]
    used = _used_offsets(array)

    for offset in _slots(array):
        if offset not in used:
            return [
                {
                    "vlan_id": n["vlan_id"],
                    "segment": str(ipaddress.ip_network(
                        (int(net.network_address) + (offset << shift), profile["cluster_prefix"])
                    )),
                }
                for n, net in zip(array["networks"], networks)
            ]
    return None


class Layer2Service:
    """Service class for layer 2 storage arrays"""

    @staticmethod
    def _canonical_site(site: str) -> str:
        """Validate a site and return its configured spelling, so every stored
        array uses one spelling and queries can match exactly."""
        Validators.validate_site(site)
        return resolve_site(site)

    @staticmethod
    async def _get_or_404(storage_name: str) -> Dict[str, Any]:
        array = await DatabaseUtils.get_layer2_array(storage_name.strip())
        if not array:
            raise HTTPException(status_code=404, detail=f"Storage array not found: {storage_name}")
        return array

    @staticmethod
    def _response(array: Dict[str, Any], cluster: Dict[str, Any]) -> Layer2AllocationResponse:
        return Layer2AllocationResponse(
            vendor=array["vendor"],
            site=array["site"],
            storage_name=array["storage_name"],
            cluster_name=cluster["cluster_name"],
            allocated_at=cluster["allocated_at"],
            segments=cluster["segments"],
        )

    @staticmethod
    async def _refuse_if_on_another_array(array: Dict[str, Any], cluster_name: str) -> None:
        """One array per vendor per cluster: 409 naming the array it's on."""
        others = await DatabaseUtils.get_layer2_arrays({
            "vendor": array["vendor"],
            "clusters.cluster_name": cluster_name,
            "storage_name": {"$ne": array["storage_name"]},
        })
        if others:
            raise HTTPException(
                status_code=409,
                detail=f"Cluster {cluster_name} is already attached to {array['vendor']} array "
                       f"'{others[0]['storage_name']}' — a cluster can be on one {array['vendor']} "
                       f"array only; release it there first",
            )

    @staticmethod
    def _attached(array: Dict[str, Any], cluster_name: str) -> Optional[Dict[str, Any]]:
        return next((c for c in array.get("clusters") or [] if c.get("cluster_name") == cluster_name), None)

    @staticmethod
    @handle_db_errors
    @retry_on_network_error(max_retries=3)
    @log_operation_timing("get_layer2_arrays", threshold_ms=1000)
    async def get_arrays(
        site: Optional[str] = None,
        status: Optional[str] = None,
        vendor: Optional[str] = None,
        storage_name: Optional[str] = None,
        cluster_name: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        """List arrays. site and status are case-insensitive like the segments
        list; the rest are exact. status: Allocated = has clusters, Available =
        has none. cluster_name matches arrays with that cluster attached
        (the whole array is returned)."""
        query: Dict[str, Any] = {}
        if site is not None:
            query["site"] = resolve_site(site) or site
        if vendor is not None:
            query["vendor"] = vendor
        if storage_name is not None:
            query["storage_name"] = storage_name
        if cluster_name is not None:
            query["clusters.cluster_name"] = cluster_name
        if status is not None:
            canonical = _STATUSES.get(status.strip().lower())
            if canonical == STATUS_ALLOCATED:
                query["clusters.0"] = {"$exists": True}
            elif canonical == STATUS_AVAILABLE:
                query["clusters.0"] = {"$exists": False}
            else:
                return []
        return [_with_derived(a) for a in await DatabaseUtils.get_layer2_arrays(query)]

    @staticmethod
    @handle_db_errors
    @retry_on_network_error(max_retries=3)
    @log_operation_timing("get_layer2_array", threshold_ms=500)
    async def get_array(storage_name: str) -> Dict[str, Any]:
        return _with_derived(await Layer2Service._get_or_404(storage_name))

    @staticmethod
    @handle_db_errors
    @retry_on_network_error(max_retries=3)
    @log_operation_timing("create_layer2_array", threshold_ms=2000)
    async def create_array(array: Layer2Array) -> Dict[str, Any]:
        storage_name = array.storage_name.strip()
        logger.info(f"Creating storage array: vendor={array.vendor}, site={array.site}, storage={storage_name}")

        site = Layer2Service._canonical_site(array.site)
        Validators.validate_storage_name(storage_name)
        networks = [{"vlan_id": p.vlan_id, "segment": p.segment.strip()} for p in array.networks]

        existing = await DatabaseUtils.get_layer2_arrays()
        if any(a.get("storage_name") == storage_name for a in existing):
            raise HTTPException(status_code=400, detail=f"Storage array '{storage_name}' already exists")
        Validators.validate_layer2_array_networks(array.vendor, site, networks, existing)

        try:
            created = await DatabaseUtils.create_layer2_array({
                "vendor": array.vendor,
                "site": site,
                "storage_name": storage_name,
                "networks": networks,
            })
        except DuplicateKeyError:
            # Validation passed, so a unique index only fires on a concurrent create.
            raise HTTPException(
                status_code=409,
                detail="Conflicts with a storage array created concurrently (name, VLAN or network); retry",
            )

        logger.info(f"Created storage array {storage_name}")
        return {"message": "Storage array created", "array": _with_derived(created)}

    @staticmethod
    @handle_db_errors
    @retry_on_network_error(max_retries=3)
    @log_operation_timing("delete_layer2_array", threshold_ms=2000)
    async def delete_array(storage_name: str) -> Dict[str, str]:
        array = await Layer2Service._get_or_404(storage_name)
        if not await DatabaseUtils.delete_empty_layer2_array(array["storage_name"]):
            raise HTTPException(
                status_code=400,
                detail=f"Storage array '{array['storage_name']}' still has clusters attached — release them first",
            )
        logger.info(f"Deleted storage array {array['storage_name']}")
        return {"message": "Storage array deleted"}

    @staticmethod
    @handle_db_errors
    @retry_on_network_error(max_retries=3)
    @log_operation_timing("allocate_layer2", threshold_ms=2000)
    async def allocate(request: Layer2AllocationRequest) -> Layer2AllocationResponse:
        """Attach a cluster to an array, carving its subnets.

        Idempotent per (storage_name, cluster_name): an attached cluster gets
        its existing segments back.
        """
        logger.info(
            f"Layer 2 allocation request: cluster={request.cluster_name}, site={request.site}, "
            f"vendor={request.vendor}, storage={request.storage_name}"
        )
        site = Layer2Service._canonical_site(request.site)
        cluster_name = request.cluster_name.strip()
        Validators.validate_cluster_name(cluster_name)
        Validators.validate_storage_name(request.storage_name.strip())

        for attempt in range(_ATTACH_ATTEMPTS):
            if attempt:
                await asyncio.sleep(random.uniform(0, _ATTACH_BACKOFF_S * attempt))
            array = await Layer2Service._get_or_404(request.storage_name)
            if array["site"] != site or array["vendor"] != request.vendor:
                raise HTTPException(
                    status_code=400,
                    detail=f"Storage array '{array['storage_name']}' is a {array['vendor']} array at "
                           f"{array['site']}, not a {request.vendor} array at {site}",
                )

            attached = Layer2Service._attached(array, cluster_name)
            if attached:
                return Layer2Service._response(array, attached)

            await Layer2Service._refuse_if_on_another_array(array, cluster_name)

            segments = _carve(array)
            if segments is None:
                raise HTTPException(
                    status_code=503,
                    detail=f"Storage array '{array['storage_name']}' is full "
                           f"(all {len(_slots(array))} cluster slots taken)",
                )
            cluster = {
                "cluster_name": cluster_name,
                "allocated_at": get_current_utc(),
                "segments": segments,
            }
            try:
                attached_now = await DatabaseUtils.attach_layer2_cluster(array["_id"], cluster)
            except DuplicateKeyError:
                # A concurrent attach put this cluster on another array of the
                # vendor between the check above and this write.
                await Layer2Service._refuse_if_on_another_array(array, cluster_name)
                raise HTTPException(status_code=409, detail="Concurrent allocation conflict; retry")
            if attached_now:
                logger.info(
                    f"Attached {cluster_name} to {array['storage_name']}: "
                    f"{[s['segment'] for s in segments]}"
                )
                return Layer2Service._response(array, cluster)
            # A concurrent attach took this cluster or these subnets: re-read.

        raise HTTPException(status_code=409, detail="Concurrent allocations on this storage array; retry")

    @staticmethod
    @handle_db_errors
    @retry_on_network_error(max_retries=3)
    @log_operation_timing("release_layer2", threshold_ms=2000)
    async def release(storage_name: str, cluster_name: str) -> Dict[str, str]:
        """Detach a cluster from an array; its subnets become free again.
        Idempotent: a cluster that isn't attached is a 200 no-op."""
        array = await Layer2Service._get_or_404(storage_name)
        if not await DatabaseUtils.detach_layer2_cluster(array["storage_name"], cluster_name.strip()):
            return {"message": f"Cluster {cluster_name} is not attached to '{array['storage_name']}'"}
        logger.info(f"Detached {cluster_name} from {array['storage_name']}")
        return {"message": f"Cluster {cluster_name} released from '{array['storage_name']}'"}
