"""Regression: a list view must not advertise filter params for
fields that are not filterable columns.

A to-many relationship (``books: list[BookRef]``) and a reference field that does
not resolve to a column were treated as scalar leaves and got the standard
filter params (``books``, ``books__in``, ``books__ne``, ``books__isnull``) -- all
of which 400 at request time because ``_resolve_column`` rejects non-columns. The
generator now validates each field through that same predicate, so it advertises
exactly the filters that work; to-one dotted traversal still works.

The same principle covers collection-typed columns (``JSON``/``ARRAY``): they
ARE columns, but no query string coerces into ``dict``/``list``, so only
``__isnull`` is advertised for them.
"""

from __future__ import annotations

import enum
from collections.abc import Mapping, Sequence
from typing import Annotated, Literal, Optional

import pydantic
import pytest
from fastapi import FastAPI
from sqlalchemy import JSON, ColumnElement, Enum, ForeignKey, Integer, TypeDecorator
from sqlalchemy.orm import Mapped, mapped_column, relationship

import fastapi_restly as fr
from fastapi_restly.exc import BadQueryParam, RestlyConfigurationError
from fastapi_restly.query import derive_list_params_schema

from ._models import SharedBase
from .conftest import create_tables


class DeadParamPublisher(fr.IDMixin, SharedBase):
    name: Mapped[str] = mapped_column()


class DeadParamBook(fr.IDMixin, SharedBase):
    title: Mapped[str] = mapped_column()
    author_id: Mapped[int] = mapped_column(ForeignKey("dead_param_author.id"))


class DeadParamAuthor(fr.IDMixin, SharedBase):
    name: Mapped[str] = mapped_column()
    publisher_id: Mapped[int | None] = mapped_column(
        ForeignKey("dead_param_publisher.id")
    )
    publisher: Mapped[DeadParamPublisher | None] = relationship()
    books: Mapped[list[DeadParamBook]] = relationship()


def test_dead_relationship_params_are_not_generated():
    class PublisherSchema(fr.BaseSchema):
        name: str

    class AuthorSchema(fr.BaseSchema):
        name: str
        publisher: PublisherSchema | None = None  # to-one nested -> dotted traversal
        books: list[fr.IDRef[DeadParamBook]]  # to-many relationship -> dead

    fields = derive_list_params_schema(
        AuthorSchema, DeadParamAuthor, include_filters=("*", "*.*")
    ).model_fields

    # A real scalar column is filterable.
    assert "name" in fields
    assert "name__in" in fields

    # A to-one relationship typed as a nested schema still gets dotted traversal.
    assert "publisher.name" in fields

    # A to-many relationship gets NO filter params (they would always 400).
    for key in ("books", "books__in", "books__ne", "books__isnull"):
        assert key not in fields


def test_view_without_model_raises_clear_error():
    # List-param generation needs the model; a view with an explicit schema but
    # no model must fail registration with a clear message, not a raw
    # AttributeError on ``cls.model``.
    class ModellessSchema(fr.BaseSchema):
        name: str

    app = FastAPI()
    with pytest.raises(ValueError, match="must be specified"):

        @fr.include_view(app)
        class ModellessView(fr.AsyncRestView):
            schema = ModellessSchema


class JsonColumnRow(fr.IDMixin, SharedBase):
    name: Mapped[str] = mapped_column()
    meta: Mapped[dict | None] = mapped_column(JSON, default=None)
    tags: Mapped[list | None] = mapped_column(JSON, default=None)
    coords: Mapped[list | None] = mapped_column(JSON, default=None)
    labels: Mapped[list | None] = mapped_column(JSON, default=None)
    frozen: Mapped[list | None] = mapped_column(JSON, default=None)
    seq: Mapped[list | None] = mapped_column(JSON, default=None)
    mapping: Mapped[dict | None] = mapped_column(JSON, default=None)
    clist: Mapped[list | None] = mapped_column(JSON, default=None)
    wrapped: Mapped[list | None] = mapped_column(JSON, default=None)
    jmeta: Mapped[dict | None] = mapped_column(JSON, default=None)


def test_collection_typed_fields_generate_only_isnull():
    """A JSON/ARRAY-backed field resolves to a real column, so the column
    predicate keeps it -- but no query string can coerce into a collection
    type, so every operator except ``__isnull`` used to 400 at request time.
    Only ``__isnull`` is advertised now, across every collection spelling:
    bare/parametrized builtins, ``frozenset``, abc ``Sequence``/``Mapping``,
    ``conlist`` (Annotated inside Optional), and Annotated-wrapped lists."""

    class RowSchema(fr.BaseSchema):
        name: str
        meta: dict | None = None
        tags: list[str] | None = None
        coords: tuple[float, float] | None = None
        labels: set[str] | None = None
        frozen: frozenset[str] | None = None
        seq: Sequence[str] | None = None
        mapping: Mapping[str, str] | None = None
        # The shape ``conlist(str, min_length=1)`` desugars to: Annotated with
        # constraint metadata, inside Optional.
        clist: Optional[Annotated[list[str], pydantic.Field(min_length=1)]] = None
        wrapped: Optional[Annotated[list[str], pydantic.Field(description="x")]] = None

    fields = derive_list_params_schema(RowSchema, JsonColumnRow).model_fields

    for base in (
        "meta",
        "tags",
        "coords",
        "labels",
        "frozen",
        "seq",
        "mapping",
        "clist",
        "wrapped",
    ):
        assert f"{base}__isnull" in fields, base
        for dead in (
            base,
            f"{base}__in",
            f"{base}__ne",
            f"{base}__gte",
            f"{base}__lte",
            f"{base}__gt",
            f"{base}__lt",
            f"{base}__icontains",
        ):
            assert dead not in fields, dead

    # The scalar sibling keeps its full operator set -- no over-removal.
    for alive in ("name", "name__in", "name__ne", "name__icontains"):
        assert alive in fields, alive


def test_collection_typed_fields_are_no_sort_keys():
    """A dict or a list has no order that a client means, and PostgreSQL's
    ``json`` type has none at all: a sort on it failed on every request. So
    such a field is no sort key, also for ``fr.query.SortKey``."""

    class RowSchema(fr.BaseSchema):
        name: str
        meta: dict | None = None
        tags: list[str] | None = None

    params = derive_list_params_schema(RowSchema, JsonColumnRow)
    params.model_validate({"sort": "-name"})
    for key in ("meta", "tags"):
        with pytest.raises(pydantic.ValidationError):
            params.model_validate({"sort": key})
        with pytest.raises(BadQueryParam) as caught:
            fr.query.SortKey(JsonColumnRow, RowSchema, key)
        assert caught.value.detail == f"Unknown sort key: {key!r}"
    assert fr.query.SortKey(JsonColumnRow, RowSchema, "name").column is (
        JsonColumnRow.name
    )


def test_a_json_typed_field_follows_the_type_inside():
    """``pydantic.Json[int]`` parses the query value as JSON, so it keeps its
    filters. ``Json[dict]`` and ``Json[list]`` hold no value of a column, so
    they get only ``__isnull``, as a ``dict`` field does."""

    class RowSchema(fr.BaseSchema):
        name: pydantic.Json[int]
        meta: pydantic.Json[dict] | None = None
        tags: pydantic.Json[list[int]] | None = None

    fields = derive_list_params_schema(RowSchema, JsonColumnRow).model_fields

    for alive in ("name", "name__in", "name__ne", "meta__isnull", "tags__isnull"):
        assert alive in fields, alive
    for dead in ("meta", "meta__in", "meta__ne", "tags", "tags__in", "tags__ne"):
        assert dead not in fields, dead


def test_a_json_dict_field_on_a_text_column_gets_no_value_keys():
    class RowSchema(fr.BaseSchema):
        name: pydantic.Json[dict]

    fields = derive_list_params_schema(RowSchema, JsonColumnRow).model_fields

    assert not [key for key in fields if key.startswith("name")]


@pytest.mark.parametrize(
    "column_type",
    [JSON(), fr.models.PydanticJSON(str), fr.models.PydanticJSONB(str)],
    ids=["JSON", "PydanticJSON", "PydanticJSONB"],
)
def test_a_field_on_a_json_column_has_only_isnull(column_type):
    """A JSON column holds JSON text, such as ``"x"`` with its quotes, and SQL
    compares that text. So a filter on a field that holds one value, such as
    a ``str``, found no row on SQLite and failed on PostgreSQL, and so did a
    sort on PostgreSQL's ``json`` type. Such a field has only ``__isnull``
    and is no sort key, also for ``fr.query.SortKey``."""

    class JsonValueRow(fr.IDMixin, SharedBase):
        name: Mapped[str] = mapped_column()
        tag: Mapped[str | None] = mapped_column(column_type, default=None)

    class RowSchema(fr.BaseSchema):
        name: str
        tag: str | None = None

    params = derive_list_params_schema(RowSchema, JsonValueRow)
    assert [key for key in params.model_fields if key.startswith("tag")] == [
        "tag__isnull"
    ]
    assert "name__icontains" in params.model_fields
    params.model_validate({"sort": "name"})
    with pytest.raises(pydantic.ValidationError):
        params.model_validate({"sort": "tag"})
    with pytest.raises(BadQueryParam) as caught:
        fr.query.SortKey(JsonValueRow, RowSchema, "tag")
    assert caught.value.detail == "Unknown sort key: 'tag'"

    with pytest.raises(RestlyConfigurationError) as raised:
        derive_list_params_schema(
            RowSchema, JsonValueRow, exclude_filters=("tag__icontains",)
        )
    assert str(raised.value) == (
        "exclude_filters: 'tag__icontains' matches no filter key of RowSchema. "
        "The filter keys of 'tag' are: tag__isnull. A field that holds a dict "
        "or a list, or that has a JSON column, has only __isnull."
    )


def test_collection_typed_fields_isnull_works_end_to_end(client):
    """``__isnull`` still executes for JSON columns, and the formerly-dead
    operators are now rejected as unknown parameters (422), not 400."""

    # Defined locally so the autouse ``reset_metadata`` fixture tears the
    # table down with the test.
    class JsonRow(fr.IDMixin, SharedBase):
        name: Mapped[str] = mapped_column()
        # none_as_null: a Python None means SQL NULL (not JSON 'null'), so
        # ``__isnull`` has real NULLs to match.
        meta: Mapped[dict | None] = mapped_column(JSON(none_as_null=True), default=None)

    class RowSchema(fr.IDSchema):
        name: str
        meta: dict | None = None

    @fr.include_view(client.app)
    class RowView(fr.AsyncRestView):
        prefix = "/json-rows"
        model = JsonRow
        schema = RowSchema

    create_tables()

    client.post(
        "/json-rows/",
        json={"name": "with-meta", "meta": {"k": "v"}},
        assert_status_code=201,
    )
    client.post("/json-rows/", json={"name": "bare"}, assert_status_code=201)

    with_meta = client.get("/json-rows/?meta__isnull=false").json()["data"]
    assert [row["name"] for row in with_meta] == ["with-meta"]
    without_meta = client.get("/json-rows/?meta__isnull=true").json()["data"]
    assert [row["name"] for row in without_meta] == ["bare"]

    # The dead operators are no longer advertised, so they fail validation as
    # unknown params -- instead of passing validation and 400ing at execution.
    client.get("/json-rows/?meta=x", assert_status_code=422)
    client.get("/json-rows/?meta__in=x", assert_status_code=422)


class SpellingOwner(fr.IDMixin, SharedBase):
    name: Mapped[str] = mapped_column()


class SpellingRow(fr.IDMixin, SharedBase):
    flag: Mapped[bool | None] = mapped_column(default=None)
    flag_annotated: Mapped[bool | None] = mapped_column(default=None)
    title: Mapped[str | None] = mapped_column(default=None)
    title_annotated: Mapped[str | None] = mapped_column(default=None)
    count: Mapped[int | None] = mapped_column(default=None)
    count_annotated: Mapped[int | None] = mapped_column(default=None)
    owner_id: Mapped[int | None] = mapped_column(
        ForeignKey("spelling_owner.id"), default=None
    )
    owner_annotated_id: Mapped[int | None] = mapped_column(
        ForeignKey("spelling_owner.id"), default=None
    )
    owner: Mapped[SpellingOwner | None] = relationship(
        foreign_keys="SpellingRow.owner_id", default=None
    )
    owner_annotated: Mapped[SpellingOwner | None] = relationship(
        foreign_keys="SpellingRow.owner_annotated_id", default=None
    )


class SpellingCategory(fr.IDMixin, SharedBase):
    name: Mapped[str] = mapped_column()
    parent_id: Mapped[int | None] = mapped_column(
        ForeignKey("spelling_category.id"), default=None
    )
    parent: Mapped[SpellingCategory | None] = relationship(
        remote_side="SpellingCategory.id", default=None
    )


def test_annotated_inside_optional_gets_the_filters_of_the_plain_type():
    """Pydantic keeps an ``Annotated`` inside ``Optional`` on the field, as in
    ``constr(...) | None``. The filters must not depend on that spelling. A
    bool written this way got range filters that returned 500, a string lost
    ``__icontains`` and ``__icontains``, and a nested schema lost its dotted
    filters."""

    class SpellingOwnerSchema(fr.BaseSchema):
        name: str

    class SpellingSchema(fr.BaseSchema):
        flag: bool | None = None
        flag_annotated: Annotated[bool, pydantic.Field(description="x")] | None = None
        title: str | None = None
        title_annotated: Annotated[str, pydantic.Field(max_length=50)] | None = None
        count: int | None = None
        count_annotated: Annotated[int, pydantic.Field(ge=0)] | None = None
        owner_id: fr.IDRef[SpellingOwner] | None = None
        owner_annotated_id: (
            Annotated[fr.IDRef[SpellingOwner], pydantic.Field(description="x")] | None
        ) = None
        owner: SpellingOwnerSchema | None = None
        owner_annotated: (
            Annotated[SpellingOwnerSchema, pydantic.Field(description="x")] | None
        ) = None

    fields = derive_list_params_schema(
        SpellingSchema, SpellingRow, include_filters=("*", "*.*")
    ).model_fields

    def filters(name: str) -> set[str]:
        """The filter keys of a field, without the field name."""
        return {
            key.removeprefix(name)
            for key in fields
            if key.split("__")[0].split(".")[0] == name
        }

    for plain, annotated in (
        ("flag", "flag_annotated"),
        ("title", "title_annotated"),
        ("count", "count_annotated"),
        ("owner_id", "owner_annotated_id"),
        ("owner", "owner_annotated"),
    ):
        assert filters(annotated) == filters(plain), plain
    assert "flag_annotated__gte" not in fields
    assert "title_annotated__icontains" in fields
    assert "count_annotated__gte" in fields
    assert "owner_annotated_id__in" in fields
    assert "owner_annotated.name__icontains" in fields


def test_labels_get_no_range_filters():
    """An enum or a ``Literal`` of strings is a set of labels, and an order of
    labels is rarely what a client means, so it gets no ``__gte``,
    ``__lte``, ``__gt`` or ``__lt``. An int enum, or a ``Literal`` of
    numbers, has the order of its numbers. A column of SQLAlchemy's Enum type
    holds labels, also inside ``TypeDecorator`` layers, so it gets none,
    whatever the type of the field, and no ``__icontains``, which is for text
    and would search the stored names."""

    class Direction(str, enum.Enum):
        UP = "up"
        DOWN = "down"

    class Priority(enum.IntEnum):
        LOW = 1
        HIGH = 2

    class Color(enum.Enum):
        RED = "red"

    class NamesType(TypeDecorator):
        impl = Enum
        cache_ok = True

    class OuterNamesType(TypeDecorator):
        impl = NamesType
        cache_ok = True

    class NumberType(TypeDecorator):
        impl = Integer
        cache_ok = True

    class Arrow(fr.IDMixin, SharedBase):
        # columns of SQLAlchemy's Enum type
        direction: Mapped[str] = mapped_column(Enum(Direction))
        priority: Mapped[int] = mapped_column(Enum(Priority))
        status_text: Mapped[str] = mapped_column(Enum(Direction))
        wrapped: Mapped[str] = mapped_column(OuterNamesType(Direction))
        # other columns
        direction_value: Mapped[str]
        color_value: Mapped[str]
        size: Mapped[str]
        priority_value: Mapped[int]
        priority_number: Mapped[int] = mapped_column(NumberType())
        rank: Mapped[int]

    class ArrowSchema(fr.IDSchema):
        direction: Direction
        priority: Priority
        status_text: str
        wrapped: Direction
        direction_value: Direction
        color_value: Color
        size: Literal["small", "large"]
        priority_value: Priority
        priority_number: Priority
        rank: Literal[1, 2, 3]

    fields = derive_list_params_schema(ArrowSchema, Arrow).model_fields

    def keys(name: str) -> list[str]:
        return [key for key in fields if key == name or key.startswith(f"{name}__")]

    plain = ["", "__in", "__ne", "__not_in"]
    labels = ("direction", "priority", "wrapped", "direction_value", "color_value")
    # status_text is text, but its Enum column holds labels: no __icontains
    for name in (*labels, "size", "status_text"):
        assert keys(name) == [name + suffix for suffix in plain]
    for name in ("priority_value", "priority_number", "rank"):
        assert keys(name) == [
            name + suffix for suffix in [*plain, "__gte", "__lte", "__gt", "__lt"]
        ]


def test_a_flag_gets_the_plain_filters_and_no_range_filters():
    """A flag counts as a Collection on Python 3.11+, because it can hold
    several flags, but a value from the URL is one flag value. So it gets the
    plain filters. It gets no range filters: the numbers of a flag have no
    order."""

    class Permission(enum.IntFlag):
        READ = 1
        WRITE = 2
        EXECUTE = 4

    class Grant(fr.IDMixin, SharedBase):
        permission: Mapped[int]

    class GrantSchema(fr.IDSchema):
        permission: Permission

    fields = derive_list_params_schema(GrantSchema, Grant).model_fields

    assert [key for key in fields if key.startswith("permission")] == [
        "permission",
        "permission__in",
        "permission__ne",
        "permission__not_in",
    ]


def test_a_field_that_ends_in_an_underscore_has_working_filters(client):
    """The last ``__`` of a key splits the field from the operator, so the
    keys of ``type_`` are ``type___in`` and so on. Before, the first ``__``
    split them, and every such key answered 400."""

    class Gizmo(fr.IDMixin, SharedBase):
        type_: Mapped[str] = mapped_column("type")

    @fr.include_view(client.app)
    class GizmoView(fr.AsyncRestView):
        prefix = "/gizmos"
        model = Gizmo
        schema = fr.schemas.ALL_COLUMNS

        @fr.list_filter("type___startswith")
        def filter_type_startswith(self, value: str) -> ColumnElement[bool]:
            return Gizmo.type_.startswith(value, autoescape=True)

    create_tables()
    for type_ in ("ant", "bee", "cat"):
        client.post("/gizmos", json={"type_": type_})

    def types(**params: str) -> list[str]:
        rows = client.get("/gizmos", params=params).json()["data"]
        return [row["type_"] for row in rows]

    assert types(type___in="ant,bee") == ["ant", "bee"]
    assert types(type___ne="ant") == ["bee", "cat"]
    assert types(type___not_in="ant") == ["bee", "cat"]
    assert types(type___icontains="at") == ["cat"]
    assert types(type___startswith="b") == ["bee"]


def test_a_schema_that_names_itself_gets_one_level_of_dotted_filters():
    """Restly follows a nested schema once in a path. Before, a schema that
    names itself made view registration fail with ``RecursionError``."""

    class PlainCategory(fr.BaseSchema):
        name: str
        parent: PlainCategory | None = None

    class AnnotatedCategory(fr.BaseSchema):
        name: str
        parent: Annotated[AnnotatedCategory, pydantic.Field(description="x")] | None = (
            None
        )

    for schema in (PlainCategory, AnnotatedCategory):
        fields = derive_list_params_schema(
            schema, SpellingCategory, include_filters=("*", "*.*")
        ).model_fields
        assert "parent.name" in fields, schema
        assert "parent.name__icontains" in fields, schema
        assert not any(key.startswith("parent.parent") for key in fields), schema
        # the walk stops, not the pattern: no key is two levels down
        with pytest.raises(RestlyConfigurationError, match="matches no filter key"):
            derive_list_params_schema(
                schema, SpellingCategory, include_filters=("*.*.*",)
            )
