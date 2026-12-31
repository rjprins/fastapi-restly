"""
Schema generation utilities for auto-generating Pydantic schemas from SQLAlchemy models.
"""

import dataclasses
import enum
import functools
import inspect
import sys
import types
from collections.abc import Collection
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from typing import Any, ForwardRef, NamedTuple, Union, get_args, get_origin
from uuid import UUID

import pydantic
from pydantic import Field
from sqlalchemy import Column
from sqlalchemy import inspect as sa_inspect
from sqlalchemy.exc import NoReferencedTableError
from sqlalchemy.orm import (
    ColumnProperty,
    LoaderCallableStatus,
    Mapped,
    RelationshipProperty,
)

from .._mapping import is_mapped_class
from ..exc import RestlyConfigurationError
from ..models._pydantic_json import PydanticJSON
from ._base import (
    BaseSchema,
    IDSchema,
    MustExist,
    ReadOnly,
    TimestampsSchemaMixin,
    UTCDatetime,
    _is_unresolved,
    _own_annotations,
)


def get_sqlalchemy_field_type(field: Any) -> Any:
    """
    Extract the Python type from a SQLAlchemy Mapped field.

    :param field: A SQLAlchemy Mapped field.
    :returns: The Python type annotation.
    """
    # Get the type annotation from the Mapped field
    if hasattr(field, "type"):
        return field.type
    elif hasattr(field, "__origin__"):
        return field.__origin__
    else:
        # Fallback to Any if we can't determine the type
        return Any


def is_relationship_field(field: Any) -> bool:
    """
    Check if a field is a SQLAlchemy relationship.

    :param field: A SQLAlchemy Mapped field.
    :returns: True if the field is a relationship, False otherwise.
    """
    if isinstance(field, RelationshipProperty):
        return True
    return isinstance(getattr(field, "property", None), RelationshipProperty)


def get_relationship_target_model(field: Any) -> type[Any] | None:
    """
    Get the target model class for a relationship field.

    :param field: A SQLAlchemy relationship field.
    :returns: The target model class, or None if not found.
    """
    if not is_relationship_field(field):
        return None

    # Try to get the target from the relationship property
    relationship = field
    if not isinstance(relationship, RelationshipProperty):
        relationship = getattr(field, "property", None)

    if (
        relationship is not None
        and hasattr(relationship, "mapper")
        and hasattr(relationship.mapper, "class_")
    ):
        return relationship.mapper.class_

    # Try to get from the type annotation
    if hasattr(field, "type"):
        target_type = field.type
        if hasattr(target_type, "__origin__") and target_type.__origin__ is list:
            # Handle list[Model] case
            args = get_args(target_type)
            if args:
                return args[0]
        elif is_mapped_class(target_type):
            return target_type

    return None


def _resolve_annotation(owner: type, annotation: Any) -> Any:
    """Evaluate a string annotation against ``owner``'s module, or return None."""
    if isinstance(annotation, ForwardRef):
        annotation = annotation.__forward_arg__
    if isinstance(annotation, str):
        module = sys.modules.get(owner.__module__)
        # Module names win over class attributes, as in typing.get_type_hints:
        # a column named ``date`` must not shadow the ``date`` type.
        try:
            annotation = eval(
                annotation, dict(vars(owner)), dict(vars(module)) if module else {}
            )
        except Exception:
            return None
    return annotation


def _model_annotations(model_cls: type, keys: Collection[str]) -> dict[str, Any]:
    """Map each annotated name in ``keys`` to its inner type, or None if unresolvable.

    ``Mapped[X]`` gives ``X``; a plain annotation (SQLModel) is kept as is.
    The class nearest ``model_cls`` on the MRO wins.
    """
    annotations: dict[str, Any] = {}
    for cls in model_cls.mro():
        for name, annotation in _own_annotations(cls).items():
            if name in annotations or name not in keys:
                continue
            annotation = _resolve_annotation(cls, annotation)
            if get_origin(annotation) is Mapped:
                args = get_args(annotation)
                annotation = _resolve_annotation(cls, args[0]) if args else None
            if annotation is not None and _is_unresolved(annotation):
                annotation = None
            annotations[name] = annotation
    return annotations


# SQLAlchemy 2.1 puts this placeholder in the dataclass field of each
# mapped_column default, and keeps the real default on the Column.
_DONT_SET = getattr(LoaderCallableStatus, "DONT_SET", None)


class _InitParams(NamedTuple):
    """The keyword parameters of ``model_cls(...)``."""

    names: frozenset[str]
    required: frozenset[str]  # without a default
    takes_any: bool  # has a **kwargs


@functools.cache
def _init_params(model_cls: type) -> _InitParams:
    """What the constructor of ``model_cls`` takes.

    Reads the signature of ``__init__``, so it also sees a hand-written
    ``__init__`` and a dataclass ``InitVar``, which ``dataclasses.fields()``
    leaves out. The default constructor of a declarative model requires
    nothing. The signature of the class itself would not do: on a SQLModel
    table it is Pydantic's validation signature, but ``__init__`` takes
    keyword arguments without validating them.
    """
    try:
        signature = inspect.signature(model_cls.__init__)
    except (TypeError, ValueError):
        return _InitParams(frozenset(), frozenset(), True)
    parameters = list(signature.parameters.values())[1:]  # without self
    keywords = [
        p for p in parameters if p.kind in (p.POSITIONAL_OR_KEYWORD, p.KEYWORD_ONLY)
    ]
    return _InitParams(
        names=frozenset(p.name for p in keywords),
        required=frozenset(p.name for p in keywords if p.default is p.empty),
        takes_any=any(p.kind is p.VAR_KEYWORD for p in parameters),
    )


def _required_init_params(model_cls: type) -> frozenset[str]:
    return _init_params(model_cls).required


def _split_optional(annotation: Any) -> tuple[Any, bool]:
    """Return ``(type, is_optional)`` with ``None`` removed from a union. The
    other members stay: ``Cat | Dog | None`` gives ``Cat | Dog``."""
    if isinstance(annotation, types.UnionType) or get_origin(annotation) is Union:
        union_args = get_args(annotation)
        if type(None) in union_args:
            non_none_types = tuple(arg for arg in union_args if arg is not type(None))
            if not non_none_types:
                return annotation, True
            if len(non_none_types) == 1:
                return non_none_types[0], True
            return Union[non_none_types], True  # noqa: UP007
    return annotation, False


def _counted_version(mapper: Any) -> Any:
    """The ``version_id_col`` when SQLAlchemy or the database counts it, or
    ``None``. With ``version_id_generator=False``, the database counts it when
    the column says so. Otherwise the application sets it."""
    column = mapper.version_id_col
    if (
        column is not None
        and mapper.version_id_generator is False
        and column.server_onupdate is None
        and not column.system
    ):
        return None
    return column


def get_model_fields(model_cls: type[Any]) -> dict[str, Any]:
    """
    Extract field information from a SQLAlchemy model.

    The mapper decides which attributes exist; annotations only refine a
    column's type. Fields follow annotation order, then the mapper's order.

    :param model_cls: A SQLAlchemy model class.
    :returns: Dictionary mapping field names to their types and metadata.
    :raises TypeError: If a column's Python type can be read from neither its
        annotation nor its column type.
    """
    fields: dict[str, Any] = {}

    mapper = sa_inspect(model_cls)
    props = {prop.key: prop for prop in mapper.attrs}
    annotations = _model_annotations(model_cls, props.keys())
    dc_fields = (
        {f.name: f for f in dataclasses.fields(model_cls)}
        if dataclasses.is_dataclass(model_cls)
        else {}
    )
    not_in_init = {name for name, f in dc_fields.items() if not f.init}
    counted_version = _counted_version(mapper)
    required_params = _required_init_params(model_cls)
    names = list(annotations)
    names += [name for name in props if name not in annotations]

    for name in names:
        if name.startswith("_"):
            continue
        prop = props[name]

        if isinstance(prop, RelationshipProperty):
            target_model = prop.mapper.class_
            # Listed so a caller can tell a relationship from a column.
            # derive_schema leaves relationships out.
            fields[name] = {
                "type": list[target_model] if prop.uselist else target_model,
                "is_relationship": True,
                "target_model": target_model,
                "is_optional": True,
                "is_nullable": True,
                "is_read_only": False,
                "default": None,
            }
            continue

        if not isinstance(prop, ColumnProperty):
            # Synonyms and composites are views of attributes listed already.
            continue

        column = prop.columns[0]
        annotation = annotations.get(name)
        if annotation is not None:
            field_type, is_nullable = _split_optional(annotation)
        else:
            try:
                if isinstance(column.type, PydanticJSON):
                    # The whole type, as dict[str, Address], not only dict.
                    field_type, _ = _split_optional(column.type.type_)
                else:
                    field_type = column.type.python_type
            except NotImplementedError:
                field_type = object
            if field_type is object:
                raise TypeError(
                    f"Cannot determine the Python type of "
                    f"{model_cls.__name__}.{name} for an auto-generated schema: "
                    f"it has no annotation that resolves at runtime, and its "
                    f"column type {column.type!r} has no concrete python_type. Annotate "
                    f"it as Mapped[...] or set schema= on the view."
                ) from None
            is_nullable = bool(getattr(column, "nullable", False))

        if isinstance(column, Column):
            # As in SQLAlchemy, mapped_column(nullable=...) wins over the
            # annotation. The field allows None only when the column does.
            is_nullable = bool(column.nullable)
        default = None
        column_default = getattr(column, "default", None)
        server_default = getattr(column, "server_default", None)
        if column_default is not None or server_default is not None:
            default = column_default or server_default

        # A column_property over an expression cannot be written, and the
        # database computes a Computed column. SQLAlchemy or the database
        # counts the ``version_id_col``. The model or the server sets a column
        # outside the constructor.
        is_read_only = (
            not isinstance(column, Column)
            or column.computed is not None
            or column is counted_version
            or name in not_in_init
        )
        if is_read_only:
            # Only a response has the field, and the row has a value.
            is_optional = is_nullable
        else:
            # The create schema follows the constructor: the client may leave
            # out a field that the constructor may leave out, when the model
            # then still gives the column a value. A None default gives a
            # NOT NULL column no value.
            dc_field = dc_fields.get(name)
            ctor_default = dataclasses.MISSING if dc_field is None else dc_field.default
            init_default = dc_field is not None and (
                dc_field.default_factory is not dataclasses.MISSING
                or all(
                    ctor_default is not v
                    for v in (dataclasses.MISSING, None, _DONT_SET)
                )
            )
            # On SQLAlchemy 2.0 the constructor's None goes into the INSERT. A
            # type that stores None, such as JSON, then skips the column default.
            none_is_stored = ctor_default is None and getattr(
                column.type, "should_evaluate_none", False
            )
            is_optional = is_nullable or (
                name not in required_params
                and ((default is not None and not none_is_stored) or init_default)
            )

        fields[name] = {
            "type": field_type,
            "is_relationship": False,
            "target_model": None,
            "is_optional": is_optional,
            "is_nullable": is_nullable,
            "is_read_only": is_read_only,
            "default": default,
        }

    return fields


#: The columns that a generated schema marks ``ReadOnly`` by their name.
_READ_ONLY_NAMES = ("id", "created_at", "updated_at")


def _foreign_key_target(model: type[Any], name: str) -> type[Any] | None:
    """The model of the row that the foreign key column ``name`` of ``model``
    names, or ``None``.

    Only a key that names one row of one model counts: one foreign key on the
    column, to the single primary key column of a table, and one model of the
    registry for that table. With single table inheritance that model is the
    base class. Any other column gives ``None``.

    :raises RestlyConfigurationError: the table of the foreign key is not
        defined yet.
    """
    mapper = sa_inspect(model)
    column = mapper.attrs[name].columns[0]
    foreign_keys = list(getattr(column, "foreign_keys", ()))
    if len(foreign_keys) != 1:
        return None
    if column.primary_key and mapper.inherits is not None:
        return None  # the key that joins the table of a subclass to its parent
    try:
        referred = foreign_keys[0].column
    except NoReferencedTableError:
        raise RestlyConfigurationError(
            f"Cannot generate a schema for {model.__name__}: the foreign key of "
            f"{model.__name__}.{name} names the table "
            f"{foreign_keys[0].target_fullname.rpartition('.')[0]!r}, and no "
            "table with that name is defined yet. A generated schema checks a "
            "foreign key against the model of its table. Import that model "
            "first: before the view registers, or before you call "
            "derive_schema. For a table without a model, write the schema "
            "yourself."
        ) from None
    table = referred.table
    if list(table.primary_key.columns) != [referred]:
        return None
    owners = [
        other.class_
        for other in mapper.registry.mappers
        if other.local_table is table
        and (other.inherits is None or other.inherits.local_table is not table)
    ]
    return owners[0] if len(owners) == 1 else None


def derive_schema(model: type[Any], *, name: str | None = None) -> type[BaseSchema]:
    """
    Generate a Pydantic schema from a SQLAlchemy model.

    This is the schema of a view with ``schema = fr.schemas.ALL_COLUMNS``:
    one field per column, and no relationship fields. These fields are marked
    ``ReadOnly``: ``id``, ``created_at`` and ``updated_at``, a
    ``column_property`` over a SQL expression, a ``Computed`` column, a
    ``version_id_col`` that the application does not set, and a column that the
    constructor does not take (``init=False``).

    A foreign key column that a client can write, such as ``author_id``, is a
    :class:`MustExist` field: on a write, Restly checks that the row exists,
    inside the ``default_scope`` of its model. The rule needs three things:
    the column has one foreign key, that key points at the primary key of the
    other table, which is one column, and one model of the same registry maps
    that table. Any other foreign key column is an ordinary field. The model
    of the other table must be defined before this function runs.

    A time column gets a field of type :data:`UTCDatetime`, which holds the
    time in UTC.

    A field allows ``None`` only when its column is nullable. The create schema
    follows the constructor: the client may leave out a field when its
    column is nullable, or when the constructor does not require it and the
    model then still gives the column a value. That value comes from the
    column (``insert_default``, ``server_default``) or from the constructor
    (a ``default`` other than ``None``, or a ``default_factory``). Such a
    field has the default ``None``, which Pydantic does not validate. Restly
    does not pass it to the constructor, so the model's default applies.

    :param model: The SQLAlchemy model class.
    :param name: Name for the generated schema class. Defaults to the
        model name followed by ``Schema``, as in ``UserSchema``.
    :returns: A Pydantic schema class.
    :raises RestlyConfigurationError: a foreign key names a table that is
        not defined yet.
    """
    if name is None:
        name = f"{model.__name__}Schema"

    # Get field information from the model
    model_fields = get_model_fields(model)

    # Determine base classes - start with the most specific ones
    bases: list[type] = []

    # Check if model has timestamp fields (inherits from TimestampsMixin)
    has_timestamps = "created_at" in model_fields and "updated_at" in model_fields
    if has_timestamps:
        bases.append(TimestampsSchemaMixin)

    # Check if model has an id field (as from IDMixin)
    has_id = "id" in model_fields
    if has_id:
        bases.append(IDSchema)

    # Always include BaseSchema as the base
    bases.append(BaseSchema)

    # Create field definitions for the schema
    field_definitions: dict[str, Any] = {}
    read_only_fields: list[str] = []

    for field_name, field_info in model_fields.items():
        if field_info["is_relationship"]:
            continue

        is_read_only = field_name in _READ_ONLY_NAMES or field_info["is_read_only"]
        if is_read_only:
            read_only_fields.append(field_name)

        pydantic_type = convert_sqlalchemy_type_to_pydantic(field_info["type"])
        # A foreign key that a client can write gets the check of a
        # ``MustExist`` field that a developer writes.
        target = None if is_read_only else _foreign_key_target(model, field_name)
        if target is not None:
            pydantic_type = MustExist[pydantic_type, target]
        if field_info["is_nullable"]:
            pydantic_type = pydantic_type | None

        # A field that the client may leave out gets the default None. Pydantic
        # does not validate it, so a field typed ``int`` keeps rejecting
        # ``null``. The SQLAlchemy default is not JSON-serializable, and the
        # model applies it when the client leaves the field out.
        if field_info["is_optional"]:
            field_definitions[field_name] = (pydantic_type, Field(default=None))
        else:
            field_definitions[field_name] = (pydantic_type, ...)

    # Apply ReadOnly annotation to read-only fields
    for field_name in read_only_fields:
        if field_name in field_definitions:
            original_type, field_info = field_definitions[field_name]
            # Apply ReadOnly annotation to the type
            field_definitions[field_name] = (ReadOnly[original_type], field_info)

    # Create the schema class using pydantic.create_model
    # The model's module, so OpenAPI's long names for this class point to
    # the project and not to Restly.
    schema_cls = pydantic.create_model(  # type: ignore[call-overload]
        name,
        __doc__=f"Auto-generated schema for {model.__name__}",
        __base__=tuple(bases),
        __module__=model.__module__,
        **field_definitions,
    )

    return schema_cls


def convert_sqlalchemy_type_to_pydantic(
    sqlalchemy_type: Any, is_optional: bool = False
) -> Any:
    """
    Convert a SQLAlchemy type to a Pydantic-compatible type.

    :param sqlalchemy_type: The SQLAlchemy type.
    :param is_optional: Whether the field is optional.
    :returns: A Pydantic-compatible type.
    """
    type_name = getattr(sqlalchemy_type, "__name__", str(sqlalchemy_type))

    if sqlalchemy_type is Any:
        pydantic_type = Any
    elif sqlalchemy_type is datetime:
        pydantic_type = UTCDatetime
    elif sqlalchemy_type in (
        str,
        int,
        float,
        bool,
        dict,
        list,
        date,
        time,
        timedelta,
        UUID,
        Decimal,
    ):
        pydantic_type = sqlalchemy_type
    elif isinstance(sqlalchemy_type, type) and issubclass(sqlalchemy_type, enum.Enum):
        pydantic_type = sqlalchemy_type
    elif isinstance(sqlalchemy_type, type) and issubclass(
        sqlalchemy_type, pydantic.BaseModel
    ):
        # The document in a JSON column, as in dict[str, Address].
        pydantic_type = sqlalchemy_type
    elif is_mapped_class(sqlalchemy_type):
        # Relationship targets are replaced with nested schemas later.
        pydantic_type = sqlalchemy_type
    elif getattr(sqlalchemy_type, "__origin__", None) is not None or isinstance(
        sqlalchemy_type, types.UnionType
    ):
        # Preserve parameterized container types like dict[str, Any] or
        # list[int], and a union such as Cat | Dog.
        pydantic_type = sqlalchemy_type
    elif type_name in {"Text", "String"}:
        pydantic_type = str
    elif type_name in {"Integer"}:
        pydantic_type = int
    elif type_name in {"Float"}:
        pydantic_type = float
    elif type_name in {"Boolean"}:
        pydantic_type = bool
    elif type_name in {"DateTime"}:
        pydantic_type = UTCDatetime
    elif type_name in {"Date"}:
        pydantic_type = date
    elif type_name in {"Time"}:
        pydantic_type = time
    elif type_name in {"Interval"}:
        pydantic_type = timedelta
    else:
        raise TypeError(
            f"Unsupported field type for auto-generated schema: {sqlalchemy_type!r}"
        )

    # Handle optional types
    if is_optional:
        pydantic_type = pydantic_type | None

    return pydantic_type
