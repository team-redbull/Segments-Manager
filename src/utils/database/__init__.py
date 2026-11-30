"""Database utilities module for Segments Manager.

This module provides a unified DatabaseUtils class that aggregates all database operations
from specialized utility modules. This maintains backward compatibility with existing code.

Module structure:
- allocation_utils.py: Allocation operations (find, allocate, release)
- segment_crud.py: Basic CRUD operations (create, read, update, delete)
- segment_queries.py: Search and filter operations
- statistics_utils.py: Statistics and aggregation
- layer2_utils.py: Layer 2 entries (their own collection)
"""

from .allocation_utils import AllocationUtils
from .segment_crud import SegmentCRUD
from .segment_queries import SegmentQueries
from .statistics_utils import StatisticsUtils
from .layer2_utils import Layer2Utils


class DatabaseUtils:
    """Unified database utilities class - aggregates all database operations for backward compatibility"""

    # Allocation operations
    find_existing_allocation = staticmethod(AllocationUtils.find_existing_allocation)
    find_and_allocate_segment = staticmethod(AllocationUtils.find_and_allocate_segment)
    find_available_segment = staticmethod(AllocationUtils.find_available_segment)
    release_segment = staticmethod(AllocationUtils.release_segment)
    release_cluster = staticmethod(AllocationUtils.release_cluster)

    # CRUD operations
    create_segment = staticmethod(SegmentCRUD.create_segment)
    get_segment_by_segment = staticmethod(SegmentCRUD.get_segment_by_segment)
    update_segment_by_id = staticmethod(SegmentCRUD.update_segment_by_id)
    delete_segment_by_id = staticmethod(SegmentCRUD.delete_segment_by_id)

    # Query operations
    get_segments_with_filters = staticmethod(SegmentQueries.get_segments_with_filters)
    check_vlan_exists = staticmethod(SegmentQueries.check_vlan_exists)
    search_segments = staticmethod(SegmentQueries.search_segments)

    # Statistics operations
    get_site_statistics = staticmethod(StatisticsUtils.get_site_statistics)

    # Layer 2 operations (separate collection)
    get_layer2_entries = staticmethod(Layer2Utils.get_layer2_entries)
    get_layer2_entry_by_segment = staticmethod(Layer2Utils.get_layer2_entry_by_segment)
    create_layer2_entry = staticmethod(Layer2Utils.create_layer2_entry)
    delete_available_layer2_entry = staticmethod(Layer2Utils.delete_available_layer2_entry)
    find_layer2_allocation = staticmethod(Layer2Utils.find_layer2_allocation)
    allocate_layer2_entry = staticmethod(Layer2Utils.allocate_layer2_entry)
    release_layer2_entry = staticmethod(Layer2Utils.release_layer2_entry)


# Export all classes for direct import if needed
__all__ = [
    "DatabaseUtils",
    "AllocationUtils",
    "SegmentCRUD",
    "SegmentQueries",
    "StatisticsUtils",
    "Layer2Utils",
]
