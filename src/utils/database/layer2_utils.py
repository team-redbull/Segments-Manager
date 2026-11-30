"""Layer 2 operations, exposed through the DatabaseUtils facade.

Thin pass-through to the Mongo layer (src/database/mongo_layer2.py), so
services reach layer 2 data the same way they reach segments.
"""

from ...database import (
    get_layer2_entries,
    get_layer2_entry_by_segment,
    create_layer2_entry,
    delete_available_layer2_entry,
    find_layer2_allocation,
    allocate_layer2_entry,
    release_layer2_entry,
)


class Layer2Utils:
    """Layer 2 entry operations (separate collection from segments)"""

    get_layer2_entries = staticmethod(get_layer2_entries)
    get_layer2_entry_by_segment = staticmethod(get_layer2_entry_by_segment)
    create_layer2_entry = staticmethod(create_layer2_entry)
    delete_available_layer2_entry = staticmethod(delete_available_layer2_entry)
    find_layer2_allocation = staticmethod(find_layer2_allocation)
    allocate_layer2_entry = staticmethod(allocate_layer2_entry)
    release_layer2_entry = staticmethod(release_layer2_entry)
