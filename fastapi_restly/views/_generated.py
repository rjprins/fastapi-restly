"""What a view uses for a setting that it does not set.

Each default is a :class:`~fastapi_restly.views.SchemaType` on ``BaseRestView``,
so it follows each view. The main schema has no default: a view names it, and
:data:`ALL_COLUMNS` is the name for the schema that Restly generates from the
model. This module also finds the class in the MRO that declares or decides a
setting: a subclass with a new ``schema`` must not inherit a class that was
declared for the old one.
"""

import inspect
import weakref
from typing import Any

import pydantic

from ..exc import RestlyConfigurationError
from ..query._impl import _KEY_SETTINGS, _RECORDS, _derive_list_params, _record_of
from ..query._paged import _completed_list_params, _takes_page_fields
from ..schemas import derive_list_response_schema, derive_response_schema, derive_schema
from ..schemas._base import (
    _derive_view_create_schema,
    _derive_view_update_schema,
    is_readonly_field,
)
from ._guards import _owner
from ._list_params import _LIST_SETTING_DEFAULTS, _list_setting, _own_filters
from ._schema_types import SchemaType

#: What Restly builds each schema of a view from.
_BUILT_FROM = {
    "schema": "model",
    "response_schema": "schema",
    "list_params_schema": "response_schema",
    "list_response_schema": "response_schema",
    "create_schema": "schema",
    "update_schema": "schema",
}


def _declared_at(cls: type, name: str) -> int | None:
    """Position in the MRO of the class that declares a class for ``name``, or
    None when the nearest value is a :class:`SchemaType`: that follows each
    view."""
    for index, klass in enumerate(cls.__mro__):
        if name in klass.__dict__:
            return None if isinstance(klass.__dict__[name], SchemaType) else index
    return None


def _function_at(cls: type, name: str) -> int | None:
    """Position in the MRO of the class with the function that ``cls`` uses for
    ``name``, or None when the nearest value is a class."""
    for index, klass in enumerate(cls.__mro__):
        if name in klass.__dict__:
            return index if isinstance(klass.__dict__[name], SchemaType) else None
    return None


def _decided_at(cls: type, name: str) -> int | None:
    """Position in the MRO of the class that decides the value of ``name``.

    A declared value is decided where it is declared, unless what it is built
    from is decided nearer to ``cls``: then Restly builds it again. A function
    is decided where it is set, or where its source is decided, if that is
    nearer. Declared list params that
    Restly would generate for the declaring class are also built from the list
    settings and the filter methods.
    """
    declared = _declared_at(cls, name)
    source = _BUILT_FROM.get(name)
    if source is None:
        return declared
    source_at = _decided_at(cls, source)
    if name == "list_params_schema" and declared is not None:
        # Declared list params that are the generated ones also follow the
        # settings and the filter methods of a subclass.
        settings_at = _list_settings_at(cls)
        if settings_at < declared and _generated_for(cls.__mro__[declared]):
            if source_at is None or settings_at < source_at:
                source_at = settings_at
    if declared is None:
        function_at = _function_at(cls, name)
        return min(
            (at for at in (function_at, source_at) if at is not None), default=None
        )
    # A declared schema stays, whatever model a subclass sets.
    if name != "schema" and source_at is not None and source_at < declared:
        return source_at
    return declared


_GENERATED_FOR: "weakref.WeakKeyDictionary[type, bool]" = weakref.WeakKeyDictionary()


def _generated_for(declarer: type) -> bool:
    """Whether the list params that ``declarer`` declares are the ones that
    Restly would generate for it.

    Only then does a subclass with other settings get new list params.
    List params from a narrower schema, or with settings that the class does
    not have, would get wider keys.
    """
    if declarer in _GENERATED_FOR:
        return _GENERATED_FOR[declarer]
    declared = vars(declarer)["list_params_schema"]
    generated: type[pydantic.BaseModel] | None = None
    # a subclass of generated list params is a class of your own
    if declared in _RECORDS:
        try:
            generated = _derive_view_list_params(declarer)
        except (AttributeError, ValueError, RestlyConfigurationError):
            pass  # the class cannot generate list params, such as a mixin
    result = (
        generated is not None
        and list(generated.model_fields) == list(declared.model_fields)
        and _record_of(generated) == _record_of(declared)
    )
    _GENERATED_FOR[declarer] = result
    return result


def _list_settings_at(cls: type) -> int:
    """Position in the MRO of the nearest class that sets the pagination, a
    list setting or a filter method, or drops a filter method with None."""
    names = {"pagination", *_LIST_SETTING_DEFAULTS}
    for klass in cls.__mro__:
        names.update(
            name
            for name, value in vars(klass).items()
            if hasattr(value, "_fr_list_filter")
        )
    return next(
        index for index, klass in enumerate(cls.__mro__) if names & vars(klass).keys()
    )


def _drop_stale_settings(cls: type) -> None:
    """A subclass with a new ``schema`` gets new classes built from it, also when
    a base class declares them. So it gets the nearest function back: the one of
    a base view, or Restly's default."""
    for name in _DEFAULT_SETTINGS:
        declared = _declared_at(cls, name)
        if declared is not None and _decided_at(cls, name) != declared:
            setattr(cls, name, _nearest_function(cls, name))


def _nearest_function(cls: type, name: str) -> SchemaType:
    return next(
        vars(klass)[name]
        for klass in cls.__mro__
        if isinstance(vars(klass).get(name), SchemaType)
    )


def _uses_default(cls: type, name: str) -> bool:
    """Whether the view uses Restly's default for ``name``. For ``schema``, the
    default is no schema: see :func:`_generates_schema`."""
    return inspect.getattr_static(cls, name, None) is _DEFAULT_SETTINGS[name]


def _generates_schema(cls: type) -> bool:
    """Whether Restly generates the main schema of the view from its model."""
    return inspect.getattr_static(cls, "schema", None) is ALL_COLUMNS


def _derive_view_list_params(view_cls: Any) -> type[pydantic.BaseModel]:
    """The list params that Restly generates for a view: from its response
    schema, its pagination, its list settings and its filter methods."""
    return _derive_list_params(
        view_cls.response_schema,
        view_cls.model,
        pagination=view_cls.pagination,
        settings={name: getattr(view_cls, name) for name in _KEY_SETTINGS},
        owner=view_cls.__name__,
        # a base view serves many schemas
        inherited={
            name: _owner(view_cls, name).__name__
            for name in _KEY_SETTINGS
            if name not in vars(view_cls)
        },
        own_filters=_own_filters(view_cls),
        sort_query_param=view_cls.sort_query_param,
        default_sort=_list_setting(view_cls, "default_sort"),
        default_sort_from=(
            None
            if "default_sort" in vars(view_cls)
            else _owner(view_cls, "default_sort").__name__
        ),
    )


def _list_params_schema(view_cls: Any) -> type[pydantic.BaseModel]:
    """The list params of a view, as its list routes use them.

    List params from ``fr.query.PagedListParams`` or
    ``fr.query.OffsetListParams`` get the page fields of the view's pagination:
    the attribute keeps the class that the view declares, and each view with
    other pages gets its own subclass.
    """
    declared = view_cls.list_params_schema
    pagination = getattr(view_cls, "pagination", None)
    if _takes_page_fields(declared, pagination):
        return _completed_list_params(declared, pagination)
    return declared


def _all_columns(view: Any) -> type[pydantic.BaseModel]:
    return derive_schema(view.model)


class _AllColumns(SchemaType):
    """The type of :data:`ALL_COLUMNS`. An error message shows its name, as
    for a marker such as ``ViewResponse``."""

    __slots__ = ()

    def __repr__(self) -> str:
        return "fastapi_restly.schemas.ALL_COLUMNS"


#: The main schema that Restly generates from the model of the view, with one
#: field for each column::
#:
#:     class ProductView(fr.AsyncRestView):
#:         model = Product
#:         schema = fr.schemas.ALL_COLUMNS
#:
#: A client can then read each column, and filter and sort on it. It can
#: write each column that :func:`~fastapi_restly.schemas.derive_schema` does
#: not mark ``ReadOnly``. This also holds for a column that the model gets
#: later. Write a schema class for a model with a column that a client must
#: not read or must not write, such as a password hash or a role.
ALL_COLUMNS: Any = _AllColumns(_all_columns)


def _missing_schema_message(view: Any) -> str:
    """The error for a view with a model and no main schema. It lists the
    columns that :data:`ALL_COLUMNS` would give to a client.

    It names the class that sets ``model`` as the place for ``schema``. On a
    subclass, ``schema`` is a new schema: it would replace the other schemas of
    the base view, such as an ``update_schema`` without the role of a user.
    """
    model = view.model
    owner = _owner(view, "model")
    place = "" if owner is view else f" on {owner.__name__}, which sets the model,"
    there = "" if owner is view else " there"
    roles = ("response_schema", "create_schema", "update_schema")
    if not any(_uses_default(view, role) for role in roles):
        # the view sets the schema of each role, so `schema` only names the
        # resource
        return (
            f"{view.__name__} has no schema. Set `schema`{place} to the Pydantic "
            "class that names the resource, such as the response schema of the view."
        )
    message = (
        f"{view.__name__} has no schema. Set `schema`{place} to a Pydantic class "
        "with the fields of the resource. Or set `schema = fr.schemas.ALL_COLUMNS`"
        f"{there}, and Restly generates the class from {model.__name__}."
    )
    try:
        generated = derive_schema(model)
    except Exception:
        # the model has an error of its own, which the generator reports
        return message
    fields = list(generated.model_fields)
    writable = [name for name in fields if not is_readonly_field(generated, name)]
    if _uses_default(view, "response_schema"):
        message += (
            " With ALL_COLUMNS, a client can read these columns, and filter and "
            f"sort on them: {', '.join(fields)}."
        )
    if writable and any(
        _uses_default(view, role) for role in ("create_schema", "update_schema")
    ):
        message += f" With ALL_COLUMNS, a client can write: {', '.join(writable)}."
    return message


def _missing_schema(view: Any) -> Any:
    # AttributeError, as a base view without a model gives: hasattr() and
    # inspect.getmembers() then pass over the setting. Registration raises
    # RestlyConfigurationError with the same text.
    raise AttributeError(_missing_schema_message(view))


#: What a view uses when it sets nothing. A function reads what it needs: a base
#: view without a model gets ``AttributeError``, as for a setting it does not have.
#: A view must name its main schema, so that function raises.
_DEFAULT_SETTINGS = {
    "schema": SchemaType(_missing_schema),
    "response_schema": SchemaType(lambda view: derive_response_schema(view.schema)),
    "list_params_schema": SchemaType(_derive_view_list_params),
    "list_response_schema": SchemaType(
        lambda view: derive_list_response_schema(
            view.response_schema, pagination=view.pagination
        )
    ),
    "create_schema": SchemaType(
        lambda view: _derive_view_create_schema(view.schema, view.model)
    ),
    "update_schema": SchemaType(
        lambda view: _derive_view_update_schema(view.schema, view.model)
    ),
}
