"""A create and an update keep the row inside the scope of the handler.

``handle_create`` and ``handle_update`` read the saved row back through the
scope, after the save and before ``before_action_commit``. A row that the
scope hides ends the action with 403, and the write is undone.

These tests pin: the refusal of a create and of an update, with no row
written and no hook called; the scopes that count (the scope of the view, the
default scope of the model, a rule of the session) and ``UNSCOPED``; no
check on a delete and on a ``write_action``; a shared commit and a view
without a savepoint; and ``scope=`` on the three write handlers.
"""

from collections.abc import Callable, Iterator
from dataclasses import dataclass
from typing import Annotated, Any

import pytest
from fastapi import FastAPI, Header
from sqlalchemy import ForeignKey, event
from sqlalchemy.orm import (
    Mapped,
    ORMExecuteState,
    Session,
    mapped_column,
    relationship,
    with_loader_criteria,
)

import fastapi_restly as fr
from fastapi_restly.testing import RestlyTestClient
from fastapi_restly.views import IDType, ViewCreate, ViewResponse, ViewUpdate

from ._models import SharedBase
from .conftest import create_tables

ANN = {"x-user": "1"}
BEN = {"x-user": "2"}


class Current(fr.ContextNamespace):
    user_id: fr.ContextParam[int]


def user_from_header(x_user: Annotated[int, Header()]) -> int:
    return x_user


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


def _hooks(api: _Api, calls: list[tuple[str, str]]) -> type:
    """A mixin that records each hook that runs."""
    if api.is_async:

        class AsyncHooks:
            async def before_action_commit(self, action, new, old=None):
                calls.append(("before", str(action)))

            async def after_action_commit(self, action, new, old=None):
                calls.append(("after", str(action)))

        return AsyncHooks

    class SyncHooks:
        def before_action_commit(self, action, new, old=None):
            calls.append(("before", str(action)))

        def after_action_commit(self, action, new, old=None):
            calls.append(("after", str(action)))

    return SyncHooks


@dataclass
class _Documents:
    client: RestlyTestClient
    hooks: list[tuple[str, str]]

    def all(self) -> list[dict[str, Any]]:
        return self.client.get("/all-documents", params={"sort": "id"}).json()["data"]


@pytest.fixture
def documents(api: _Api) -> _Documents:
    """Each user reads and writes only their own documents."""

    class Document(fr.IDMixin, SharedBase):
        title: Mapped[str]
        owner_id: Mapped[int]

    class DocumentSchema(fr.IDSchema):
        title: str
        owner_id: int

    hooks: list[tuple[str, str]] = []
    app = FastAPI()

    @fr.include_view(app)
    class DocumentView(_hooks(api, hooks), api.view_base):  # type: ignore[misc]
        prefix = "/documents"
        model = Document
        schema = DocumentSchema
        scope = fr.where_clause(Document.owner_id == Current.user_id)
        dependencies = [Current.depends(user_id=user_from_header)]

    @fr.include_view(app)
    class AllDocumentsView(api.view_base):
        prefix = "/all-documents"
        model = Document
        schema = DocumentSchema

    api.create_tables()
    return _Documents(RestlyTestClient(app), hooks)


# ---------------------------------------------------------------------------
# The refusal
# ---------------------------------------------------------------------------


def test_a_create_outside_the_scope_is_refused(documents):
    client = documents.client

    refused = client.post(
        "/documents",
        json={"title": "for Ben", "owner_id": 2},
        headers=ANN,
        assert_status_code=403,
    )

    assert refused.json() == {
        "detail": "This request would save a Document that you cannot read on this route."
    }
    assert documents.all() == []
    assert documents.hooks == []

    created = client.post(
        "/documents", json={"title": "mine", "owner_id": 1}, headers=ANN
    ).json()
    assert created["owner_id"] == 1
    assert documents.hooks == [("before", "create"), ("after", "create")]


def test_an_update_out_of_the_scope_is_refused(documents):
    client = documents.client
    client.post("/documents", json={"title": "mine", "owner_id": 1}, headers=ANN)
    documents.hooks.clear()

    refused = client.patch(
        "/documents/1",
        json={"title": "yours now", "owner_id": 2},
        headers=ANN,
        assert_status_code=403,
    )

    assert refused.json() == {
        "detail": "This request would save a Document that you cannot read on this route."
    }
    assert documents.all() == [{"id": 1, "title": "mine", "owner_id": 1}]
    assert documents.hooks == []
    # the next write of the same caller works
    renamed = client.patch("/documents/1", json={"title": "new"}, headers=ANN).json()
    assert renamed == {"id": 1, "title": "new", "owner_id": 1}
    assert documents.hooks == [("before", "update"), ("after", "update")]


def test_a_refused_create_inside_a_shared_commit_undoes_the_whole_block(api):
    class Note(fr.IDMixin, SharedBase):
        text: Mapped[str]
        owner_id: Mapped[int]

    class NoteSchema(fr.IDSchema):
        text: str
        owner_id: int

    app = FastAPI()

    class NoteBase(api.view_base):
        prefix = "/notes"
        model = Note
        schema = NoteSchema
        scope = fr.where_clause(Note.owner_id == Current.user_id)
        dependencies = [Current.depends(user_id=user_from_header)]

    if api.is_async:

        @fr.include_view(app)
        class AsyncNoteView(NoteBase):
            @fr.post("/pair", status_code=201)
            async def pair(self, first: ViewCreate, second: ViewCreate) -> None:
                async with self.shared_write_action_commit():
                    await self.handle_create(first)
                    await self.handle_create(second)

    else:

        @fr.include_view(app)
        class SyncNoteView(NoteBase):
            @fr.post("/pair", status_code=201)
            def pair(self, first: ViewCreate, second: ViewCreate) -> None:
                with self.shared_write_action_commit():
                    self.handle_create(first)
                    self.handle_create(second)

    @fr.include_view(app)
    class AllNotesView(api.view_base):
        prefix = "/all-notes"
        model = Note
        schema = NoteSchema

    api.create_tables()
    client = RestlyTestClient(app)
    mine = {"text": "mine", "owner_id": 1}

    client.post(
        "/notes/pair",
        json={"first": mine, "second": {"text": "for Ben", "owner_id": 2}},
        headers=ANN,
        assert_status_code=403,
    )
    assert client.get("/all-notes").json()["total_count"] == 0

    client.post("/notes/pair", json={"first": mine, "second": mine}, headers=ANN)
    assert client.get("/all-notes").json()["total_count"] == 2


def test_a_refused_write_on_a_view_without_a_savepoint_rolls_back(api):
    class Entry(fr.IDMixin, SharedBase):
        text: Mapped[str]
        owner_id: Mapped[int]

    class EntrySchema(fr.IDSchema):
        text: str
        owner_id: int

    app = FastAPI()

    @fr.include_view(app)
    class EntryView(api.view_base):
        prefix = "/entries"
        model = Entry
        schema = EntrySchema
        scope = fr.where_clause(Entry.owner_id == Current.user_id)
        dependencies = [Current.depends(user_id=user_from_header)]
        atomic_write_actions = False

    @fr.include_view(app)
    class AllEntriesView(api.view_base):
        prefix = "/all-entries"
        model = Entry
        schema = EntrySchema

    api.create_tables()
    client = RestlyTestClient(app)
    client.post("/entries", json={"text": "mine", "owner_id": 1}, headers=ANN)

    client.post(
        "/entries",
        json={"text": "for Ben", "owner_id": 2},
        headers=ANN,
        assert_status_code=403,
    )
    client.patch(
        "/entries/1", json={"owner_id": 2}, headers=ANN, assert_status_code=403
    )

    assert client.get("/all-entries").json()["data"] == [
        {"id": 1, "text": "mine", "owner_id": 1}
    ]


# ---------------------------------------------------------------------------
# Which scope counts
# ---------------------------------------------------------------------------


def test_the_default_scope_of_the_model_counts_and_unscoped_reads_past_it(api):
    class Page(fr.IDMixin, SharedBase):
        title: Mapped[str]
        draft: Mapped[bool] = mapped_column(default=False)

    class PageClauses(fr.ClauseNamespace):
        model = Page
        default_scope = fr.where_clause(Page.draft.is_(False))

    class PageSchema(fr.IDSchema):
        title: str
        draft: bool = False

    app = FastAPI()

    @fr.include_view(app)
    class PageView(api.view_base):
        prefix = "/pages"
        model = Page
        schema = PageSchema

    @fr.include_view(app)
    class EditorView(api.view_base):
        prefix = "/editor-pages"
        model = Page
        schema = PageSchema
        scope = fr.clauses.UNSCOPED

    api.create_tables()
    client = RestlyTestClient(app)

    client.post("/pages", json={"title": "a", "draft": True}, assert_status_code=403)
    client.post("/pages", json={"title": "b"})
    client.patch("/pages/1", json={"draft": True}, assert_status_code=403)

    draft = client.post("/editor-pages", json={"title": "c", "draft": True}).json()
    assert draft["draft"] is True
    assert client.patch("/editor-pages/1", json={"draft": True}).json()["draft"] is True
    assert client.get("/pages").json()["total_count"] == 0
    assert client.get("/editor-pages").json()["total_count"] == 2


def test_a_rule_of_the_session_counts_on_a_view_without_a_scope(api):
    """A task reaches its tenant through its project. The schema does not
    check ``project_id``, so only the read after the save sees the move."""

    class Project(fr.IDMixin, SharedBase):
        tenant_id: Mapped[int]

    class Task(fr.IDMixin, SharedBase):
        title: Mapped[str]
        project_id: Mapped[int] = mapped_column(ForeignKey(Project.id))
        project: Mapped[Project] = relationship(init=False)

    class ProjectSchema(fr.IDSchema):
        tenant_id: int

    class TaskSchema(fr.IDSchema):
        title: str
        project_id: int

    app = FastAPI()

    @fr.include_view(app)
    class ProjectView(api.view_base):
        prefix = "/projects"
        model = Project
        schema = ProjectSchema

    @fr.include_view(app)
    class TaskView(api.view_base):
        prefix = "/tasks"
        model = Task
        schema = TaskSchema

    api.create_tables()
    client = RestlyTestClient(app)
    client.post("/projects", json={"tenant_id": 1})
    client.post("/projects", json={"tenant_id": 2})
    client.post("/tasks", json={"title": "ours", "project_id": 1})

    def only_tenant_1(state: ORMExecuteState) -> None:
        if state.is_select and not state.is_column_load:
            state.statement = state.statement.options(
                with_loader_criteria(
                    Project, lambda cls: cls.tenant_id == 1, include_aliases=True
                ),
                with_loader_criteria(
                    Task,
                    lambda cls: cls.project.has(Project.tenant_id == 1),
                    include_aliases=True,
                ),
            )

    event.listen(Session, "do_orm_execute", only_tenant_1)
    try:
        client.post(
            "/tasks", json={"title": "theirs", "project_id": 2}, assert_status_code=403
        )
        client.patch("/tasks/1", json={"project_id": 2}, assert_status_code=403)
        kept = client.patch("/tasks/1", json={"title": "still ours"}).json()
    finally:
        event.remove(Session, "do_orm_execute", only_tenant_1)

    assert kept == {"id": 1, "title": "still ours", "project_id": 1}
    assert client.get("/tasks").json()["data"] == [kept]


def test_a_composite_key_is_read_back_by_both_columns(api):
    class Seat(SharedBase):
        row: Mapped[int] = mapped_column(primary_key=True)
        number: Mapped[int] = mapped_column(primary_key=True)
        owner_id: Mapped[int]

    class SeatSchema(fr.BaseSchema):
        row: int
        number: int
        owner_id: int

    app = FastAPI()

    @fr.include_view(app)
    class SeatView(api.view_base):
        prefix = "/seats"
        model = Seat
        schema = SeatSchema
        scope = fr.where_clause(Seat.owner_id == Current.user_id)
        dependencies = [Current.depends(user_id=user_from_header)]
        get_one_endpoint = None
        update_endpoint = None
        delete_endpoint = None

    api.create_tables()
    client = RestlyTestClient(app)

    client.post("/seats", json={"row": 1, "number": 1, "owner_id": 1}, headers=ANN)
    client.post("/seats", json={"row": 1, "number": 2, "owner_id": 1}, headers=ANN)
    client.post(
        "/seats",
        json={"row": 2, "number": 1, "owner_id": 2},
        headers=ANN,
        assert_status_code=403,
    )

    assert client.get("/seats", headers=ANN).json()["total_count"] == 2
    assert client.get("/seats", headers=BEN).json()["total_count"] == 0


# ---------------------------------------------------------------------------
# No check on a delete and on a write_action
# ---------------------------------------------------------------------------


def test_a_delete_and_a_write_action_may_move_the_row_out_of_the_scope(api):
    class Card(fr.IDMixin, SharedBase):
        title: Mapped[str]
        archived: Mapped[bool] = mapped_column(default=False)
        deleted: Mapped[bool] = mapped_column(default=False)

    class CardSchema(fr.IDSchema):
        title: str
        archived: fr.ReadOnly[bool] = False
        deleted: fr.ReadOnly[bool] = False

    app = FastAPI()

    class CardBase(api.view_base):
        prefix = "/cards"
        model = Card
        schema = CardSchema
        scope = fr.where_clause(Card.archived.is_(False) & Card.deleted.is_(False))

        class Action(fr.Action):
            ARCHIVE = "archive"

    if api.is_async:

        @fr.include_view(app)
        class AsyncCardView(CardBase):
            async def delete(self, obj):
                obj.deleted = True

            @fr.post("/{id}/archive", status_code=200)
            async def archive(self, id: IDType) -> ViewResponse:
                card = await self.get_one(id)
                async with self.write_action(self.Action.ARCHIVE, obj=card):
                    card.archived = True
                return card

    else:

        @fr.include_view(app)
        class SyncCardView(CardBase):
            def delete(self, obj):
                obj.deleted = True

            @fr.post("/{id}/archive", status_code=200)
            def archive(self, id: IDType) -> ViewResponse:
                card = self.get_one(id)
                with self.write_action(self.Action.ARCHIVE, obj=card):
                    card.archived = True
                return card

    @fr.include_view(app)
    class AllCardsView(api.view_base):
        prefix = "/all-cards"
        model = Card
        schema = CardSchema

    api.create_tables()
    client = RestlyTestClient(app)
    client.post("/cards", json={"title": "one"})
    client.post("/cards", json={"title": "two"})

    client.delete("/cards/1", assert_status_code=204)
    archived = client.post("/cards/2/archive").json()

    assert archived == {"id": 2, "title": "two", "archived": True, "deleted": False}
    assert client.get("/cards").json()["total_count"] == 0
    rows = client.get("/all-cards", params={"sort": "id"}).json()["data"]
    assert [(row["deleted"], row["archived"]) for row in rows] == [
        (True, False),
        (False, True),
    ]


# ---------------------------------------------------------------------------
# scope= on the write handlers
# ---------------------------------------------------------------------------


@dataclass
class _Items:
    client: RestlyTestClient

    def all(self) -> list[dict[str, Any]]:
        return self.client.get("/all-items", params={"sort": "id"}).json()["data"]


@pytest.fixture
def items(api: _Api) -> _Items:
    """A view that shows a user their own items that are not archived. Its
    routes pass a scope of their own to the write handlers."""

    class Item(fr.IDMixin, SharedBase):
        name: Mapped[str]
        owner_id: Mapped[int]
        archived: Mapped[bool] = mapped_column(default=False)

    class ItemClauses(fr.ClauseNamespace):
        model = Item

        mine = fr.where_clause(Item.owner_id == Current.user_id)
        is_archived = fr.where_clause(Item.archived.is_(True))
        default_scope = fr.all_of(mine, fr.none_of(is_archived))
        trashed = fr.all_of(mine, is_archived)

    class ItemSchema(fr.IDSchema):
        name: str
        owner_id: int
        archived: bool = False

    app = FastAPI()

    class ItemBase(api.view_base):
        prefix = "/items"
        model = Item
        schema = ItemSchema
        dependencies = [Current.depends(user_id=user_from_header)]

    if api.is_async:

        @fr.include_view(app)
        class AsyncItemView(ItemBase):
            @fr.patch("/{id}")
            async def update_endpoint(
                self, id: IDType, data: ViewUpdate
            ) -> ViewResponse:
                return await self.handle_update(id, data, scope=ItemClauses.mine)

            @fr.post("/imports", status_code=201)
            async def import_item(self, data: ViewCreate) -> ViewResponse:
                return await self.handle_create(data, scope=fr.clauses.UNSCOPED)

            @fr.delete("/trash/{id}", status_code=204)
            async def purge(self, id: IDType) -> None:
                await self.handle_delete(id, scope=ItemClauses.trashed)

    else:

        @fr.include_view(app)
        class SyncItemView(ItemBase):
            @fr.patch("/{id}")
            def update_endpoint(self, id: IDType, data: ViewUpdate) -> ViewResponse:
                return self.handle_update(id, data, scope=ItemClauses.mine)

            @fr.post("/imports", status_code=201)
            def import_item(self, data: ViewCreate) -> ViewResponse:
                return self.handle_create(data, scope=fr.clauses.UNSCOPED)

            @fr.delete("/trash/{id}", status_code=204)
            def purge(self, id: IDType) -> None:
                self.handle_delete(id, scope=ItemClauses.trashed)

    @fr.include_view(app)
    class AllItemsView(api.view_base):
        prefix = "/all-items"
        model = Item
        schema = ItemSchema
        scope = fr.clauses.UNSCOPED

    api.create_tables()
    return _Items(RestlyTestClient(app))


def test_handle_update_reads_and_checks_through_its_own_scope(items):
    client = items.client
    client.post("/items", json={"name": "desk", "owner_id": 1}, headers=ANN)

    # the scope of the call shows archived rows, so the PATCH may archive
    archived = client.patch("/items/1", json={"archived": True}, headers=ANN).json()
    assert archived["archived"] is True
    client.get("/items/1", headers=ANN, assert_status_code=404)
    # and it loads an archived row, which the scope of the view hides
    renamed = client.patch("/items/1", json={"name": "old desk"}, headers=ANN).json()
    assert renamed["name"] == "old desk"

    # the scope of the call still holds: before the change, and after it
    client.patch("/items/1", json={"name": "x"}, headers=BEN, assert_status_code=404)
    client.patch("/items/1", json={"owner_id": 2}, headers=ANN, assert_status_code=403)
    assert items.all() == [
        {"id": 1, "name": "old desk", "owner_id": 1, "archived": True}
    ]


def test_handle_create_checks_through_its_own_scope(items):
    client = items.client
    hidden = {"name": "import", "owner_id": 2, "archived": True}

    client.post("/items", json=hidden, headers=ANN, assert_status_code=403)
    created = client.post("/items/imports", json=hidden, headers=ANN).json()

    assert created == {"id": created["id"], **hidden}
    assert items.all() == [created]


def test_handle_delete_loads_through_its_own_scope(items):
    client = items.client
    client.post("/items", json={"name": "desk", "owner_id": 1}, headers=ANN)
    client.post("/items", json={"name": "lamp", "owner_id": 1}, headers=ANN)
    client.patch("/items/1", json={"archived": True}, headers=ANN)

    # only a row in the trash of the caller
    client.delete("/items/trash/2", headers=ANN, assert_status_code=404)
    client.delete("/items/trash/1", headers=BEN, assert_status_code=404)
    client.delete("/items/trash/1", headers=ANN, assert_status_code=204)

    assert [item["name"] for item in items.all()] == ["lamp"]


def test_a_scope_for_writes_that_is_narrower_than_the_scope_for_reads(api):
    """A group reads a cookbook, and only its household changes it."""

    class Cookbook(fr.IDMixin, SharedBase):
        name: Mapped[str]
        group_id: Mapped[int]
        household_id: Mapped[int]

    class CookbookClauses(fr.ClauseNamespace):
        model = Cookbook

        default_scope = fr.where_clause(Cookbook.group_id == 1)
        own_household = fr.all_of(
            default_scope, fr.where_clause(Cookbook.household_id == Current.user_id)
        )

    class CookbookSchema(fr.IDSchema):
        name: str
        group_id: int
        household_id: int

    app = FastAPI()

    class CookbookBase(api.view_base):
        prefix = "/cookbooks"
        model = Cookbook
        schema = CookbookSchema
        dependencies = [Current.depends(user_id=user_from_header)]

    if api.is_async:

        @fr.include_view(app)
        class AsyncCookbookView(CookbookBase):
            @fr.patch("/{id}")
            async def update_endpoint(
                self, id: IDType, data: ViewUpdate
            ) -> ViewResponse:
                return await self.handle_update(
                    id, data, scope=CookbookClauses.own_household
                )

    else:

        @fr.include_view(app)
        class SyncCookbookView(CookbookBase):
            @fr.patch("/{id}")
            def update_endpoint(self, id: IDType, data: ViewUpdate) -> ViewResponse:
                return self.handle_update(id, data, scope=CookbookClauses.own_household)

    api.create_tables()
    client = RestlyTestClient(app)
    book = {"name": "soups", "group_id": 1, "household_id": 1}
    client.post("/cookbooks", json=book, headers=ANN)

    # both households read the cookbook
    assert client.get("/cookbooks/1", headers=BEN).json()["name"] == "soups"
    # only its own household changes it, and cannot give it away
    client.patch(
        "/cookbooks/1", json={"name": "x"}, headers=BEN, assert_status_code=404
    )
    client.patch(
        "/cookbooks/1", json={"household_id": 2}, headers=ANN, assert_status_code=403
    )
    renamed = client.patch("/cookbooks/1", json={"name": "stews"}, headers=ANN).json()
    assert renamed == {"id": 1, **book, "name": "stews"}
