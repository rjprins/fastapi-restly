"""Find the fields of a request body that Restly cannot write onto the model.

Restly sets each field on the attribute of the model with the same name. That
attribute is one that SQLAlchemy maps, or one with a setter, such as a
property. Without it, the value of the client would be lost, often without an
error. A view checks its create and update schemas when it registers. Each
write checks its body too, because a custom route can pass a body of its own.
"""

import dataclasses
import functools
import inspect
from collections.abc import Iterator
from typing import Any, get_args

import pydantic
from sqlalchemy import Column
from sqlalchemy import inspect as sa_inspect
from sqlalchemy.ext.hybrid import hybrid_property
from sqlalchemy.orm import (
    ColumnProperty,
    RelationshipProperty,
    SynonymProperty,
    configure_mappers,
)

from ..exc import RestlyConfigurationError
from ..schemas._base import (
    _alias_value,
    is_written_by_restly,
    reference_origin_and_target,
)
from ..schemas._generator import _init_params

_MISSING = object()


def _is_dataclass_field(model: type[Any], name: str) -> bool:
    return dataclasses.is_dataclass(model) and any(
        field.name == name for field in dataclasses.fields(model)
    )


def _mapped_problem(model: type[Any], name: str, *, create: bool) -> str | None:
    """:func:`_problem` for an attribute that SQLAlchemy maps."""
    prop: Any = sa_inspect(model).get_property(name)
    label = f"{model.__name__}.{name}"
    if isinstance(prop, SynonymProperty):
        return _problem(model, prop.name, create=create)
    if isinstance(prop, RelationshipProperty) and prop.viewonly:
        return f"the relationship {label} is viewonly."
    if isinstance(prop, ColumnProperty):
        column = prop.columns[0]
        if not isinstance(column, Column):
            return f"{label} is a SQL expression, not a column."
        if column.computed is not None:
            return f"the database computes the column {label}."
    return None


def _problem(model: type[Any], name: str, *, create: bool) -> str | None:
    """Why a write cannot set ``name`` on a row of ``model``, and how to
    change the model, or ``None`` when it can. It does not configure the
    mappers, and it does not run the code of a property."""
    if sa_inspect(model).has_property(name):
        return _mapped_problem(model, name, create=create)
    attribute = inspect.getattr_static(model, name, _MISSING)
    is_property = isinstance(attribute, (property, hybrid_property))
    if hasattr(type(attribute), "__set__") and not (
        is_property and attribute.fset is None
    ):
        return None
    is_field = _is_dataclass_field(model, name)
    if name in _init_params(model).names and not is_field:
        if create:
            return None
        return (
            f"only the constructor of {model.__name__} takes it, and an update "
            "does not call the constructor. If a client may set the field only "
            "in a create, give the view an update_schema without it."
        )
    label = f"{model.__name__}.{name}"
    if is_property:
        return f"the property {label} has no setter. To store the field, add one."
    if attribute is _MISSING and not is_field:
        return (
            f"the model {model.__name__} has no attribute {name}. Correct the "
            "name, or add a column or a property with a setter to the model."
        )
    return (
        f"{label} is not a column, a relationship or a property, so the table "
        "does not store it. To store the field, make it a column with "
        "`mapped_column`, or a property with a setter."
    )


def _unwritable_error(where: str, name: str, problem: str) -> RestlyConfigurationError:
    return RestlyConfigurationError(
        f"{where} has the field {name}, but {problem} If a client may not set "
        "the field, mark it `fr.ReadOnly`. If your own `create` and `update` "
        "write it, mark it `fr.CustomWrite`."
    )


def _reference_targets(
    annotation: Any, seen: set[Any] | None = None
) -> Iterator[type[Any]]:
    """The models of the references in ``annotation``, also inside a list or a
    type alias."""
    seen = set() if seen is None else seen
    annotation = _alias_value(annotation, seen)
    _, target = reference_origin_and_target(annotation) or (None, None)
    if target is not None:
        yield target
    for arg in get_args(annotation):
        yield from _reference_targets(arg, seen)


def _is_pending_backref(annotation: Any, name: str) -> bool:
    """Whether ``name`` is a ``backref`` on the model that a reference field
    points at, which SQLAlchemy has not added yet. It adds each ``backref``
    when it configures the mappers, at the first use of a model. Registration
    must not start that: it fails for good when a related class is not
    imported yet."""
    for target in _reference_targets(annotation):
        mapper = sa_inspect(target, raiseerr=False)
        for key in () if mapper is None else dir(target):
            prop = mapper.get_property(key) if mapper.has_property(key) else None
            backref = getattr(prop, "backref", None)  # a name, or (name, options)
            if backref and name == (
                backref if isinstance(backref, str) else backref[0]
            ):
                return True
    return False


def reject_unwritable_fields(
    schema: type[pydantic.BaseModel], model: type[Any], where: str, *, create: bool
) -> None:
    """Raise for a field of a write schema that Restly cannot write.

    A row of the view can be of a subclass of ``model``, so a field that only
    a subclass takes is fine.
    """
    classes = [each.class_ for each in sa_inspect(model).self_and_descendants]
    for name, field in schema.model_fields.items():
        if not is_written_by_restly(schema, name):
            continue
        problems = [_problem(cls, name, create=create) for cls in classes]
        if None in problems or _is_pending_backref(field.annotation, name):
            continue
        raise _unwritable_error(where, name, str(problems[0]))


@functools.cache
def fields_of_other_classes(
    schema: type[pydantic.BaseModel], model: type[Any], *, create: bool
) -> frozenset[str]:
    """The fields that a write with ``schema`` cannot set on a ``model``, but
    can set on another class of the same polymorphic hierarchy.

    Raises for a field that no class takes, also when the client did not send
    it. So a mistake in the body of a custom route shows on the first request.
    """

    def unwritable(cls: type[Any]) -> dict[str, str]:
        problems = {
            name: _problem(cls, name, create=create)
            for name in schema.model_fields
            if is_written_by_restly(schema, name)
        }
        return {name: text for name, text in problems.items() if text is not None}

    def by_no_class() -> list[str]:
        hierarchy = sa_inspect(model).base_mapper.self_and_descendants
        everywhere = [unwritable(each.class_) for each in hierarchy]
        return [
            name
            for name in unwritable(model)
            if all(name in problems for problems in everywhere)
        ]

    # Adds the attribute of each ``backref``, as the first use of a model does.
    sa_inspect(model).registry.configure(cascade=True)
    if by_no_class():
        configure_mappers()  # the ``backref`` can be on a model of another base
        for name in by_no_class():
            raise _unwritable_error(schema.__name__, name, unwritable(model)[name])
    return frozenset(unwritable(model))
