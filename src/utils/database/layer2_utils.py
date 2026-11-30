"""Layer 2 storage-array operations, exposed through the DatabaseUtils facade.

Thin pass-through to the Mongo layer (src/database/mongo_layer2.py), so
services reach layer 2 data the same way they reach segments.
"""

from ...database import (
    get_layer2_arrays,
    get_layer2_array,
    create_layer2_array,
    delete_empty_layer2_array,
    attach_layer2_cluster,
    detach_layer2_cluster,
)


class Layer2Utils:
    """Layer 2 storage-array operations (separate collection from segments)"""

    get_layer2_arrays = staticmethod(get_layer2_arrays)
    get_layer2_array = staticmethod(get_layer2_array)
    create_layer2_array = staticmethod(create_layer2_array)
    delete_empty_layer2_array = staticmethod(delete_empty_layer2_array)
    attach_layer2_cluster = staticmethod(attach_layer2_cluster)
    detach_layer2_cluster = staticmethod(detach_layer2_cluster)
