from typing import Optional, List
import logging
from fastapi import APIRouter, HTTPException

from ..models.schemas import (
    SegmentAllocationRequest, SegmentAllocationResponse,
    SegmentRelease, Segment,
    SegmentDhcpUpdate, SegmentClustersUpdate,
    Layer2Array, Layer2AllocationRequest, Layer2AllocationResponse, Layer2Release,
)
from ..services.allocation_service import AllocationService
from ..services.segment_service import SegmentService
from ..services.stats_service import StatsService
from ..services.logs_service import LogsService
from ..services.export_service import ExportService
from ..services.layer2_service import Layer2Service
from ..database.cache import invalidate_cache, CACHE_KEY_SEGMENTS

router = APIRouter()

# Segment Management Routes
@router.get("/segments")
async def get_segments(
    site: Optional[str] = None,
    status: Optional[str] = None,
    type: Optional[str] = None,
    fresh: bool = False,
):
    """Get segments with optional filters (status: Available | Allocated).

    Only Allocated segments have a type, so a `type` filter never matches an
    Available one.

    fresh=true drops the server-side segments cache first, so edits made
    directly in MongoDB show up immediately (the UI's Refresh button).
    """
    if fresh:
        invalidate_cache(CACHE_KEY_SEGMENTS)
    return await SegmentService.get_segments(site, status, type)

@router.get("/segments/search")
async def search_segments(
    q: str,
    site: Optional[str] = None,
    status: Optional[str] = None
):
    """Search segments by cluster name, EPG name, VLAN ID, or segment"""
    return await SegmentService.search_segments(q, site, status)

@router.post("/segments")
async def create_segment(
    segment: Segment
):
    """Create a new segment"""
    return await SegmentService.create_segment(segment)

# Single-segment routes are keyed by the segment CIDR — the natural key
# (unique + immutable) — never by the internal Mongo ObjectId. The CIDR
# contains a "/" so it can't live in a path: reads/deletes take it as a
# query parameter, mutations carry it in the request body.

@router.get("/segments/by-segment")
async def get_segment(segment: str):
    """Get a single segment by its CIDR value (e.g. ?segment=192.168.1.0/24)"""
    return await SegmentService.get_segment_by_segment(segment)

@router.patch("/segments")
async def update_segment_dhcp(
    request: SegmentDhcpUpdate
):
    """Update a segment's DHCP flag — the only in-place-editable segment field.

    Identity fields (site, vlan_id, epg_name, segment) are immutable after
    creation; lifecycle fields (status, type, cluster_name) are managed by the
    allocation endpoints.
    """
    return await SegmentService.update_segment_dhcp(request.segment, request.dhcp)

@router.put("/segments/clusters")
async def update_segment_clusters(
    request: SegmentClustersUpdate
):
    """Assign a segment to its cluster, as a given type.

    `type` is required with a cluster_name — an allocated segment always has
    one. For type UPI, cluster_name may be a list of clusters sharing the
    segment; it REPLACES the current list. Empty or omitted cluster_name
    releases the segment and clears its type.
    """
    return await SegmentService.update_segment_clusters(
        request.segment, request.cluster_name, request.type
    )

@router.delete("/segments")
async def delete_segment(segment: str):
    """Delete a segment identified by its CIDR value (e.g. ?segment=192.168.1.0/24)"""
    return await SegmentService.delete_segment(segment)

@router.post("/segments/bulk")
async def create_segments_bulk(
    segments: List[Segment]
):
    """Create multiple segments at once"""
    logger = logging.getLogger(__name__)
    
    if not segments or len(segments) == 0:
        logger.warning("Bulk create called with empty segments list")
        raise HTTPException(status_code=400, detail="No segments provided. Please check your CSV data format.")
    
    logger.info(f"Received bulk create request with {len(segments)} segments")
    return await SegmentService.create_segments_bulk(segments)

# Segment Allocation Routes
#
# Allocation acts on the segment collection — it picks a member out of the
# available pool rather than addressing a known CIDR — so both routes hang off
# /segments like every other sub-route.

@router.post("/segments/allocate", response_model=SegmentAllocationResponse)
async def allocate_segment(
    request: SegmentAllocationRequest
):
    """Allocate a VLAN segment for a cluster at a site, as a given type.

    Available segments have no type: any one at the site is handed out and
    becomes `type`. Idempotent per (cluster_name, site, type): a cluster that
    already holds a segment of that type at that site gets the same one back.
    """
    return await AllocationService.allocate_segment(request)

@router.post("/segments/release")
async def release_segment(
    request: SegmentRelease
):
    """Release a segment identified by its CIDR value (status Allocated -> Available).

    Keyed by the segment CIDR because it is globally unique, so no site,
    cluster name or type is needed.

    Clears the segment's type along with its cluster. Idempotent for an
    already-"Available" segment (200): the lifecycle has exactly two states,
    so every segment is releasable.

    For a shared UPI segment, an optional cluster_name releases just that
    cluster; the segment becomes Available when its last cluster leaves.
    """
    return await AllocationService.release_segment(request.segment, request.cluster_name)

# Layer 2 Routes
#
# A layer 2 entry is one STORAGE ARRAY (keyed by storage_name, unique) with its
# vendor's networks — PowerFlex: four VLAN -> /16 pairs — and the clusters
# attached to it, each holding one /24 carved out of every network on the same
# VLANs. It is a different resource from a segment, with its own key, so it
# gets its own collection prefix instead of nesting under /segments.

@router.get("/layer2-segments")
async def get_layer2_arrays(
    site: Optional[str] = None,
    status: Optional[str] = None,
    vendor: Optional[str] = None,
    owner: Optional[str] = None,
    storage_name: Optional[str] = None,
    cluster_name: Optional[str] = None,
):
    """List storage arrays with their attached clusters.

    status: Allocated (has clusters) | Available (none). owner / cluster_name
    return the arrays that have such a cluster attached.
    """
    return await Layer2Service.get_arrays(site, status, vendor, owner, storage_name, cluster_name)

@router.get("/layer2-segments/by-storage-name")
async def get_layer2_array(storage_name: str):
    """Get one storage array, with its attached clusters."""
    return await Layer2Service.get_array(storage_name)

@router.post("/layer2-segments")
async def create_layer2_array(array: Layer2Array):
    """Create a storage array from its networks (PowerFlex: exactly four VLAN -> /16 pairs). No clusters yet."""
    return await Layer2Service.create_array(array)

@router.delete("/layer2-segments")
async def delete_layer2_array(storage_name: str):
    """Delete a storage array. Refused while any cluster is attached."""
    return await Layer2Service.delete_array(storage_name)

@router.post("/layer2-segments/allocate", response_model=Layer2AllocationResponse)
async def allocate_layer2(request: Layer2AllocationRequest):
    """Attach a cluster to a storage array.

    Carves one subnet out of each of the array's networks (PowerFlex: a /24 out
    of each /16, at the same offset in all four), on the array's VLANs.
    Idempotent per (storage_name, cluster_name); 409 if the cluster is already
    attached for a different owner, or attached to another array of the same
    vendor (one array per vendor per cluster); 503 if the array is full.
    """
    return await Layer2Service.allocate(request)

@router.post("/layer2-segments/release")
async def release_layer2(request: Layer2Release):
    """Detach a cluster from a storage array; its subnets become free again. Idempotent."""
    return await Layer2Service.release(request.storage_name, request.cluster_name)

# Statistics and Configuration Routes
@router.get("/sites")
async def get_sites():
    """Get configured sites"""
    return await StatsService.get_sites()

@router.get("/stats")
async def get_stats():
    """Get statistics per site"""
    return await StatsService.get_stats()

@router.get("/health")
async def health_check():
    """Health check endpoint"""
    return await StatsService.health_check()

# Export Routes
@router.get("/export/segments/csv")
async def export_segments_csv(
    site: Optional[str] = None,
    status: Optional[str] = None
):
    """Export segments data as CSV"""
    return await ExportService.export_segments_csv(site=site, status=status)

@router.get("/export/segments/excel")
async def export_segments_excel(
    site: Optional[str] = None,
    status: Optional[str] = None
):
    """Export segments data as Excel"""
    return await ExportService.export_segments_excel(site=site, status=status)

@router.get("/export/layer2-segments/csv")
async def export_layer2_csv(
    site: Optional[str] = None,
    status: Optional[str] = None,
    owner: Optional[str] = None,
):
    """Export layer 2 entries as CSV, one row per VLAN/subnet pair"""
    return await ExportService.export_layer2_csv(site=site, status=status, owner=owner)

@router.get("/export/stats/csv")
async def export_stats_csv():
    """Export site statistics as CSV"""
    return await ExportService.export_stats_csv()

# Logs Management Routes
@router.get("/logs")
async def get_logs(lines: int = 100):
    """Get the contents of the segments_manager.log file
    
    Args:
        lines: Number of lines to retrieve from the end of the log file (default: 100)
    """
    return await LogsService.get_logs(lines)

@router.get("/logs/info")
async def get_log_info():
    """Get information about the log file (size, location, etc.)"""
    return await LogsService.get_log_info()