"""Read a row, with its related rows, into a response schema.

Pydantic reads the related rows by itself: each field of the nested schema
comes from the attribute with the same name. That fails for a ``WriteOnly``
field that the row cannot give back, such as the ``password`` of a user whose
table stores only a ``password_hash``. Then Pydantic reads the row again, into
a class whose nested schemas do not have their ``WriteOnly`` fields.

The second try gets the same rows and runs the same validators. So a validator
that refuses or hides a row does so again.
"""

import functools
import types
from collections.abc import Callable
from typing import Any

import pydantic

from ..schemas._base import (
    _class_in_type,
    _is_table_class,
    _is_writeonly,
    _replace_in_type,
    _resolve_fields,
    _response_adapter,
    derive_response_schema,
)
from ._reads import _get_nested_schema_annotation


def _read_response(
    response_schema: type[pydantic.BaseModel], read_values: Callable[[], dict[str, Any]]
) -> pydantic.BaseModel:
    """The values of a row as an instance of ``response_schema``.

    ``read_values`` reads them from the row. Each try calls it, because a
    validator can change the dict, and a try can use up a generator.
    """

    def validate(schema: type[pydantic.BaseModel]) -> pydantic.BaseModel:
        # Lax mode, also for a strict class, as a PydanticJSON column reads
        # its document: a JSON column holds the text "NaN" for a float.
        return _response_adapter(schema).validate_python(
            read_values(), by_alias=False, by_name=True, strict=False
        )

    try:
        return validate(response_schema)
    except pydantic.ValidationError as error:
        errors = error.errors(
            include_url=False, include_context=False, include_input=False
        )
        # Any other error stands. A validator can refuse a row because of the
        # value of a WriteOnly field, and a second try does not have that value.
        if not all(_is_at_writeonly(response_schema, item["loc"]) for item in errors):
            raise
    reader = _row_reader(response_schema)
    response = validate(reader)
    # A validator can return an instance of another class. That one stays.
    if type(response) is reader:
        # The two classes differ only in the types of their fields.
        object.__setattr__(response, "__class__", response_schema)
    return response


def _is_at_writeonly(schema: type[pydantic.BaseModel], loc: tuple[Any, ...]) -> bool:
    """Whether ``loc``, the location of an error, is at a ``WriteOnly`` field of
    ``schema`` or of a schema inside it."""
    nested: type[pydantic.BaseModel] | None = schema
    for key in loc:
        if isinstance(key, int):  # the index in a list
            continue
        field = nested.model_fields.get(key) if nested else None
        if nested is None or field is None:
            return False
        if _is_writeonly(field):
            return True
        nested = _nested_schemas(nested).get(key)
    return False


@functools.cache
def _row_reader(response_schema: type[pydantic.BaseModel]) -> type[pydantic.BaseModel]:
    """A subclass of ``response_schema`` whose nested schemas, at any depth, do
    not have their ``WriteOnly`` fields."""
    readers: dict[type[pydantic.BaseModel], type[pydantic.BaseModel]] = {}

    def reader_of(
        schema: type[pydantic.BaseModel], base: type[pydantic.BaseModel]
    ) -> type[pydantic.BaseModel]:
        if schema in readers:
            return readers[schema]
        _resolve_fields(base)
        # The build comes later: schemas can name each other, and Pydantic copies
        # a finished build of a nested class into the class around it.
        reader = types.new_class(
            base.__name__,
            (base,),
            {"defer_build": True},
            lambda namespace: namespace.update(__module__=base.__module__),
        )
        readers[schema] = reader
        for name, nested in _nested_schemas(base).items():
            nested_reader = reader_of(nested, derive_response_schema(nested))
            field = reader.model_fields[name]
            field.annotation = _replace_in_type(
                field.annotation,
                lambda type_: nested_reader if type_ is nested else type_,
            )
        return reader

    reader = reader_of(response_schema, response_schema)
    # The nested ones too: a serializer can write an instance by its own class.
    for each in readers.values():
        each.model_rebuild(force=True)
    return reader


@functools.cache
def _nested_schemas(
    schema: type[pydantic.BaseModel],
) -> dict[str, type[pydantic.BaseModel]]:
    """The nested schema of each field of ``schema``, when that schema or one
    inside it has a ``WriteOnly`` field."""
    nested = {
        name: _get_nested_schema_annotation(field.annotation)
        for name, field in schema.model_fields.items()
    }
    return {
        name: inner
        for name, inner in nested.items()
        if inner is not None
        and not _is_table_class(inner)
        and _class_in_type(inner, _has_writeonly_field)
    }


def _has_writeonly_field(schema: Any) -> bool:
    return any(_is_writeonly(field) for field in schema.model_fields.values())
