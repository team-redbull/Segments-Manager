"""
Database module — MongoDB storage implementation.
"""

from .mongo_storage import init_storage, close_storage
from .mongo_segments import (
    STATUS_AVAILABLE,
    STATUS_ALLOCATED,
    MULTI_CLUSTER_TYPE,
    segment_clusters,
    get_segments,
    get_segment_by_segment,
    create_segment,
    update_segment,
    delete_segment,
    allocate_segment,
    release_cluster,
)
from .mongo_layer2 import (
    get_layer2_arrays,
    get_layer2_array,
    create_layer2_array,
    delete_empty_layer2_array,
    attach_layer2_cluster,
    detach_layer2_cluster,
)

__all__ = [
    "init_storage",
    "close_storage",
    "STATUS_AVAILABLE",
    "STATUS_ALLOCATED",
    "MULTI_CLUSTER_TYPE",
    "segment_clusters",
    "get_segments",
    "get_segment_by_segment",
    "create_segment",
    "update_segment",
    "delete_segment",
    "allocate_segment",
    "release_cluster",
    "get_layer2_arrays",
    "get_layer2_array",
    "create_layer2_array",
    "delete_empty_layer2_array",
    "attach_layer2_cluster",
    "detach_layer2_cluster",
]
