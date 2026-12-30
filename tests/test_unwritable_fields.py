"""A field that a client can write must have a place on the model.

Restly sets a field on the attribute of the model with the same name. When
there is no such attribute, or it cannot be set, the view does not register,
and a write with another body raises. ``fr.CustomWrite`` marks a field that
the code of the app writes.
"""

import asyncio
import collections
import dataclasses
import datetime
import decimal
import enum
import tracemalloc
import uuid
import warnings
from typing import Annotated, Any, Optional

import fastapi
import pydantic
import pytest
from fastapi.exceptions import RequestValidationError
from pydantic.alias_generators import to_camel
from sqlalchemy import JSON, Column, Computed, ForeignKey, Table, event, orm, select
from sqlalchemy import inspect as sa_inspect
from sqlalchemy.ext.associationproxy import AssociationProxy, association_proxy
from sqlalchemy.ext.hybrid import hybrid_property
from sqlalchemy.orm import (
    DeclarativeBase,
    Mapped,
    MappedAsDataclass,
    column_property,
    mapped_column,
    relationship,
    synonym,
)
from typing_extensions import TypeAliasType

import fastapi_restly as fr
from fastapi_restly.exc import RestlyConfigurationError, RestlyMisuseWarning
from fastapi_restly.models import PydanticJSON
from fastapi_restly.objects import make_new_object, update_object
from fastapi_restly.schemas._base import get_writable_inputs
from fastapi_restly.views import IDType, ViewCreate, ViewResponse
from fastapi_restly.views._schema_to_model import (
    apply_update_to_object,
    build_create_plan,
    refuse_extra_keys_named_as_a_field,
)

from ._models import SharedBase
from .conftest import create_tables


def _register(view_base=fr.RestView, app=None, **settings):
    view = type("ThingView", (view_base,), {"prefix": "/things", **settings})
    fr.include_view(app or fastapi.FastAPI(), view)
    return view


def _schema(title="ThingSchema", base=fr.IDSchema, /, **fields):
    return pydantic.create_model(title, __base__=base, **fields)


def _own_registry() -> orm.registry:
    """For SQLModel tables. The cleanup between tests drops only the classes of
    ``SharedBase`` from its registry."""
    return orm.registry(metadata=SharedBase.metadata)


def _plain_base():
    """A base without dataclass models, with the tables of ``SharedBase``."""

    class PlainBase(DeclarativeBase):
        metadata = SharedBase.metadata

    return PlainBase


# --- at registration ---------------------------------------------------------


@pytest.mark.parametrize("view_base", [fr.RestView, fr.AsyncRestView])
def test_a_field_that_the_model_lacks_is_refused(view_base):
    class Thing(fr.IDMixin, SharedBase):
        name: Mapped[str]

    with pytest.raises(RestlyConfigurationError) as info:
        _register(
            view_base, model=Thing, schema=_schema(name=(str, ...), nmae=(str, ...))
        )

    message = str(info.value)
    assert message.startswith(
        "ThingView.schema has the field nmae, but the model Thing has no "
        "attribute nmae."
    )
    assert "`fr.ReadOnly`" in message and "`fr.CustomWrite`" in message


@pytest.mark.parametrize("setting", ["create_schema", "update_schema"])
def test_a_write_schema_of_its_own_is_checked(setting):
    class Thing(fr.IDMixin, SharedBase):
        name: Mapped[str]

    body = _schema("ThingBody", fr.BaseSchema, other=(str | None, None))

    with pytest.raises(
        RestlyConfigurationError, match=f"{setting} has the field other"
    ):
        _register(model=Thing, schema=_schema(name=(str, ...)), **{setting: body})


def test_a_view_that_takes_no_body_is_not_checked():
    class Thing(fr.IDMixin, SharedBase):
        name: Mapped[str]

    _register(
        model=Thing,
        schema=_schema(name=(str, ...), other=(str, ...)),
        create_endpoint=None,
        update_endpoint=None,
    )


def _model_with_every_attribute():
    class Owner(fr.IDMixin, SharedBase):
        name: Mapped[str]

    class Thing(fr.IDMixin, SharedBase):
        name: Mapped[str] = mapped_column(default="")
        size: Mapped[int] = mapped_column(default=1)
        owner_id: Mapped[int | None] = mapped_column(ForeignKey(Owner.id), init=False)
        owner: Mapped[Owner | None] = relationship(init=False)
        seen_owner: Mapped[Owner | None] = relationship(viewonly=True, init=False)
        twice: Mapped[int] = mapped_column(Computed("size * 2"), init=False)
        title = synonym("name", init=False)
        owner_name: AssociationProxy[str] = association_proxy(
            "owner", "name", creator=lambda name: Owner(name=name), init=False
        )
        status: Mapped[str] = "open"  # not a column without mapped_column()
        note = None  # a value that is not stored

        @property
        def label(self) -> str:
            return self.name

        @label.setter
        def label(self, value: str) -> None:
            self.name = value

        @hybrid_property
        def mixed(self) -> str:
            return self.name

        @mixed.inplace.setter
        def _set_mixed(self, value: str) -> None:
            self.name = value

        @property
        def shown(self) -> str:
            return self.name

        @hybrid_property
        def shown_mixed(self) -> str:
            return self.name

        def archive(self) -> None: ...

    Thing.larger = column_property(Thing.size + 1)
    Thing.other_size = synonym("larger")
    return Thing


@pytest.mark.parametrize(
    "field, reason",
    [
        ("twice", "the database computes the column Thing.twice"),
        ("larger", "Thing.larger is a SQL expression, not a column"),
        ("seen_owner", "the relationship Thing.seen_owner is viewonly"),
        ("shown", "the property Thing.shown has no setter"),
        ("shown_mixed", "the property Thing.shown_mixed has no setter"),
        ("other_size", "Thing.larger is a SQL expression, not a column"),
    ],
)
def test_an_attribute_that_cannot_be_set_is_refused(field, reason):
    model = _model_with_every_attribute()

    with pytest.raises(RestlyConfigurationError, match=reason):
        _register(model=model, schema=_schema(**{field: (Any, None)}))


@pytest.mark.parametrize("marker", [fr.ReadOnly, fr.CustomWrite])
@pytest.mark.parametrize("field", ["twice", "larger", "shown", "archive", "missing"])
def test_a_marked_field_registers(marker, field):
    model = _model_with_every_attribute()
    _register(model=model, schema=_schema(**{field: (marker[Any], None)}))


@pytest.mark.parametrize(
    "field, column",
    [
        ("name", "name"),
        ("title", "name"),
        ("label", "name"),
        ("mixed", "name"),
        ("owner_name", None),
    ],
)
def test_an_attribute_that_can_be_set_is_written(sync_db, field, column):
    engine, make_session = sync_db
    model = _model_with_every_attribute()
    body = _schema("ThingBody", fr.BaseSchema, **{field: (str, ...)})
    _register(
        model=model,
        schema=_schema(name=(str, ...)),
        create_schema=body,
        update_schema=body,
    )

    SharedBase.metadata.create_all(engine)
    with make_session() as session:
        thing = make_new_object(session, model, body(**{field: "a"}))
        thing.name = thing.name or "x"
        session.flush()
        read = (lambda: getattr(thing, column)) if column else lambda: thing.owner.name
        assert read() == "a"
        update_object(session, thing, body(**{field: "b"}))
        assert read() == "b"


@pytest.mark.parametrize("field", ["note", "status", "metadata", "registry", "archive"])
def test_an_attribute_that_the_table_does_not_store_is_refused(field):
    """Such as ``metadata``, which each model of SQLAlchemy has, and a column
    without its ``Mapped`` or its ``mapped_column()``."""
    model = _model_with_every_attribute()

    with pytest.raises(
        RestlyConfigurationError,
        match=f"Thing.{field} is not a column, a relationship or a property",
    ):
        _register(model=model, schema=_schema(**{field: (Any, None)}))


def test_a_backref_registers_and_the_mappers_stay_unconfigured():
    """SQLAlchemy adds a backref when it configures the mappers. This fails
    for good when a related class is not imported yet."""

    class Author(fr.IDMixin, SharedBase):
        name: Mapped[str]
        books = relationship("Book", backref="author")
        agency_id: Mapped[int | None] = mapped_column(ForeignKey("agency.id"))
        agency = relationship("Agency")  # a class that is not imported yet

    class Book(fr.IDMixin, SharedBase):
        author_id: Mapped[int] = mapped_column(ForeignKey(Author.id))

    _register(model=Book, schema=_schema(author=(fr.IDRef[Author], ...)))
    assert not sa_inspect(Book).configured

    with pytest.raises(RestlyConfigurationError, match="no attribute writer"):
        _register(model=Book, schema=_schema(writer=(fr.IDRef[Author], ...)))
    assert not sa_inspect(Book).configured

    class Agency(fr.IDMixin, SharedBase):
        __tablename__ = "agency"

    sa_inspect(Book).relationships  # configures the mappers without an error


@pytest.mark.parametrize("two_bases", [False, True])
def test_a_backref_from_a_model_that_comes_later(sync_db, two_bases):
    """The mapper of the view's model can be configured before the model with
    the ``backref`` exists, and that model can have another base."""
    engine, make_session = sync_db

    class Book(fr.IDMixin, SharedBase):
        author_id: Mapped[int | None] = mapped_column(default=None)

    Book()  # configures the mappers

    class Author(_plain_base() if two_bases else SharedBase):
        __tablename__ = "author"
        id: Mapped[int] = mapped_column(
            primary_key=True, **({} if two_bases else {"init": False})
        )
        books = relationship(
            Book,
            backref="author",
            primaryjoin=lambda: Author.id == orm.foreign(Book.author_id),
        )

    schema = _schema(author=(Optional[fr.IDRef[Author]], None))
    view = _register(model=Book, schema=schema)

    SharedBase.metadata.create_all(engine)
    with make_session() as session:
        empty = make_new_object(session, Book, view.create_schema(author=None))
        assert empty.author is None
        session.add(Author())
        session.flush()
        book = make_new_object(session, Book, view.create_schema(author=1))
        session.flush()
        assert book.author_id == 1


@pytest.mark.parametrize("backref", ["articles", ("articles", {"lazy": "select"})])
def test_a_backref_of_a_list_registers(backref):
    links = Table(
        "article_tag",
        SharedBase.metadata,
        Column("article_id", ForeignKey("article.id"), primary_key=True),
        Column("tag_id", ForeignKey("tag.id"), primary_key=True),
    )

    class Tag(fr.IDMixin, SharedBase):
        name: Mapped[str]

    class Article(fr.IDMixin, SharedBase):
        tags = relationship(Tag, secondary=links, backref=backref)

    for references in (
        list[fr.IDRef[Article]],
        Optional[list[fr.IDSchema[Article]]],
        TypeAliasType("Articles", list[fr.IDRef[Article]]),
    ):
        _register(model=Tag, schema=_schema(articles=(references, None)))
        with pytest.raises(RestlyConfigurationError, match="no attribute posts"):
            _register(model=Tag, schema=_schema(posts=(references, None)))


_Json = TypeAliasType("_Json", "list[_Json] | str | None")


class _BodyOfARoute(fr.BaseSchema):
    full_name: str


def test_a_type_alias_that_names_itself_is_refused_too():
    class Thing(fr.IDMixin, SharedBase):
        name: Mapped[str]

    with pytest.raises(RestlyConfigurationError, match="no attribute extra"):
        _register(model=Thing, schema=_schema(extra=(_Json, None)))


def test_a_schema_that_no_route_takes_is_not_checked(client):
    """The create route of the view can take a body of its own. A client then
    cannot send the fields of ``create_schema``."""

    class User(fr.IDMixin, SharedBase):
        first: Mapped[str]

        @property
        def full_name(self) -> str:
            return f"{self.first} Doe"

    class UserSchema(fr.IDSchema):
        first: str
        full_name: str

    class UserBody(fr.BaseSchema):
        first: str

    class UserBase(fr.AsyncRestView):
        model = User
        schema = UserSchema
        update_endpoint = None

    @fr.include_view(client.app)
    class UserView(UserBase):
        prefix = "/users"

        @fr.post("/")
        async def create_endpoint(self, data: UserBody) -> ViewResponse:
            return await self.handle_create(data)

    create_tables()
    created = client.post("/users/", json={"first": "Jo"}).json()
    assert created["full_name"] == "Jo Doe"

    class OtherView(UserBase):
        prefix = "/others"

        @fr.post("/")
        async def create_endpoint(
            self, data: Annotated[ViewCreate, fastapi.Body()]
        ) -> ViewResponse:
            return await self.handle_create(data)

    class ThirdView(UserBase):
        prefix = "/thirds"
        create_schema = _BodyOfARoute

        @fr.post("/")
        async def create_endpoint(self, data: "_BodyOfARoute") -> ViewResponse:
            return await self.handle_create(data)

    for view in (OtherView, ThirdView):
        with pytest.raises(RestlyConfigurationError, match="full_name has no setter"):
            fr.include_view(client.app, view)


def _animals():
    class Animal(fr.IDMixin, SharedBase):
        kind: Mapped[str] = mapped_column(init=False)
        name: Mapped[str]
        __mapper_args__ = {"polymorphic_on": "kind", "polymorphic_identity": "animal"}

    class Dog(Animal):
        __tablename__ = None  # in the table of Animal
        tricks: Mapped[int | None]
        toys: Mapped[int] = mapped_column(default=0, nullable=True)
        __mapper_args__ = {"polymorphic_identity": "dog"}

    class Cat(Animal):
        __tablename__ = None
        lives: Mapped[int | None]
        __mapper_args__ = {"polymorphic_identity": "cat"}

    return Animal, Dog, Cat


def test_a_field_of_a_subclass_is_for_the_rows_of_that_subclass(client):
    Animal, Dog, Cat = _animals()

    class AnimalSchema(fr.IDSchema):
        kind: fr.ReadOnly[str]
        name: str
        tricks: int | None = None
        lives: int | None = None
        toys: int = 0

    @fr.include_view(client.app)
    class AnimalView(fr.AsyncReactAdminView):
        prefix = "/animals"
        model = Animal
        schema = AnimalSchema

        async def create(self, data):
            model = Dog if data.tricks is not None else Cat
            return await fr.objects.async_make_new_object(self.session, model, data)

    create_tables()
    dog = client.post("/animals/", json={"name": "Rex", "tricks": 2}).json()
    assert (dog["kind"], dog["tricks"]) == ("dog", 2)
    cat = client.post("/animals/", json={"name": "Tom", "lives": 9, "tricks": None})
    cat = cat.json()
    assert (cat["kind"], cat["lives"]) == ("cat", 9)

    # react-admin sends the whole row back
    url = f"/animals/{cat['id']}"
    assert client.put(url, json={**cat, "lives": 8}).json() == {**cat, "lives": 8}
    refused = client.put(url, json={**cat, "tricks": 1}, assert_status_code=422)
    assert refused.json()["detail"][0]["loc"] == ["body", "tricks"]
    assert "kind of row" in refused.json()["detail"][0]["msg"]


class _Color(enum.Enum):
    RED = "red"


@pytest.mark.parametrize(
    "field_type, default, other",
    [
        (int | None, {"default": 3}, 4),
        (decimal.Decimal, {"default": "1.50"}, "2"),
        (datetime.date, {"default": "2020-01-01"}, "2021-01-01"),
        (
            fr.UTCDatetime,
            {"default": datetime.datetime(2020, 1, 1)},
            "2021-01-01T00:00:00Z",
        ),
        (_Color | None, {"default": "red"}, None),
        (list[int], {"default_factory": list}, [1]),
    ],
)
@pytest.mark.filterwarnings("ignore:Pydantic serializer warnings")
def test_a_row_of_another_class_can_be_sent_back(client, field_type, default, other):
    """What a ``GET`` returned is accepted, whatever the default is."""

    class Animal(fr.IDMixin, SharedBase):
        kind: Mapped[str] = mapped_column(init=False)
        name: Mapped[str]
        __mapper_args__ = {"polymorphic_on": "kind", "polymorphic_identity": "animal"}

    class Dog(Animal):
        __tablename__ = None
        extra: Mapped[Any] = mapped_column(JSON, nullable=True)
        __mapper_args__ = {"polymorphic_identity": "dog"}

    @fr.include_view(client.app)
    class AnimalView(fr.AsyncReactAdminView):
        prefix = "/animals"
        model = Animal
        schema = _schema(
            name=(str, ...), extra=(field_type, pydantic.Field(alias="more", **default))
        )

    create_tables()
    row = client.post("/animals/", json={"name": "Tom"}).json()
    assert row["more"] is not None
    url = f"/animals/{row['id']}"
    renamed = {**row, "name": "Tim"}
    assert client.put(url, json=renamed).json() == renamed
    assert client.patch(url, json={"more": row["more"]}).json() == renamed
    if other is None:
        assert client.put(url, json={**row, "more": None}).json() == row
    else:
        body = {**row, "more": other}
        refused = client.put(url, json=body, assert_status_code=422)
        assert refused.json()["detail"][0]["loc"] == ["body", "more"]


def test_the_settings_and_validators_of_the_schema_count_for_a_default():
    _, _, Cat = _animals()

    class CatUpdate(fr.BaseSchema):
        model_config = pydantic.ConfigDict(
            use_enum_values=True, arbitrary_types_allowed=True
        )
        tricks: _Color = _Color.RED
        toys: str = "a"
        kind: fr.ReadOnly[object | None] = None

        @pydantic.field_validator("toys")
        @classmethod
        def _upper(cls, value):
            return value.upper()

    cat = Cat(name="Tom", lives=9)
    apply_update_to_object(cat, CatUpdate(tricks="red", toys="a"))
    with pytest.raises(RequestValidationError, match="kind of row"):
        apply_update_to_object(cat, CatUpdate(toys="b"))


def test_a_field_that_the_client_left_out_is_not_compared():
    """Such as a time, which has another default each time."""
    _, _, Cat = _animals()
    calls = iter(range(9))

    class CatCreate(fr.BaseSchema):
        name: str
        tricks: int = pydantic.Field(default_factory=lambda: next(calls))

    assert build_create_plan(Cat, CatCreate(name="Tom")).kwargs == {"name": "Tom"}


def test_a_backref_of_one_subclass_that_another_subclass_declares(sync_db):
    """The first write has no such field, and it must not decide for later
    writes: SQLAlchemy adds the ``backref`` at the first use of a model."""
    engine, make_session = sync_db

    class Animal(fr.IDMixin, SharedBase):
        kind: Mapped[str] = mapped_column(init=False)
        name: Mapped[str]
        __mapper_args__ = {"polymorphic_on": "kind", "polymorphic_identity": "animal"}

    class Dog(Animal):
        __tablename__ = None
        dog_owner_id: Mapped[int | None] = mapped_column(ForeignKey("owner.id"))
        owner = relationship("Owner", foreign_keys=dog_owner_id)
        __mapper_args__ = {"polymorphic_identity": "dog"}

    class Cat(Animal):
        __tablename__ = None
        cat_owner_id: Mapped[int | None] = mapped_column(
            ForeignKey("owner.id"), init=False
        )
        __mapper_args__ = {"polymorphic_identity": "cat"}

    class Owner(fr.IDMixin, SharedBase):
        cats = relationship(Cat, foreign_keys=Cat.cat_owner_id, backref="owner")

    class CatCreate(fr.BaseSchema):
        name: str
        owner: fr.IDRef[Owner] | None = None

    SharedBase.metadata.create_all(engine)
    build_create_plan(Cat, CatCreate(name="Tom"))
    with make_session() as session:
        session.add(Owner())
        session.flush()
        cat = make_new_object(session, Cat, CatCreate(name="Tim", owner=1))
        session.flush()
        assert cat.cat_owner_id == 1


def test_a_default_that_reads_the_other_fields_is_not_compared(sync_db):
    _, make_session = sync_db
    _, _, Cat = _animals()

    class CatUpdate(fr.BaseSchema):
        name: str = ""
        tricks: int = pydantic.Field(default_factory=lambda data: len(data["name"]))

    cat = Cat(name="Tom", lives=9)
    with make_session() as session:
        update_object(session, cat, CatUpdate(name="Tim"))
        assert cat.name == "Tim"
        with pytest.raises(RequestValidationError, match="kind of row"):
            update_object(session, cat, CatUpdate(tricks=1))


@pytest.mark.parametrize("abstract", [True, False])
def test_a_subclass_without_a_table_does_not_count(abstract):
    sqlmodel = pytest.importorskip("sqlmodel")

    if abstract:

        class Thing(fr.IDMixin, SharedBase):
            name: Mapped[str]

        class Below(Thing):
            __abstract__ = True
    else:

        class TableBase(sqlmodel.SQLModel, registry=_own_registry()):
            pass

        class Thing(TableBase, table=True):
            id: int | None = sqlmodel.Field(default=None, primary_key=True)
            name: str

        class ThingPublic(Thing):
            extra_info: str | None = None

    with pytest.raises(RestlyConfigurationError, match="no attribute nmae"):
        _register(model=Thing, schema=_schema(name=(str, ...), nmae=(str, ...)))


# --- the constructor ---------------------------------------------------------


class _DataclassBase(MappedAsDataclass, DeclarativeBase):
    pass


class _InitVarUser(_DataclassBase):
    __tablename__ = "init_var_user"
    id: Mapped[int] = mapped_column(primary_key=True, init=False)
    password: dataclasses.InitVar[str]
    hint: dataclasses.InitVar[str | None] = None
    password_hash: Mapped[str] = mapped_column(init=False)

    def __post_init__(self, password: str, hint: str | None) -> None:
        self.password_hash = f"hash({password})"


@pytest.mark.parametrize("field", ["password", "hint"])
def test_an_init_var_is_for_a_create_only(field):
    body = _schema("UserBody", fr.BaseSchema, **{field: (str, ...)})
    settings = {"model": _InitVarUser, "schema": _schema("UserSchema")}

    _register(create_schema=body, **settings)
    with pytest.raises(
        RestlyConfigurationError,
        match=f"update_schema has the field {field}, but only the constructor",
    ):
        _register(update_schema=body, **settings)


def test_a_constructor_counts_for_the_names_that_it_spells_out():
    """A ``**rest`` does not count: most constructors only pass it on, so a
    wrong name would register."""

    class Thing(_plain_base()):
        __tablename__ = "thing"
        id: Mapped[int] = mapped_column(primary_key=True)
        name: Mapped[str]

        def __init__(self, *, first=None, **rest):
            super().__init__(name=f"{first} {rest['last']}")

    main = _schema(name=(str, ...))
    first = _schema("ThingCreate", fr.BaseSchema, first=(str, ...))
    _register(model=Thing, schema=main, create_schema=first)
    last = _schema("ThingCreate", fr.BaseSchema, last=(str, ...))
    with pytest.raises(RestlyConfigurationError, match="no attribute last"):
        _register(model=Thing, schema=main, create_schema=last)


def test_a_constructor_without_the_name_of_a_column(sync_db):
    engine, make_session = sync_db

    class Thing(_plain_base()):
        __tablename__ = "thing"
        id: Mapped[int] = mapped_column(primary_key=True)
        name: Mapped[str]
        note: Mapped[str]

        def __init__(self, name):
            self.name = name.upper()

    view = _register(model=Thing, schema=_schema(name=(str, ...), note=(str, ...)))
    SharedBase.metadata.create_all(engine)
    with make_session() as session:
        data = view.create_schema(name="a", note="b")
        thing = make_new_object(session, Thing, data)
        session.flush()
        assert (thing.name, thing.note) == ("A", "b")


def test_a_constructor_that_passes_its_keywords_on_to_a_dataclass(sync_db):
    """The constructor of the dataclass refuses an ``init=False`` field."""
    engine, make_session = sync_db

    class Owner(fr.IDMixin, SharedBase):
        name: Mapped[str]

    class Animal(fr.IDMixin, SharedBase):
        name: Mapped[str]
        note: Mapped[str | None] = mapped_column(init=False)
        owner_id: Mapped[int | None] = mapped_column(ForeignKey(Owner.id), init=False)
        owner: Mapped[Owner | None] = relationship(init=False)

    class Dog(Animal):
        __tablename__ = None

        def __init__(self, **kwargs):
            super().__init__(**kwargs)

    schema = _schema(name=(str, ...), note=(str, ...), owner=(fr.IDRef[Owner], ...))
    view = _register(model=Dog, schema=schema)
    SharedBase.metadata.create_all(engine)
    with make_session() as session:
        session.add(Owner(name="a"))
        session.flush()
        data = view.create_schema(name="Rex", note="n", owner=1)
        dog = make_new_object(session, Dog, data)
        session.flush()
        assert (dog.name, dog.note, dog.owner_id) == ("Rex", "n", 1)


# --- a property with a setter ------------------------------------------------


class _Hashed:
    @property
    def password(self) -> str:
        raise AttributeError("the password cannot be read")

    @password.setter
    def password(self, value: str) -> None:
        self.password_hash = f"hash({value})"


def _plain_user():
    class User(_Hashed, _plain_base()):
        __tablename__ = "user"
        id: Mapped[int] = mapped_column(primary_key=True)
        email: Mapped[str]
        password_hash: Mapped[str]

    return User


def _dataclass_user():
    class User(_Hashed, fr.IDMixin, SharedBase):
        email: Mapped[str]
        password_hash: Mapped[str] = mapped_column(init=False)

    return User


def _sqlmodel_user():
    sqlmodel = pytest.importorskip("sqlmodel")

    class TableBase(sqlmodel.SQLModel, registry=_own_registry()):
        pass

    class User(_Hashed, TableBase, table=True):
        id: int | None = sqlmodel.Field(default=None, primary_key=True)
        email: str
        password_hash: str | None = None

    return User


@pytest.mark.parametrize("make_model", [_plain_user, _dataclass_user, _sqlmodel_user])
@pytest.mark.parametrize("secret", [str, pydantic.SecretStr])
def test_a_property_with_a_setter_takes_the_field(client, make_model, secret):
    User = make_model()
    stored = []

    @fr.include_view(client.app)
    class UserView(fr.AsyncRestView):
        prefix = "/users"
        model = User
        schema = _schema(
            "UserSchema", email=(str, ...), password=(fr.WriteOnly[secret], ...)
        )

        async def after_action_commit(self, action, *, new, **kwargs):
            stored.append(new.password_hash)

    create_tables()
    created = client.post("/users/", json={"email": "a@b.c", "password": "one"})
    assert created.json() == {"id": created.json()["id"], "email": "a@b.c"}
    url = f"/users/{created.json()['id']}"
    client.patch(url, json={"password": "two"})
    client.patch(url, json={"email": "d@e.f"})
    assert stored == ["hash(one)", "hash(two)", "hash(two)"]


@pytest.mark.parametrize("as_dataclass", [False, True])
def test_a_reference_goes_to_a_property_with_a_setter(sync_db, as_dataclass):
    """It gets the row, as a relationship does."""
    engine, make_session = sync_db

    class Owner(fr.IDMixin, SharedBase):
        name: Mapped[str]

    class Thing(SharedBase if as_dataclass else _plain_base()):
        __tablename__ = "thing"
        id: Mapped[int] = mapped_column(
            primary_key=True, **({"init": False} if as_dataclass else {})
        )
        owner_name: Mapped[str | None] = mapped_column(default=None)

        @property
        def owner(self): ...

        @owner.setter
        def owner(self, value):
            self.owner_name = None if value is None else value.name

    body = _schema("ThingBody", fr.BaseSchema, owner=(Optional[fr.IDRef[Owner]], None))
    SharedBase.metadata.create_all(engine)
    with make_session() as session:
        session.add_all([Owner(name="Ann"), Owner(name="Bob")])
        session.commit()
        thing = make_new_object(session, Thing, body(owner=1))
        assert thing.owner_name == "Ann"
        update_object(session, thing, body(owner=2))
        assert thing.owner_name == "Bob"
        update_object(session, thing, body())
        assert thing.owner_name == "Bob"
        update_object(session, thing, body(owner=None))
        assert thing.owner_name is None
        assert make_new_object(session, Thing, body()).owner_name is None
        assert make_new_object(session, Thing, body(owner=None)).owner_name is None


# --- at the write ------------------------------------------------------------


def test_a_custom_route_with_a_field_that_the_model_lacks_raises(client):
    """On the first request, also when the client does not send the field. So
    a test of the route finds the mistake."""

    class Thing(fr.IDMixin, SharedBase):
        name: Mapped[str]

    class ThingSchema(fr.IDSchema):
        name: str

    class Rename(fr.BaseSchema):
        name: str
        reason: str | None = None

    @fr.include_view(client.app)
    class ThingView(fr.AsyncRestView):
        prefix = "/things"
        model = Thing
        schema = ThingSchema

        @fr.post("/named")
        async def named(self, data: Rename) -> ViewResponse:
            return await self.handle_create(data)

        @fr.patch("/{id}/name")
        async def rename(self, id: IDType, data: Rename) -> ViewResponse:
            return await self.handle_update(id, data)

    create_tables()
    created = client.post("/things/", json={"name": "a"}).json()
    refused = "Rename has the field reason, but the model Thing has no attribute"
    for body in ({"name": "b"}, {"name": "b", "reason": "x"}):
        with pytest.raises(RestlyConfigurationError, match=refused):
            client.post("/things/named", json=body)
        with pytest.raises(RestlyConfigurationError, match=refused):
            client.patch(f"/things/{created['id']}/name", json=body)
    assert client.get("/things/").json()["data"] == [created]


# --- extra fields ------------------------------------------------------------


@pytest.mark.parametrize(
    "view_class",
    [fr.RestView, fr.AsyncRestView, fr.ReactAdminView, fr.AsyncReactAdminView],
)
@pytest.mark.parametrize("own_schemas", [True, False])
def test_an_extra_key_is_never_written(client, sync_db, view_class, own_schemas):
    """With ``extra="allow"`` the client chooses the names of the extra keys. A
    write of them would let a client set each column of the row."""

    class Team(fr.IDMixin, SharedBase):
        name: Mapped[str]

    class User(fr.IDMixin, SharedBase):
        name: Mapped[str]
        admin: Mapped[bool] = mapped_column(default=False)
        hidden: Mapped[str] = mapped_column(default="mine")
        team_id: Mapped[int | None] = mapped_column(ForeignKey(Team.id), default=None)
        team: Mapped[Team | None] = relationship(default=None)

        @property
        def role(self) -> str:
            return "admin" if self.admin else "user"

        @role.setter
        def role(self, value: str) -> None:
            self.admin = value == "admin"

    allow = pydantic.ConfigDict(extra="allow")

    class UserSchema(fr.IDSchema):
        model_config = allow
        name: str
        admin: fr.ReadOnly[bool]

    class UserBody(fr.BaseSchema):
        model_config = allow
        name: str = "a"

    class WholeRow(fr.IDSchema):
        name: str
        admin: bool
        hidden: str
        team_id: int | None

    class UserView(view_class):
        prefix = "/users"
        model = User
        schema = UserSchema
        response_schema = WholeRow

    if own_schemas:
        UserView.create_schema = UserView.update_schema = UserBody
    fr.include_view(client.app, UserView)
    create_tables()
    SharedBase.metadata.create_all(sync_db[0])
    extra = {
        "id": 99,
        "admin": True,
        "hidden": "theirs",
        "team_id": 7,
        "team": 7,
        "role": "admin",
        "metadata": 1,
        "nonsense": 1,
    }
    row = {"id": 1, "admin": False, "hidden": "mine", "team_id": None}
    created = client.post("/users/", json={"name": "a", **extra})
    assert created.json() == {**row, "name": "a"}
    changed = client.patch("/users/1", json={"name": "b", **extra})
    assert changed.json() == {**row, "name": "b"}
    if hasattr(view_class, "put"):
        replaced = client.put("/users/1", json={**extra, "name": "c", "id": 1})
        assert replaced.json() == {**row, "name": "c"}


def test_own_code_can_read_the_extra_keys(sync_db):
    engine, make_session = sync_db

    class Thing(fr.IDMixin, SharedBase):
        name: Mapped[str]

    class ThingBody(pydantic.BaseModel, extra="allow"):
        name: str

    SharedBase.metadata.create_all(engine)
    with make_session() as session:
        data = ThingBody(name="a", other=1)
        thing = make_new_object(session, Thing, data)
        update_object(session, thing, ThingBody(name="b", other=2, id=5))
        session.flush()
        assert (thing.id, thing.name) == (1, "b")
        assert data.model_extra == {"other": 1}


@pytest.mark.parametrize("extra", ["ignore", "forbid", "allow"])
def test_a_value_that_own_code_adds_to_the_data(sync_db, extra):
    """``model_copy`` can add a name that the schema does not declare. It comes
    from the server, so it is written. With ``extra="allow"``, Pydantic keeps
    it with the keys of the client, and nothing can tell them apart."""
    engine, make_session = sync_db

    class Note(fr.IDMixin, SharedBase):
        name: Mapped[str]
        owner_id: Mapped[int] = mapped_column(default=0)

    class NoteBody(pydantic.BaseModel, extra=extra):
        name: str

    SharedBase.metadata.create_all(engine)
    with make_session() as session:
        data = NoteBody(name="a")
        note = make_new_object(session, Note, data.model_copy(update={"owner_id": 7}))
        session.flush()
        assert note.owner_id == (0 if extra == "allow" else 7)
        update_object(session, note, data.model_copy(update={"owner_id": 8}))
        assert note.owner_id == (0 if extra == "allow" else 8)
        if extra == "allow":
            data.owner_id = 9
            assert make_new_object(session, Note, data).owner_id == 0


@pytest.mark.parametrize("view_class", [fr.RestView, fr.AsyncRestView])
@pytest.mark.parametrize("by_name", [True, False])
def test_an_extra_key_cannot_take_the_name_of_a_field(
    client, sync_db, view_class, by_name
):
    """For the alias ``userRole``, Pydantic keeps ``user_role`` as an extra key
    next to the field ``user_role``. The checks read the one, so a write of the
    other would pass them by."""

    class User(fr.IDMixin, SharedBase):
        user_role: Mapped[str]
        age: Mapped[int] = mapped_column(default=1)

    class UserSchema(fr.IDSchema):
        model_config = pydantic.ConfigDict(
            extra="allow", alias_generator=to_camel, populate_by_name=by_name
        )
        user_role: str = "user"
        age: fr.ReadOnly[int] = pydantic.Field(alias="userAge")

    def authorize(self, action, obj=None, data=None):
        if data is not None and data.user_role == "hr":
            raise fr.exc.Forbidden("no")

    async def async_authorize(self, action, obj=None, data=None):
        authorize(self, action, obj, data)

    is_async = view_class is fr.AsyncRestView
    settings = {
        "prefix": "/users",
        "model": User,
        "schema": UserSchema,
        "authorize": async_authorize if is_async else authorize,
    }
    fr.include_view(client.app, type("UserView", (view_class,), settings))
    create_tables()
    SharedBase.metadata.create_all(sync_db[0])
    refused = {
        "type": "extra_forbidden",
        "loc": ["body", "user_role"],
        "msg": "Send this field only as 'userRole'",
        "input": "hr",
    }
    row = {"id": 1, "userRole": "user", "userAge": 1}
    assert client.post("/users/", json={"userRole": "user"}).json() == row
    both = {"userRole": "user", "user_role": "hr"}
    for send, path in [(client.post, "/users/"), (client.patch, "/users/1")]:
        send(path, json={"userRole": "hr"}, assert_status_code=403)
        answer = send(path, json=both, assert_status_code=422)
        assert answer.json()["detail"] == [refused]
        status = 403 if by_name else 422
        send(path, json={"user_role": "hr"}, assert_status_code=status)
    assert client.get("/users/").json()["data"] == [row]
    changed = client.patch("/users/1", json={"userRole": "x", "age": 9, "userAge": 9})
    assert changed.json() == {**row, "userRole": "x"}


@pytest.mark.parametrize("column_type", [JSON, PydanticJSON])
def test_an_extra_key_in_a_document_cannot_take_the_name_of_a_field(
    client, sync_db, column_type
):
    """The dump of a document writes the extra key over the field. The column
    would then hold a value that no check has seen."""

    class Part(pydantic.BaseModel):
        model_config = pydantic.ConfigDict(extra="allow", alias_generator=to_camel)
        max_size: int = pydantic.Field(1, le=10)
        path: int = pydantic.Field(1, validation_alias=pydantic.AliasPath("p", 0))

    class Doc(pydantic.BaseModel, extra="allow"):
        parts: list[Part] = []
        by_name: dict[str, Part] = {}

    class Shop(fr.IDMixin, SharedBase):
        doc: Mapped[Doc] = mapped_column(
            JSON if column_type is JSON else PydanticJSON(Doc)
        )

    class ShopSchema(fr.IDSchema):
        doc: Doc

    class ShopView(fr.RestView):
        prefix = "/shops"
        model = Shop
        schema = ShopSchema

    fr.include_view(client.app, ShopView)
    SharedBase.metadata.create_all(sync_db[0])
    good = {"parts": [{"maxSize": 2, "color": "red"}], "note": {"max_size": 3}}
    created = client.post("/shops/", json={"doc": good}).json()
    assert created["doc"]["parts"][0]["color"] == "red"
    assert created["doc"]["note"] == {"max_size": 3}
    evil = {"maxSize": 2, "max_size": "evil", "path": 5}
    bad = {"parts": [{}, evil], "by_name": {"a": evil}}
    for send, path in [(client.post, "/shops/"), (client.patch, "/shops/1")]:
        errors = send(path, json={"doc": bad}, assert_status_code=422).json()["detail"]
        assert [(error["loc"][2:], error["msg"]) for error in errors] == [
            (["parts", 1, "max_size"], "Send this field only as 'maxSize'"),
            (["parts", 1, "path"], "Extra inputs are not permitted"),
            (["by_name", "a", "max_size"], "Send this field only as 'maxSize'"),
            (["by_name", "a", "path"], "Extra inputs are not permitted"),
        ]
    assert client.get("/shops/").json()["data"] == [created]


class _Part(pydantic.BaseModel):
    model_config = pydantic.ConfigDict(extra="allow", alias_generator=to_camel)
    max_size: int = pydantic.Field(1, le=10)


@pytest.mark.parametrize(
    ("type_", "value", "path"),
    [
        (list[_Part], [{}, {"max_size": 11}], [1]),
        (collections.deque[_Part], [{}, {"max_size": 11}], [1]),
        (tuple[_Part, int], [{"max_size": 11}, 1], [0]),
        (pydantic.RootModel[list[_Part]], [{"max_size": 11}], [0]),
        (dict[uuid.UUID, _Part], {str(uuid.UUID(int=1)): {"max_size": 11}}, None),
    ],
)
@pytest.mark.parametrize("view_class", [fr.RestView, fr.AsyncRestView])
def test_own_code_in_a_write_action_gets_no_unchecked_value(
    client, sync_db, view_class, type_, value, path
):
    """The write action checks its ``data``, also when own code stores it."""

    class Shop(fr.IDMixin, SharedBase):
        doc: Mapped[Any] = mapped_column(JSON)

    class ShopBody(pydantic.BaseModel):
        doc: type_

    def authorize(self, action, obj=None, data=None):
        raise AssertionError("the body is refused before this")

    async def async_authorize(self, action, obj=None, data=None):
        authorize(self, action, obj, data)

    def add(self, data):
        shop = Shop(doc=data.doc)
        with self.write_action("create", obj=shop, data=data):
            self.session.add(shop)

    async def async_add(self, data):
        shop = Shop(doc=data.doc)
        async with self.write_action("create", obj=shop, data=data):
            self.session.add(shop)

    is_async = view_class is fr.AsyncRestView
    method = async_add if is_async else add
    method.__annotations__["data"] = ShopBody
    settings = {
        "prefix": "/shops",
        "model": Shop,
        "schema": _schema(doc=(Any, ...)),
        "authorize": async_authorize if is_async else authorize,
        "add": fr.post("/add")(method),
    }
    fr.include_view(client.app, type("ShopView", (view_class,), settings))
    answer = client.post("/shops/add", json={"doc": value}, assert_status_code=422)
    (error,) = answer.json()["detail"]
    path = [str(uuid.UUID(int=1))] if path is None else path
    assert error["loc"] == ["body", "doc", *path, "max_size"]


def test_a_deep_body_takes_no_extra_memory():
    """A full path for each part would take gigabytes for this body."""
    deep = []
    for _ in range(10_000):
        deep = [deep]
    data = _Part(note=deep)
    tracemalloc.start()
    try:
        refuse_extra_keys_named_as_a_field(data)
        assert tracemalloc.get_traced_memory()[1] < 5_000_000
    finally:
        tracemalloc.stop()


def test_an_extra_relationship_does_not_clear_the_foreign_key(sync_db):
    """The relationship counts as not sent. On SQLAlchemy 2.0, its default
    ``None`` would otherwise go over the id at the flush."""
    engine, make_session = sync_db

    class Team(fr.IDMixin, SharedBase):
        name: Mapped[str]

    class User(fr.IDMixin, SharedBase):
        team_id: Mapped[int | None] = mapped_column(ForeignKey(Team.id), default=None)
        team: Mapped[Team | None] = relationship(default=None)

    class UserBody(pydantic.BaseModel, extra="allow"):
        team_id: int

    SharedBase.metadata.create_all(engine)
    with make_session() as session:
        session.add(Team(name="a"))
        session.flush()
        user = make_new_object(session, User, UserBody(team_id=1, team=5))
        session.flush()
        session.refresh(user)
        assert user.team_id == 1


def test_an_extra_key_starts_no_query(sync_db):
    """Not for a relationship of the model, and not for a value that is a
    reference."""
    engine, make_session = sync_db

    class Book(fr.IDMixin, SharedBase):
        shelf_id: Mapped[int] = mapped_column(ForeignKey("shelf.id"))

    class Shelf(fr.IDMixin, SharedBase):
        name: Mapped[str]
        books: Mapped[list[Book]] = relationship(default_factory=list)

    class ShelfBody(pydantic.BaseModel, extra="allow"):
        __pydantic_extra__: dict[str, fr.IDRef[Shelf]]
        name: str

    SharedBase.metadata.create_all(engine)
    with make_session() as session:
        session.add(Shelf(name="a"))
        session.commit()
        shelf = session.scalars(select(Shelf)).one()
        statements = []
        event.listen(
            engine, "before_cursor_execute", lambda *args: statements.append(args[2])
        )
        update_object(session, shelf, ShelfBody(name="b", books=1, other=99))
        make_new_object(session, Shelf, ShelfBody(name="c", books=1, other=99))
        assert (shelf.name, statements) == ("b", [])


# --- fr.CustomWrite ----------------------------------------------------------


@pytest.fixture
def articles(client):
    class Tag(fr.IDMixin, SharedBase):
        name: Mapped[str]
        article_id: Mapped[int] = mapped_column(ForeignKey("article.id"), init=False)

    class Article(fr.IDMixin, SharedBase):
        __tablename__ = "article"
        title: Mapped[str]
        tags: Mapped[list[Tag]] = relationship(
            lazy="selectin", cascade="all, delete-orphan", default_factory=list
        )

        @property
        def tag_list(self) -> list[str]:
            return [tag.name for tag in self.tags]

    class ArticleSchema(fr.IDSchema):
        title: str
        tag_list: fr.CustomWrite[list[str]] = []

    @fr.include_view(client.app)
    class ArticleView(fr.AsyncRestView):
        prefix = "/articles"
        model = Article
        schema = ArticleSchema

        async def create(self, data):
            article = await super().create(data)
            article.tags = [Tag(name=name) for name in data.tag_list]
            return article

        async def update(self, obj, data):
            if "tag_list" in data.model_fields_set:
                obj.tags = [Tag(name=name) for name in data.tag_list]
            return await super().update(obj, data)

    create_tables()
    return ArticleView


def test_the_view_writes_a_custom_write_field(client, articles):
    created = client.post("/articles/", json={"title": "a", "tag_list": ["x", "y"]})
    assert created.json()["tag_list"] == ["x", "y"]
    url = f"/articles/{created.json()['id']}"
    changed = client.patch(url, json={"title": "b", "tag_list": ["z"]})
    assert changed.json() == {**created.json(), "title": "b", "tag_list": ["z"]}
    assert client.patch(url, json={"title": "c"}).json()["tag_list"] == ["z"]
    assert client.post("/articles/", json={"title": "d"}).json()["tag_list"] == []


def test_the_create_and_update_schemas_keep_the_marker(articles):
    create, update = articles.create_schema, articles.update_schema
    assert get_writable_inputs(create(title="a", tag_list=["x"])) == {"title": "a"}
    assert get_writable_inputs(update(title="a", tag_list=["x"])) == {"title": "a"}


def test_openapi_shows_a_custom_write_field_as_any_other(client, articles):
    schemas = client.app.openapi()["components"]["schemas"]
    tag_list = {"type": "array", "items": {"type": "string"}, "title": "Tag List"}
    assert schemas["ArticleCreate"]["properties"]["tag_list"] == {
        **tag_list,
        "default": [],
    }
    assert "tag_list" in schemas["ArticleUpdate"]["properties"]
    assert schemas["ArticleResponse"]["properties"]["tag_list"] == {
        **tag_list,
        "default": [],
    }


def test_a_custom_write_field_can_be_write_only():
    class UserSchema(fr.BaseSchema):
        password: fr.WriteOnly[fr.CustomWrite[str]]
        token: fr.CustomWrite[fr.WriteOnly[str]]

    user = UserSchema(password="a", token="b")
    assert user.model_dump() == {}
    assert get_writable_inputs(user) == {}


@pytest.mark.parametrize(
    "field_type", [Optional[fr.CustomWrite[str]], list[fr.CustomWrite[str]]]
)
def test_a_custom_write_marker_inside_a_type_is_refused(field_type):
    with pytest.raises(RestlyConfigurationError, match="nests the CustomWrite marker"):
        _schema("Buried", fr.BaseSchema, field=(field_type, None))

    class Thing(fr.IDMixin, SharedBase):
        name: Mapped[str]

    with pytest.raises(RestlyConfigurationError, match="nests the CustomWrite marker"):
        _register(
            model=Thing,
            schema=_schema(name=(str, ...)),
            update_schema=_schema(
                "Plain", pydantic.BaseModel, field=(field_type, None)
            ),
        )


def test_a_custom_write_field_with_the_name_of_a_relationship(sync_db):
    """The default ``None`` of the relationship does not reset the foreign
    key, as for any relationship that the body does not set."""
    engine, make_session = sync_db

    class Owner(fr.IDMixin, SharedBase):
        name: Mapped[str]

    class Thing(fr.IDMixin, SharedBase):
        owner_id: Mapped[int | None] = mapped_column(ForeignKey(Owner.id), default=None)
        owner: Mapped[Owner | None] = relationship(default=None)

    class ThingCreate(fr.BaseSchema):
        owner_id: int
        owner: fr.CustomWrite[str]

    SharedBase.metadata.create_all(engine)
    with make_session() as session:
        session.add(Owner(name="Ann"))
        session.commit()
        thing = make_new_object(session, Thing, ThingCreate(owner_id=1, owner="Ann"))
        session.flush()
        assert thing.owner_id == 1
        assert thing.owner.name == "Ann"


def test_a_reference_in_a_custom_write_field_is_checked(client):
    class Tag(fr.IDMixin, SharedBase):
        name: Mapped[str]

    class Post(fr.IDMixin, SharedBase):
        title: Mapped[str]

    class PostCreate(fr.BaseSchema):
        title: str
        tag_ids: fr.CustomWrite[list[fr.MustExist[int, Tag]]]
        main_tag: fr.CustomWrite[Optional[fr.IDRef[Tag]]] = None

    class PostSchema(fr.IDSchema):
        title: str

    _register(
        fr.AsyncRestView,
        client.app,
        model=Post,
        schema=PostSchema,
        create_schema=PostCreate,
    )
    create_tables()

    body = {"title": "a", "tag_ids": [7]}
    refused = client.post("/things/", json=body, assert_status_code=404)
    assert "tag_ids" in refused.json()["detail"]
    body = {"title": "a", "tag_ids": [], "main_tag": 7}
    refused = client.post("/things/", json=body, assert_status_code=404)
    assert "main_tag" in refused.json()["detail"]


def test_the_lint_skips_a_column_that_the_view_writes():
    class Thing(fr.IDMixin, SharedBase):
        owner_id: Mapped[int] = mapped_column(insert_default=1, init=False)

    fr.configure(warn_on_misuse=True)
    try:
        with pytest.warns(RestlyMisuseWarning, match="owner_id is writable"):
            _register(model=Thing, schema=_schema(owner_id=(int, ...)))
        with warnings.catch_warnings():
            warnings.simplefilter("error")
            _register(model=Thing, schema=_schema(owner_id=(fr.CustomWrite[int], ...)))
    finally:
        fr.configure(warn_on_misuse=False)


@pytest.mark.parametrize("name_of_field", ["tags", "tag_ids"])
def test_a_view_that_sets_a_collection_itself(client, name_of_field):
    """Restly loads the old collection first when the field has its name, as
    for a field that Restly writes. SQLAlchemy cannot read it on an async
    session. Under another name, the view loads it."""

    class Tag(fr.IDMixin, SharedBase):
        name: Mapped[str]

    class Link(SharedBase):
        article_id: Mapped[int] = mapped_column(
            ForeignKey("article.id"), primary_key=True
        )
        tag_id: Mapped[int] = mapped_column(ForeignKey("tag.id"), primary_key=True)

    class Article(fr.IDMixin, SharedBase):
        title: Mapped[str]
        tags: Mapped[list[Tag]] = relationship(secondary="link", default_factory=list)

    ArticleSchema = _schema(
        title=(str, ...),
        **{name_of_field: (fr.WriteOnly[fr.CustomWrite[list[int]]], ...)},
    )

    @fr.include_view(client.app)
    class ArticleView(fr.AsyncRestView):
        prefix = "/articles"
        model = Article
        schema = ArticleSchema

        async def find_tags(self, data):
            stmt = select(Tag).where(Tag.id.in_(getattr(data, name_of_field)))
            return list(await self.session.scalars(stmt))

        async def create(self, data):
            article = await super().create(data)
            article.tags = await self.find_tags(data)
            return article

        async def update(self, obj, data):
            article = await super().update(obj, data)
            if name_of_field in data.model_fields_set:
                if name_of_field != "tags":
                    await self.session.refresh(article, ["tags"])
                article.tags = await self.find_tags(data)
            return article

    create_tables()

    async def tags(add: bool = False):
        async with fr.open_async_session() as session:
            if add:
                session.add_all([Tag(name="a"), Tag(name="b")])
                await session.commit()
            return [
                tuple(row)
                for row in await session.execute(select(Link.article_id, Link.tag_id))
            ]

    asyncio.run(tags(add=True))
    client.post("/articles/", json={"title": "t", name_of_field: [1]})
    assert asyncio.run(tags()) == [(1, 1)]
    client.patch("/articles/1", json={name_of_field: [2]})
    assert asyncio.run(tags()) == [(1, 2)]


# --- SQLModel ----------------------------------------------------------------


def test_a_sqlmodel_table_takes_each_attribute_that_can_be_set(sync_db):
    """SQLModel itself sets only its fields and its own relationships."""
    sqlmodel = pytest.importorskip("sqlmodel")
    engine, make_session = sync_db

    class TableBase(sqlmodel.SQLModel, registry=_own_registry()):
        pass

    class Book(_Hashed, TableBase, table=True):
        model_config = pydantic.ConfigDict(ignored_types=(hybrid_property,))
        id: int | None = sqlmodel.Field(default=None, primary_key=True)
        title: str = ""
        password_hash: str = ""
        author_id: int | None = sqlmodel.Field(default=None, foreign_key="author.id")

        def __init__(self, **data):
            super().__init__(**data)

        @hybrid_property
        def mixed(self):
            return self.title

        @mixed.inplace.setter
        def _set_mixed(self, value):
            self.title = value

    class Author(TableBase, table=True):
        id: int | None = sqlmodel.Field(default=None, primary_key=True)
        books: list[Book] = sqlmodel.Relationship(
            sa_relationship_kwargs={"backref": "author"}
        )

    Book.label = synonym("title")
    view = _register(
        model=Book,
        schema=_schema(
            mixed=(str | None, None),
            label=(str | None, None),
            password=(fr.WriteOnly[str | None], None),
            author=(Optional[fr.IDRef[Author]], None),
        ),
    )

    SharedBase.metadata.create_all(engine)
    with make_session() as session:
        session.add_all([Author(), Author()])
        session.flush()
        for name, column in {
            "mixed": "title",
            "label": "title",
            "password": "password_hash",
        }.items():
            data = view.create_schema(**{name: "a"})
            book = make_new_object(session, Book, data)
            session.flush()
            assert getattr(book, column) in ("a", "hash(a)")
            update_object(session, book, view.update_schema(**{name: "b"}))
            assert getattr(book, column) in ("b", "hash(b)")
        by_id = _schema("BookBody", fr.BaseSchema, author_id=(fr.IDRef[Author], ...))
        book = make_new_object(session, Book, by_id(author_id=1))
        session.flush()
        update_object(session, book, by_id(author_id=2))
        assert (book.author_id, book.author.id) == (2, 2)
        book = make_new_object(session, Book, view.create_schema(author=1))
        session.flush()
        assert book.author_id == 1
        update_object(session, book, view.update_schema(author=2))
        session.flush()
        assert book.author_id == 2


# --- the schema that Restly generates ----------------------------------------


@pytest.mark.parametrize("init", [True, False])
def test_all_columns_marks_a_computed_column_read_only(client, init):
    class Box(_plain_base() if init else SharedBase):
        __tablename__ = "box"
        id: Mapped[int] = mapped_column(
            primary_key=True, **({} if init else {"init": False})
        )
        size: Mapped[int]
        twice: Mapped[int] = mapped_column(
            Computed("size * 2"), **({} if init else {"init": False})
        )

    @fr.include_view(client.app)
    class BoxView(fr.AsyncRestView):
        prefix = "/boxes"
        model = Box
        schema = fr.schemas.ALL_COLUMNS

    create_tables()
    assert list(BoxView.create_schema.model_fields) == ["size"]
    assert client.post("/boxes/", json={"size": 5}).json()["twice"] == 10
    assert client.patch("/boxes/1", json={"size": 6}).json()["twice"] == 12
