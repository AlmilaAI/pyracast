from pyracast.schema_objects import SCHEMA_OBJECTS, Extension, SchemaObject

LIVING_OBJECTS: tuple[SchemaObject, ...] = tuple(
    item for item in SCHEMA_OBJECTS if isinstance(item, Extension) or item.dropped_by is None
)
