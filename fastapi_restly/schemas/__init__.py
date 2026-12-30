import typing as _typing

from .._times import in_utc
from ._base import (
    _REF_EXISTS_REMOVED,
    BaseSchema,
    CustomWrite,
    IDRef,
    IDSchema,
    MustExist,
    ReadOnly,
    TimestampsSchemaMixin,
    UTCDatetime,
    WriteOnly,
    derive_create_schema,
    derive_list_response_schema,
    derive_response_schema,
    derive_update_schema,
)
from ._generator import derive_schema

# ``ALL_COLUMNS`` is a ``SchemaType``, which the views define, and the views
# import this package. So ``fastapi_restly/__init__.py`` binds the name here,
# after both packages.
if _typing.TYPE_CHECKING:
    from ..views._generated import ALL_COLUMNS

# Public API for ``fastapi_restly.schemas``.
#
# Framework internals (``OmitReadOnlyMixin``, ``PatchMixin``,
# ``create_model_with_optional_fields``, ``create_model_without_read_only_fields``,
# ``readonly_marker``, ``writeonly_marker``, ``customwrite_marker``, ``getattrs``,
# ``rebase_with_model_config``, ``set_schema_title``, ``get_writable_inputs``,
# ``get_read_only_fields``, ``get_write_only_fields``, ``SQLAlchemyModel``,
# the ``_generator`` introspection helpers, etc.) live in
# ``fastapi_restly.schemas._base`` / ``._generator`` and are not re-exported
# here. They may move or change without notice.
__all__ = [
    "ALL_COLUMNS",
    "BaseSchema",
    "CustomWrite",
    "MustExist",
    "IDRef",
    "IDSchema",
    "ReadOnly",
    "TimestampsSchemaMixin",
    "UTCDatetime",
    "WriteOnly",
    "derive_schema",
    "derive_create_schema",
    "derive_list_response_schema",
    "derive_response_schema",
    "derive_update_schema",
    "in_utc",
]

if not _typing.TYPE_CHECKING:

    def __getattr__(name: str):
        if name == "RefExists":
            raise AttributeError(_REF_EXISTS_REMOVED)
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
