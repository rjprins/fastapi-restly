"""A view names its main schema, and ``fr.schemas.ALL_COLUMNS`` is the name
for the schema that Restly generates from the model.

These tests pin: a view with a model and no schema fails when it registers,
and the error lists the columns; ``ALL_COLUMNS`` gives the generated schema,
also from a base view; and a foreign key column of a generated schema gets
the check of a ``MustExist`` field.
"""

import inspect
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from typing import Any, get_args
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from fastapi import FastAPI
from sqlalchemy import ForeignKey, Uuid, event
from sqlalchemy.orm import (
    DeclarativeBase,
    Mapped,
    ORMExecuteState,
    Session,
    mapped_column,
    relationship,
    with_loader_criteria,
)

import fastapi_restly as fr
from fastapi_restly.exc import RestlyConfigurationError
from fastapi_restly.schemas._base import RefExists, _ref_exists_marker
from fastapi_restly.testing import RestlyTestClient

from ._models import SharedBase
from .conftest import create_tables


@dataclass
class _Api:
    view_base: type
    create_tables: Callable[[], None]

    @property
    def is_async(self) -> bool:
        return self.view_base is fr.AsyncRestView


@pytest.fixture(params=[fr.RestView, fr.AsyncRestView], ids=["sync", "async"])
def api(request: pytest.FixtureRequest) -> Iterator[_Api]:
    if request.param is fr.RestView:
        engine, _ = request.getfixturevalue("sync_db")
        yield _Api(request.param, lambda: SharedBase.metadata.create_all(engine))
    else:
        yield _Api(request.param, create_tables)


def _reference(schema: Any, field: str) -> Any:
    """The model that the field checks its value against, or ``None``."""
    marker = _ref_exists_marker(schema.model_fields[field])
    return None if marker is None else marker.model


# ---------------------------------------------------------------------------
# A view names its schema
# ---------------------------------------------------------------------------


def test_a_view_without_a_schema_fails_when_it_registers(api):
    class Account(fr.IDMixin, fr.TimestampsMixin, SharedBase):
        email: Mapped[str]
        hashed_password: Mapped[str]
        is_admin: Mapped[bool] = mapped_column(default=False)
        logins: Mapped[int] = mapped_column(default=0, init=False)

    class AccountView(api.view_base):
        prefix = "/accounts"
        model = Account

    with pytest.raises(RestlyConfigurationError) as caught:
        fr.include_view(FastAPI(), AccountView)

    message = str(caught.value)
    assert message.startswith("AccountView has no schema.")
    assert "set `schema = fr.schemas.ALL_COLUMNS`" in message
    assert "generates the class from Account." in message
    columns = message.split("filter and sort on them: ")[1].split(".")[0]
    for column in ("id", "email", "hashed_password", "is_admin", "logins"):
        assert column in columns.split(", ")
    # what the model or the server sets is not in the list of writes
    assert message.endswith("a client can write: email, hashed_password, is_admin.")


def test_the_error_names_the_class_that_sets_the_model(api):
    """On a subclass, ``schema`` would replace the narrow response schema of
    the base view. On the class that sets ``model``, that schema stays."""

    class Account(fr.IDMixin, SharedBase):
        email: Mapped[str]
        hashed_password: Mapped[str]

    class AccountPublic(fr.IDSchema):
        email: str

    class AccountBase(api.view_base):
        model = Account
        response_schema = AccountPublic

    class AccountView(AccountBase):
        prefix = "/accounts"

    with pytest.raises(RestlyConfigurationError) as caught:
        fr.include_view(FastAPI(), AccountView)

    message = str(caught.value)
    assert message.startswith(
        "AccountView has no schema. Set `schema` on AccountBase, which sets the "
        "model, to a Pydantic class with the fields of the resource. Or set "
        "`schema = fr.schemas.ALL_COLUMNS` there, and Restly generates"
    )
    # the view has its own response schema, so a client reads no other column
    assert "can read" not in message
    assert message.endswith("a client can write: email, hashed_password.")

    class FixedBase(api.view_base):
        model = Account
        schema = fr.schemas.ALL_COLUMNS
        response_schema = AccountPublic

    class FixedView(FixedBase):
        prefix = "/accounts"

    fr.include_view(FastAPI(), FixedView)
    assert FixedView.response_schema is AccountPublic


@pytest.mark.parametrize("base", [fr.ReactAdminView, fr.AsyncReactAdminView])
def test_a_react_admin_view_without_a_schema_fails_in_the_same_way(base):
    class Note(fr.IDMixin, SharedBase):
        text: Mapped[str]

    class NoteView(base):
        prefix = "/notes"
        model = Note

    with pytest.raises(RestlyConfigurationError, match="NoteView has no schema"):
        fr.include_view(FastAPI(), NoteView)


def test_reading_the_schema_of_a_view_without_one_gives_the_same_error():
    class Note(fr.IDMixin, SharedBase):
        text: Mapped[str]

    class NoteView(fr.AsyncRestView):
        prefix = "/notes"
        model = Note

    # an AttributeError, so hasattr gives False and inspect.getmembers works
    for name in ("schema", "response_schema", "create_schema", "update_schema"):
        with pytest.raises(AttributeError, match="NoteView has no schema"):
            getattr(NoteView, name)
        assert not hasattr(NoteView, name)
    assert inspect.getmembers(NoteView)


def test_a_view_with_every_other_schema_still_names_its_main_schema(api):
    """The main schema names the resource, such as in a 404 message."""

    class Note(fr.IDMixin, SharedBase):
        text: Mapped[str]

    class NoteSchema(fr.IDSchema):
        text: str

    class NoteView(api.view_base):
        prefix = "/notes"
        model = Note
        response_schema = NoteSchema
        create_schema = NoteSchema
        update_schema = NoteSchema

    with pytest.raises(RestlyConfigurationError) as caught:
        fr.include_view(FastAPI(), NoteView)

    # ALL_COLUMNS would show no column here, so the error does not offer it
    assert str(caught.value) == (
        "NoteView has no schema. Set `schema` to the Pydantic class that names "
        "the resource, such as the response schema of the view."
    )


def test_the_error_keeps_the_write_schemas_of_a_base_view(api, request):
    """The base view sets the schema of each role. On a subclass, ``schema``
    would replace them, and a client could then write ``role``. So the error
    names the base view, and there the write schemas stay."""

    class Account(fr.IDMixin, SharedBase):
        name: Mapped[str]
        role: Mapped[str] = mapped_column(default="member")

    class AccountPublic(fr.IDSchema):
        name: str
        role: str

    class AccountIn(fr.BaseSchema):
        name: str

    class AccountBase(api.view_base):
        model = Account
        response_schema = AccountPublic
        create_schema = AccountIn
        update_schema = AccountIn

    class AccountView(AccountBase):
        prefix = "/accounts"

    with pytest.raises(RestlyConfigurationError) as caught:
        fr.include_view(FastAPI(), AccountView)

    assert str(caught.value) == (
        "AccountView has no schema. Set `schema` on AccountBase, which sets the "
        "model, to the Pydantic class that names the resource, such as the "
        "response schema of the view."
    )

    AccountBase.schema = AccountPublic
    fr.include_view(FastAPI(), AccountView)
    assert AccountView.create_schema is AccountIn
    assert AccountView.update_schema is AccountIn


def test_all_columns_needs_a_model():
    class NoModelView(fr.AsyncRestView):
        prefix = "/things"
        schema = fr.schemas.ALL_COLUMNS

    with pytest.raises(
        ValueError,
        match="'NoModelView.model' must be specified: fr.schemas.ALL_COLUMNS",
    ):
        fr.include_view(FastAPI(), NoModelView)


def test_all_columns_shows_its_name():
    """As a marker such as ``ViewResponse`` does, so a message can show it."""
    assert repr(fr.schemas.ALL_COLUMNS) == "fastapi_restly.schemas.ALL_COLUMNS"
    assert isinstance(fr.schemas.ALL_COLUMNS, fr.views.SchemaType)


def test_all_columns_is_the_generated_schema(api):
    from fastapi_restly.schemas import ALL_COLUMNS

    assert ALL_COLUMNS is fr.schemas.ALL_COLUMNS
    assert "ALL_COLUMNS" in fr.schemas.__all__
    assert not hasattr(fr, "ALL_COLUMNS")

    class Product(fr.IDMixin, SharedBase):
        name: Mapped[str]
        price: Mapped[int]

    app = FastAPI()

    @fr.include_view(app)
    class ProductView(api.view_base):
        prefix = "/products"
        model = Product
        schema = fr.schemas.ALL_COLUMNS

    api.create_tables()
    assert ProductView.schema.__name__ == "ProductSchema"
    assert list(ProductView.schema.model_fields) == ["id", "name", "price"]
    assert list(ProductView.create_schema.model_fields) == ["name", "price"]

    client = RestlyTestClient(app)
    created = client.post("/products", json={"name": "Desk", "price": 120}).json()
    assert created == {"id": created["id"], "name": "Desk", "price": 120}
    assert client.get("/products", params={"price__gte": 100}).json()["data"] == [
        created
    ]


def test_a_base_view_can_name_all_columns_for_its_views(api):
    class Cat(fr.IDMixin, SharedBase):
        name: Mapped[str]

    class Dog(fr.IDMixin, SharedBase):
        tricks: Mapped[int]

    class DogSchema(fr.IDSchema):
        tricks: fr.ReadOnly[int]

    class InternalView(api.view_base):
        schema = fr.schemas.ALL_COLUMNS

    app = FastAPI()

    @fr.include_view(app)
    class CatView(InternalView):
        prefix = "/cats"
        model = Cat

    @fr.include_view(app)
    class DogView(InternalView):
        prefix = "/dogs"
        model = Dog
        schema = DogSchema

    assert list(CatView.schema.model_fields) == ["id", "name"]
    assert DogView.schema is DogSchema
    assert not hasattr(InternalView, "schema")


# ---------------------------------------------------------------------------
# A foreign key column of a generated schema
# ---------------------------------------------------------------------------


@dataclass
class _Library:
    Author: Any
    Book: Any
    client: RestlyTestClient
    add_authors: Callable[[], None]


@pytest.fixture
def library(api) -> _Library:
    class Author(fr.IDMixin, SharedBase):
        name: Mapped[str]
        banned: Mapped[bool] = mapped_column(default=False)

    class AuthorClauses(fr.ClauseNamespace):
        model = Author
        default_scope = fr.where_clause(Author.banned.is_(False))

    class Book(fr.IDMixin, SharedBase):
        title: Mapped[str]
        author_id: Mapped[int] = mapped_column(ForeignKey(Author.id))
        editor_id: Mapped[int | None] = mapped_column(
            ForeignKey(Author.id), default=None
        )

    app = FastAPI()

    @fr.include_view(app)
    class AuthorView(api.view_base):
        prefix = "/authors"
        model = Author
        schema = fr.schemas.ALL_COLUMNS
        scope = fr.clauses.UNSCOPED

    @fr.include_view(app)
    class BookView(api.view_base):
        prefix = "/books"
        model = Book
        schema = fr.schemas.ALL_COLUMNS

    api.create_tables()
    client = RestlyTestClient(app)

    def add_authors() -> None:
        client.post("/authors", json={"name": "Ann"}, assert_status_code=201)
        client.post(
            "/authors", json={"name": "Bob", "banned": True}, assert_status_code=201
        )

    return _Library(Author, Book, client, add_authors)


def test_a_generated_foreign_key_field_names_its_model(library):
    schema = fr.schemas.derive_schema(library.Book)

    assert _reference(schema, "author_id") is library.Author
    assert _reference(schema, "editor_id") is library.Author
    assert _reference(schema, "title") is None
    # the id stays a plain value, and a nullable column still takes None
    assert schema(id=1, title="t", author_id=3).author_id == 3
    assert schema(id=1, title="t", author_id=3, editor_id=None).editor_id is None
    with pytest.raises(ValueError):
        schema(id=1, title="t", author_id=None)


def test_a_generated_foreign_key_field_is_checked_on_create(library):
    library.add_authors()
    client = library.client

    created = client.post(
        "/books", json={"title": "First", "author_id": 1}, assert_status_code=201
    )
    assert created.json()["author_id"] == 1

    missing = client.post(
        "/books", json={"title": "Second", "author_id": 99}, assert_status_code=404
    )
    assert missing.json() == {"detail": "Id not found for author_id: 99"}
    # a row that the default scope of Author hides gives the same answer
    hidden = client.post(
        "/books", json={"title": "Third", "author_id": 2}, assert_status_code=404
    )
    assert hidden.json() == {"detail": "Id not found for author_id: 2"}
    assert client.get("/books").json()["total_count"] == 1


def test_a_generated_foreign_key_field_is_checked_on_update(library):
    library.add_authors()
    client = library.client
    client.post(
        "/books", json={"title": "First", "author_id": 1}, assert_status_code=201
    )

    hidden = client.patch("/books/1", json={"editor_id": 2}, assert_status_code=404)
    assert hidden.json() == {"detail": "Id not found for editor_id: 2"}
    client.patch("/books/1", json={"editor_id": 99}, assert_status_code=404)

    assert client.patch("/books/1", json={"editor_id": 1}).json()["editor_id"] == 1
    assert (
        client.patch("/books/1", json={"editor_id": None}).json()["editor_id"] is None
    )
    assert client.patch("/books/1", json={"title": "New"}).json()["author_id"] == 1


def test_an_update_does_not_check_a_foreign_key_that_stays_the_same(library):
    """A client that sends a whole row back can save it, also when a scope
    hides the row of its foreign key by now."""
    library.add_authors()
    client = library.client
    client.post(
        "/books", json={"title": "First", "author_id": 1}, assert_status_code=201
    )
    client.patch("/authors/1", json={"banned": True})

    book = client.get("/books/1").json()
    assert book["author_id"] == 1
    saved = client.patch("/books/1", json={**book, "title": "Second"}).json()

    assert saved == {**book, "title": "Second"}
    # an id that the row does not have yet is still checked
    client.patch("/books/1", json={"author_id": 2}, assert_status_code=404)
    client.patch("/books/1", json={"editor_id": 1}, assert_status_code=404)
    client.post("/books", json={"title": "New", "author_id": 1}, assert_status_code=404)


def test_a_react_admin_put_sends_a_hidden_foreign_key_back(api):
    class Customer(fr.IDMixin, SharedBase):
        name: Mapped[str]
        deleted: Mapped[bool] = mapped_column(default=False)

    class CustomerClauses(fr.ClauseNamespace):
        model = Customer
        default_scope = fr.where_clause(Customer.deleted.is_(False))

    class Invoice(fr.IDMixin, SharedBase):
        number: Mapped[str]
        customer_id: Mapped[int] = mapped_column(ForeignKey(Customer.id))

    app = FastAPI()
    admin_base = fr.AsyncReactAdminView if api.is_async else fr.ReactAdminView

    @fr.include_view(app)
    class CustomerView(admin_base):
        prefix = "/customers"
        model = Customer
        schema = fr.schemas.ALL_COLUMNS
        scope = fr.clauses.UNSCOPED

    @fr.include_view(app)
    class InvoiceView(admin_base):
        prefix = "/invoices"
        model = Invoice
        schema = fr.schemas.ALL_COLUMNS

    api.create_tables()
    client = RestlyTestClient(app)
    customer = client.post("/customers", json={"name": "acme"}).json()
    invoice = client.post(
        "/invoices", json={"number": "A1", "customer_id": customer["id"]}
    ).json()
    client.put(f"/customers/{customer['id']}", json={**customer, "deleted": True})

    edited = client.put(f"/invoices/{invoice['id']}", json={**invoice, "number": "A2"})

    assert edited.json() == {**invoice, "number": "A2"}


def test_a_generated_foreign_key_field_is_a_plain_value_in_openapi(library):
    spec = library.client.get("/openapi.json").json()
    properties = spec["components"]["schemas"]["BookCreate"]["properties"]

    assert properties["author_id"] == {"type": "integer", "title": "Author Id"}
    assert properties["editor_id"]["anyOf"] == [{"type": "integer"}, {"type": "null"}]


def test_a_session_rule_reaches_a_generated_foreign_key_field(api):
    """A view with ``ALL_COLUMNS`` cannot write a row into another tenant."""

    class Project(fr.IDMixin, SharedBase):
        tenant_id: Mapped[int]

    class Task(fr.IDMixin, SharedBase):
        title: Mapped[str]
        project_id: Mapped[int] = mapped_column(ForeignKey(Project.id))

    app = FastAPI()

    @fr.include_view(app)
    class ProjectView(api.view_base):
        prefix = "/projects"
        model = Project
        schema = fr.schemas.ALL_COLUMNS

    @fr.include_view(app)
    class TaskView(api.view_base):
        prefix = "/tasks"
        model = Task
        schema = fr.schemas.ALL_COLUMNS

    api.create_tables()
    client = RestlyTestClient(app)
    client.post("/projects", json={"tenant_id": 1}, assert_status_code=201)
    client.post("/projects", json={"tenant_id": 2}, assert_status_code=201)
    client.post("/tasks", json={"title": "ours", "project_id": 1})

    def only_tenant_1(state: ORMExecuteState) -> None:
        if state.is_select:
            state.statement = state.statement.options(
                with_loader_criteria(
                    Project, lambda cls: cls.tenant_id == 1, include_aliases=True
                )
            )

    event.listen(Session, "do_orm_execute", only_tenant_1)
    try:
        created = client.post(
            "/tasks", json={"title": "theirs", "project_id": 2}, assert_status_code=404
        )
        client.patch("/tasks/1", json={"project_id": 2}, assert_status_code=404)
    finally:
        event.remove(Session, "do_orm_execute", only_tenant_1)

    assert created.json() == {"detail": "Id not found for project_id: 2"}
    assert client.get("/tasks").json()["total_count"] == 1
    assert client.get("/tasks/1").json()["project_id"] == 1


def test_which_foreign_key_columns_get_the_check():
    class Country(SharedBase):
        __tablename__ = "fk_country"
        code: Mapped[str] = mapped_column(primary_key=True)
        number: Mapped[int] = mapped_column(unique=True)

    class Account(SharedBase):
        __tablename__ = "fk_account"
        id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default_factory=uuid4)

    class Pair(SharedBase):
        __tablename__ = "fk_pair"
        left: Mapped[int] = mapped_column(primary_key=True)
        right: Mapped[int] = mapped_column(primary_key=True)

    class Person(fr.IDMixin, SharedBase):
        name: Mapped[str]
        # a key of another type, and a key to the same table
        country_code: Mapped[str] = mapped_column(ForeignKey(Country.code))
        account_id: Mapped[UUID] = mapped_column(ForeignKey(Account.id))
        parent_id: Mapped[int | None] = mapped_column(
            ForeignKey("person.id"), default=None
        )
        # not the primary key of its table, and one column of a key of two
        country_number: Mapped[int] = mapped_column(ForeignKey(Country.number))
        pair_left: Mapped[int] = mapped_column(ForeignKey(Pair.left))
        # the model sets this one, so a client cannot write it
        created_by_id: Mapped[int | None] = mapped_column(
            ForeignKey("person.id"), default=None, init=False
        )

    schema = fr.schemas.derive_schema(Person)

    assert _reference(schema, "country_code") is Country
    assert _reference(schema, "account_id") is Account
    assert get_args(schema.model_fields["account_id"].annotation) == ()
    assert schema.model_fields["account_id"].annotation is UUID
    assert _reference(schema, "parent_id") is Person
    assert _reference(schema, "country_number") is None
    assert _reference(schema, "pair_left") is None
    assert _reference(schema, "created_by_id") is None


def test_a_foreign_key_to_a_table_with_subclasses_names_one_model():
    class Base(DeclarativeBase):
        pass

    class Animal(Base):
        __tablename__ = "animal"
        id: Mapped[int] = mapped_column(primary_key=True)
        kind: Mapped[str]
        __mapper_args__ = {"polymorphic_on": "kind", "polymorphic_identity": "animal"}

    class Cat(Animal):
        """In the table of Animal."""

        __mapper_args__ = {"polymorphic_identity": "cat"}

    class Dog(Animal):
        """In a table of its own, joined to the table of Animal."""

        __tablename__ = "dog"
        id: Mapped[int] = mapped_column(ForeignKey(Animal.id), primary_key=True)
        __mapper_args__ = {"polymorphic_identity": "dog"}

    class Hound(Dog):
        """Its key has another name than the key of its parent."""

        __tablename__ = "hound"
        hound_id: Mapped[int] = mapped_column(ForeignKey(Dog.id), primary_key=True)
        __mapper_args__ = {"polymorphic_identity": "hound"}

    class Visit(Base):
        __tablename__ = "visit"
        id: Mapped[int] = mapped_column(primary_key=True)
        animal_id: Mapped[int] = mapped_column(ForeignKey(Animal.id))
        dog_id: Mapped[int] = mapped_column(ForeignKey(Dog.id))

    visit = fr.schemas.derive_schema(Visit)
    assert _reference(visit, "animal_id") is Animal
    assert _reference(visit, "dog_id") is Dog
    # the key that joins a subclass to its parent is not a reference
    assert _reference(fr.schemas.derive_schema(Hound), "hound_id") is None


def test_a_foreign_key_to_a_table_without_a_model_stays_a_plain_field():
    sa.Table(
        "fk_plain_table",
        SharedBase.metadata,
        sa.Column("id", sa.Integer, primary_key=True),
    )

    class Row(fr.IDMixin, SharedBase):
        plain_id: Mapped[int] = mapped_column(ForeignKey("fk_plain_table.id"))

    schema = fr.schemas.derive_schema(Row)
    assert _reference(schema, "plain_id") is None
    assert schema.model_fields["plain_id"].annotation is int


def test_a_foreign_key_to_a_table_that_is_not_defined_yet_is_an_error():
    class Task(fr.IDMixin, SharedBase):
        project_id: Mapped[int] = mapped_column(ForeignKey("fk_later_project.id"))

    class TaskView(fr.AsyncRestView):
        prefix = "/tasks"
        model = Task
        schema = fr.schemas.ALL_COLUMNS

    with pytest.raises(RestlyConfigurationError) as caught:
        fr.include_view(FastAPI(), TaskView)

    message = str(caught.value)
    assert message.startswith("Cannot generate a schema for Task:")
    assert "Task.project_id names the table 'fk_later_project'" in message
    assert "Import that model first: before the view registers" in message


def test_a_relationship_next_to_a_generated_foreign_key_still_loads(api):
    class Owner(fr.IDMixin, SharedBase):
        name: Mapped[str]

    class Pet(fr.IDMixin, SharedBase):
        name: Mapped[str]
        owner_id: Mapped[int] = mapped_column(ForeignKey(Owner.id))
        owner: Mapped[Owner] = relationship(init=False)

    schema = fr.schemas.derive_schema(Pet)

    assert list(schema.model_fields) == ["id", "name", "owner_id"]
    assert isinstance(_ref_exists_marker(schema.model_fields["owner_id"]), RefExists)
