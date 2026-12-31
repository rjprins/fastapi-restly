"""A response shows a related row through a schema with a ``WriteOnly`` field,
also when the row cannot give a value for that field.

Otherwise the response would fail on the ``password`` of a user that has only a
``password_hash``, after the commit.
"""

from collections import deque
from collections.abc import Iterator
from types import SimpleNamespace
from typing import Annotated, Any

import pydantic
import pytest
from sqlalchemy import ForeignKey
from sqlalchemy.orm import Mapped, mapped_column, relationship
from typing_extensions import TypeAliasType

import fastapi_restly as fr
from fastapi_restly.schemas import derive_response_schema

from ._models import SharedBase
from .conftest import create_tables

VIEWS = [fr.RestView, fr.AsyncRestView, fr.ReactAdminView, fr.AsyncReactAdminView]


class _WithPassword:
    """The password recipe of the docs."""

    @property
    def password(self) -> str:
        raise AttributeError("Only the hash of the password is stored")

    @password.setter
    def password(self, value: str) -> None:
        self.password_hash = value[::-1]


def _rows(response: Any) -> Any:
    body = response.json()
    return body if isinstance(body, list) else body["data"]


@pytest.mark.parametrize("view_class", VIEWS)
def test_a_view_shows_a_related_row_without_its_password(client, sync_db, view_class):
    class User(fr.IDMixin, _WithPassword, SharedBase):
        name: Mapped[str]
        password_hash: Mapped[str] = mapped_column(init=False)

    class Article(fr.IDMixin, SharedBase):
        title: Mapped[str]
        author_id: Mapped[int] = mapped_column(ForeignKey(User.id))
        author: Mapped[User] = relationship(init=False)

    class UserSchema(fr.IDSchema):
        name: str
        password: fr.WriteOnly[str]

    class ArticleSchema(fr.IDSchema):
        title: str
        author_id: fr.MustExist[int, User]
        author: fr.ReadOnly[UserSchema]

    class UserView(view_class):
        prefix = "/users"
        model = User
        schema = UserSchema

    class ArticleView(view_class):
        prefix = "/articles"
        model = Article
        schema = ArticleSchema

    fr.include_view(client.app, UserView)
    fr.include_view(client.app, ArticleView)
    create_tables()
    SharedBase.metadata.create_all(sync_db[0])
    client.post("/users/", json={"name": "Ann", "password": "secret"})
    article = {
        "id": 1,
        "title": "a",
        "author_id": 1,
        "author": {"id": 1, "name": "Ann"},
    }

    created = client.post("/articles/", json={"title": "a", "author_id": 1})
    assert created.json() == article
    assert client.get("/articles/1").json() == article
    assert _rows(client.get("/articles/")) == [article]
    body = {"id": 1, "title": "b", "author_id": 1}
    send = client.put if hasattr(view_class, "put_endpoint") else client.patch
    assert send("/articles/1", json=body).json() == {**article, "title": "b"}

    # The nested schema keeps its name in OpenAPI.
    schemas = client.app.openapi()["components"]["schemas"]
    author = schemas["ArticleResponse"]["properties"]["author"]
    assert author["$ref"] == "#/components/schemas/UserSchema"
    assert set(schemas["UserSchema"]["properties"]) == {"id", "name"}


# --- the shapes of a nested schema -------------------------------------------


class _Folder(fr.IDMixin, _WithPassword, SharedBase):
    __tablename__ = "nested_writeonly_folder"

    name: Mapped[str]
    password_hash: Mapped[str] = mapped_column(default="", init=False)
    parent_id: Mapped[int | None] = mapped_column(
        ForeignKey("nested_writeonly_folder.id"), default=None
    )
    children: Mapped[list["_Folder"]] = relationship(
        init=False, order_by="_Folder.id", back_populates="parent"
    )
    parent: Mapped["_Folder | None"] = relationship(
        init=False, remote_side="_Folder.id", back_populates="children"
    )

    @property
    def recent(self) -> "deque[_Folder]":
        return deque(self.children)

    @property
    def names(self) -> Iterator[str]:
        return (child.name for child in self.children)


class _Aliased(fr.IDSchema):
    name: str = pydantic.Field(alias="folderName")
    password: fr.WriteOnly[str]


class _Named(fr.IDSchema):
    name: str
    password: fr.WriteOnly[str]


class _OnlyId(fr.IDSchema):
    password: fr.WriteOnly[str]


class _Plain(pydantic.BaseModel):
    model_config = pydantic.ConfigDict(from_attributes=True)

    name: str
    password: fr.WriteOnly[str]


class _Tree(fr.IDSchema):
    name: str
    password: fr.WriteOnly[str]
    children: "list[_Tree]"


class _Middle(fr.IDSchema):
    """Has no WriteOnly field of its own. It names a later class."""

    name: str
    children: "list[_Later]"


class _Later(fr.IDSchema):
    name: str
    password: fr.WriteOnly[str]


class _PublicWithSecrets(derive_response_schema(_Named)):
    children: list[_Named]


_A = {"id": 2, "name": "a"}
_B = {"id": 3, "name": "b"}
_LEAF = {"id": 4, "name": "leaf"}


def _folders() -> _Folder:
    root = _Folder(name="root")
    root.id = 1
    for number, name in ((2, "a"), (3, "b")):
        child = _Folder(name=name)
        child.id = number
        root.children.append(child)
    leaf = _Folder(name="leaf")
    leaf.id = 4
    root.children[0].children.append(leaf)
    return root


def _show(type_: Any, row: Any, field: str = "children") -> Any:
    schema = pydantic.create_model(
        "RootSchema", __base__=fr.IDSchema, **{field: (type_, ...)}
    )

    class View(fr.RestView):
        prefix = "/folders"
        model = _Folder

    View.schema = schema
    View.response_schema = derive_response_schema(schema)
    response = View._build_single_response(object.__new__(View), row)
    return response.model_dump(mode="json")[field]


@pytest.mark.parametrize(
    ("type_", "shown"),
    [
        (list[_Named], [_A, _B]),
        (tuple[_Named, ...], [_A, _B]),
        (list[_Named] | None, [_A, _B]),
        (list[_Named | None], [_A, _B]),
        (fr.ReadOnly[list[_Named]], [_A, _B]),
        (Annotated[list[_Named], pydantic.Field(min_length=1)], [_A, _B]),
        (TypeAliasType("Folders", list[_Named]), [_A, _B]),
        (list[_OnlyId], [{"id": 2}, {"id": 3}]),
        (list[_Plain], [{"name": "a"}, {"name": "b"}]),
        (
            list[_Tree],
            [{**_A, "children": [{**_LEAF, "children": []}]}, {**_B, "children": []}],
        ),
        (list[_Middle], [{**_A, "children": [_LEAF]}, {**_B, "children": []}]),
        (
            list[_PublicWithSecrets],
            [{**_A, "children": [_LEAF]}, {**_B, "children": []}],
        ),
        (list[derive_response_schema(_Named)], [_A, _B]),
    ],
)
def test_each_type_that_holds_related_rows(type_, shown):
    assert _show(type_, _folders()) == shown


def test_a_serializer_that_writes_the_row_by_its_own_class():
    """On Pydantic before 2.14, that needs a finished build of each class."""

    class Leaf(_Named):
        children: list[_Named]

    type_ = list[pydantic.SerializeAsAny[Leaf]]
    shown = [{**_A, "children": [_LEAF]}, {**_B, "children": []}]
    assert _show(type_, _folders()) == shown


def test_one_row_and_no_row():
    leaf = _folders().children[0].children[0]
    assert _show(_Named | None, leaf, "parent") == _A
    assert _show(_Named | None, _folders(), "parent") is None


def test_a_nested_field_with_an_alias():
    leaf = _folders().children[0].children[0]
    assert _show(_Aliased, leaf, "parent") == _A


def test_each_validator_of_the_nested_schema_runs_once():
    """A validator that changes a value would otherwise change it twice."""

    class Checked(_Named):
        @pydantic.field_validator("name")
        @classmethod
        def of_the_field(cls, value):
            return value + " field"

        @pydantic.model_validator(mode="before")
        @classmethod
        def before(cls, value):
            assert isinstance(value, _Folder)
            runs.append("before")
            return value

        @pydantic.model_validator(mode="wrap")
        @classmethod
        def wrap(cls, value, handler):
            result = handler(value)
            result.name += " wrap"
            return result

        @pydantic.model_validator(mode="after")
        def after(self):
            self.name += " after"
            return self

        def model_post_init(self, context):
            runs.append("post_init")

    runs = []
    leaf = _folders().children[0].children[0]
    shown = _show(Checked, leaf, "parent")
    assert shown["name"].split() == ["a", "field", "wrap", "after"]
    # "before" also ran in the first try, which failed.
    assert runs == ["before", "before", "post_init"]


def test_a_row_that_has_the_attribute_is_read_as_before():
    """Pydantic reads such a row, so a validator still gets the password."""

    class Stored(fr.IDSchema):
        name: str
        password_hash: fr.WriteOnly[str]

        @pydantic.computed_field
        @property
        def has_password(self) -> bool:
            return bool(self.password_hash)

    root = _folders()
    root.children[0].password_hash = "hash"
    assert [child["has_password"] for child in _show(list[Stored], root)] == [
        True,
        False,
    ]


def test_pydantic_reads_each_row_that_it_can_read():
    """A validator can map the row itself. Restly must not read the row first."""

    def show(folder):
        return {"id": folder.id, "name": folder.name.upper(), "password": ""}

    leaf = _folders().children[0].children[0]
    mapped = Annotated[_Named, pydantic.BeforeValidator(show)]
    assert _show(mapped, leaf, "parent") == {"id": 2, "name": "A"}


def test_a_stored_value_that_does_not_pass_the_field():
    class Stored(fr.IDSchema):
        name: str
        password_hash: fr.WriteOnly[str] = pydantic.Field(max_length=8)

    root = _folders()
    root.children[0].password_hash = "a hash is longer than a password"
    assert _show(list[Stored], root) == [_A, _B]


def test_a_collection_that_is_not_a_list():
    """Such as the collection of an association proxy."""

    assert _show(list[_Named], _folders(), "recent") == [_A, _B]


def test_a_validator_that_changes_the_values_gets_them_unchanged():
    class Root(fr.IDSchema):
        title: str
        children: list[_Named]

        @pydantic.model_validator(mode="before")
        @classmethod
        def rename(cls, values):
            values["title"] = values.pop("name") + "!"
            return values

        name: str = ""

    class View(fr.RestView):
        prefix = "/folders"
        model = _Folder
        schema = Root
        response_schema = derive_response_schema(Root)

    response = View._build_single_response(object.__new__(View), _folders())
    assert response.model_dump() == {
        "id": 1,
        "title": "root!",
        "children": [_A, _B],
        "name": "",
    }


def test_another_missing_attribute_still_fails():
    class Wrong(_Named):
        size: int

    with pytest.raises(pydantic.ValidationError) as error:
        _show(list[Wrong], _folders())
    assert ("children", 0, "size") in [item["loc"] for item in error.value.errors()]


class _Hidden(fr.IDSchema):
    name: str
    password: fr.WriteOnly[str | None] = None


@pytest.mark.parametrize("schema", [_Named, _Hidden])
@pytest.mark.parametrize("place", ["field", "schema", "outer schema"])
def test_a_row_that_a_validator_refuses_stays_refused(schema, place):
    """Also when the password of the row cannot be read, so that there could be a
    second try."""

    def refuse(folder):
        if isinstance(folder, _Folder) and folder.name == "b":
            raise ValueError("not your folder")
        return folder

    class Guarded(schema):
        @pydantic.model_validator(mode="before")
        @classmethod
        def check(cls, value):
            return refuse(value) if place == "schema" else value

    item = Guarded
    if place == "field":
        item = Annotated[Guarded, pydantic.BeforeValidator(refuse)]

    class Root(fr.IDSchema):
        children: list[item]

        @pydantic.model_validator(mode="before")
        @classmethod
        def check(cls, values):
            if place == "outer schema":
                for folder in values["children"]:
                    refuse(folder)
            return values

    class View(fr.RestView):
        prefix = "/folders"
        model = _Folder
        schema = Root
        response_schema = derive_response_schema(Root)

    with pytest.raises(pydantic.ValidationError, match="not your folder"):
        View._build_single_response(object.__new__(View), _folders())


def test_a_validator_can_refuse_a_row_for_its_writeonly_value():
    """The nested schema of a second try does not have the value, so there must
    be no second try."""

    class Account(fr.IDSchema):
        password_hash: fr.WriteOnly[str]

        @pydantic.model_validator(mode="after")
        def check(self):
            if getattr(self, "password_hash", None) == "locked":
                raise ValueError("a locked account")
            return self

    root = _folders()
    assert _show(list[Account], root) == [{"id": 2}, {"id": 3}]
    root.children[1].password_hash = "locked"
    with pytest.raises(pydantic.ValidationError, match="a locked account"):
        _show(list[Account], root)


@pytest.mark.parametrize("place", ["field", "wrap", "outer schema"])
def test_a_row_that_a_validator_hides_stays_hidden(place):
    """The other row has no password, so there is a second try. The validator
    must get the same rows again, or it does not know which one to hide."""

    def visible(folders):
        if isinstance(folders, list):
            return [
                folder
                for folder in folders
                if not (isinstance(folder, _Folder) and folder.name == "b")
            ]
        return folders

    def mask(folder, handler):
        shown = handler(folder)
        if isinstance(folder, _Folder) and folder.name == "b":
            shown.name = "(private)"
        return shown

    folders = {
        "field": Annotated[list[_Named], pydantic.BeforeValidator(visible)],
        "wrap": list[Annotated[_Named, pydantic.WrapValidator(mask)]],
        "outer schema": list[_Named],
    }[place]

    class Middle(fr.IDSchema):
        """The rows are two levels deep."""

        password: fr.WriteOnly[str]
        children: folders

        @pydantic.model_validator(mode="before")
        @classmethod
        def check(cls, value):
            if place == "outer schema":
                assert isinstance(value, _Folder)
                return {"id": value.id, "children": visible(value.children)}
            return value

    root = _folders()
    top = _Folder(name="top")
    top.children.append(root)
    top.id = 9
    shown = [_A] if place != "wrap" else [_A, {"id": 3, "name": "(private)"}]
    assert _show(list[Middle], top) == [{"id": 1, "children": shown}]


def test_the_response_is_an_instance_of_the_response_schema():
    class Root(fr.IDSchema):
        children: list[_Named]

    class View(fr.RestView):
        prefix = "/folders"
        model = _Folder
        schema = Root
        response_schema = derive_response_schema(Root)

    response = View._build_single_response(object.__new__(View), _folders())
    assert type(response) is View.response_schema
    assert isinstance(response.children[0], _Named)
    # The type of the field stays the nested schema.
    field = View.response_schema.model_fields["children"]
    assert field.annotation == list[_Named]


def test_a_validator_can_return_another_response():
    class Root(fr.IDSchema):
        children: list[_Named]

        @pydantic.model_validator(mode="wrap")
        @classmethod
        def replace(cls, value, handler):
            handler(value)
            return other

    class View(fr.RestView):
        prefix = "/folders"
        model = _Folder
        schema = Root
        response_schema = derive_response_schema(Root)

    other = _Hidden(id=5, name="other")
    assert View._build_single_response(object.__new__(View), _folders()) is other
    assert type(other) is _Hidden


def test_rows_in_a_cycle_give_the_error_of_pydantic():
    class Child(fr.IDSchema):
        password: fr.WriteOnly[str]
        parent: "Parent"

    class Parent(fr.IDSchema):
        children: list[Child]

    Child.model_rebuild(_types_namespace={"Parent": Parent})
    with pytest.raises(pydantic.ValidationError, match="recursion_loop"):
        _show(list[Child], _folders())


def test_a_generator_next_to_the_related_rows():
    """The first try uses up a generator, so the second try needs a new one."""

    class Root(fr.IDSchema):
        children: list[_Named]
        names: list[str]

    class View(fr.RestView):
        prefix = "/folders"
        model = _Folder
        schema = Root
        response_schema = derive_response_schema(Root)

    response = View._build_single_response(object.__new__(View), _folders())
    assert response.names == ["a", "b"]


def test_a_table_class_next_to_the_related_rows():
    sqlmodel = pytest.importorskip("sqlmodel")

    class Badge(sqlmodel.SQLModel, table=True):
        __tablename__ = "nested_writeonly_badge"
        id: int = sqlmodel.Field(primary_key=True)
        code: fr.WriteOnly[str]

    class Root(fr.IDSchema):
        author: _Named
        badge: Badge

    class View(fr.RestView):
        prefix = "/folders"
        model = _Folder
        schema = Root
        response_schema = derive_response_schema(Root)

    author = _folders().children[0]
    row = SimpleNamespace(id=1, author=author, badge=Badge(id=3, code="c"))
    response = View._build_single_response(object.__new__(View), row)
    assert response.model_dump()["author"] == _A
    assert response.badge is row.badge


def test_a_request_body_still_needs_the_password():
    with pytest.raises(pydantic.ValidationError, match="password"):
        _Named.model_validate({"id": 1, "name": "a"})


# --- schemas that name a later class -----------------------------------------


class _First(fr.IDSchema):
    name: str
    children: "fr.ReadOnly[list[_Second]]"


class _Second(fr.IDSchema):
    name: str
    children: "list[_Third]"


class _Third(fr.IDSchema):
    name: str
    children: "list[_Fourth]"


class _Fourth(fr.IDSchema):
    name: str


class _Early(fr.IDSchema):
    name: str
    password: fr.WriteOnly[str]
    children: "list[_AfterEarly]"


_EarlyResponse = derive_response_schema(_Early)


class _AfterEarly(fr.IDSchema):
    password: fr.WriteOnly[str]


def test_a_response_class_that_was_derived_before_a_later_class():
    shown = [{**_A, "children": [{"id": 4}]}, {**_B, "children": []}]
    assert _show(list[_Early], _folders()) == shown


def test_an_async_view_loads_each_level_of_schemas_that_name_a_later_class(client):
    class Folder(fr.IDMixin, SharedBase):
        name: Mapped[str]
        parent_id: Mapped[int | None] = mapped_column(
            ForeignKey("folder.id"), default=None
        )
        children: Mapped[list["Folder"]] = relationship(init=False)

    class WriteSchema(fr.IDSchema):
        name: str
        parent_id: int | None = None

    class WriteView(fr.AsyncRestView):
        prefix = "/write"
        model = Folder
        schema = WriteSchema

    class ReadView(fr.AsyncRestView):
        prefix = "/read"
        model = Folder
        schema = _First

    fr.include_view(client.app, WriteView)
    fr.include_view(client.app, ReadView)
    create_tables()
    for number in range(4):
        body = {"name": str(number), "parent_id": number or None}
        client.post("/write/", json=body)

    shown = {"id": 4, "name": "3"}
    for number in (2, 1, 0):
        shown = {"id": number + 1, "name": str(number), "children": [shown]}
    assert client.get("/read/1").json() == shown


class _Item(fr.BaseSchema):
    hero: "_Hero"  # noqa: F821


class _ItemBase(fr.BaseSchema):
    hero: "_Hero | None" = None  # noqa: F821


def test_a_table_class_is_found_in_a_schema_that_names_a_later_class(
    client, monkeypatch
):
    """Otherwise a client can write a row through the field."""
    sqlmodel = pytest.importorskip("sqlmodel")

    class Hero(sqlmodel.SQLModel, table=True):
        __tablename__ = "nested_writeonly_hero"
        id: int | None = sqlmodel.Field(default=None, primary_key=True)

    class Order(fr.IDMixin, SharedBase):
        pass

    monkeypatch.setitem(globals(), "_Hero", Hero)

    class LargeItem(_ItemBase):
        """Pydantic 2.11 builds this class, and leaves the type of the inherited
        field unresolved."""

        size: int = 0

    for item_schema in (_Item, LargeItem):

        class OrderSchema(fr.IDSchema):
            item: fr.CustomWrite[item_schema]

        class OrderView(fr.RestView):
            prefix = "/orders"
            model = Order
            schema = OrderSchema

        with pytest.raises(fr.exc.RestlyConfigurationError, match="Hero"):
            fr.include_view(client.app, OrderView)


# --- derive_response_schema --------------------------------------------------


def test_derive_response_schema_takes_a_class_that_it_built():
    response = derive_response_schema(_Named)
    assert derive_response_schema(response) is response

    class Public(response):
        pin: fr.WriteOnly[str]
        size: int

    assert list(derive_response_schema(Public).model_fields) == ["id", "name", "size"]
