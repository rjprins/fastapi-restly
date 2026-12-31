"""A row that another request changed or deleted in the meantime is a 409.

SQLAlchemy raises ``StaleDataError`` at the flush when an UPDATE or a DELETE
does not find its row. That happens when the row is gone, and with a
``version_id_col`` also when it changed. The write blocks turn this error into
``fr.exc.Conflict`` by the same rules as an ``IntegrityError``; see
``tests/test_integrity_conflict.py``.
"""

import pytest
import sqlalchemy
from fastapi import FastAPI
from sqlalchemy import FetchedValue
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column
from sqlalchemy.orm.exc import StaleDataError

import fastapi_restly as fr
from fastapi_restly.testing import RestlyTestClient

from ._models import SharedBase
from .conftest import create_tables

DETAIL = "The row was changed or deleted by another request"


def _note_model(versioned: bool = True):
    class Note(fr.IDMixin, SharedBase):
        text: Mapped[str]
        version: Mapped[int] = mapped_column(init=False)

        if versioned:
            __mapper_args__ = {"version_id_col": version.column}
        else:
            version = mapped_column(sqlalchemy.Integer, init=False, server_default="1")

    class NoteSchema(fr.IDSchema):
        text: str
        version: fr.ReadOnly[int]

    return Note, NoteSchema


def _other_request(statement: str):
    """What another request does after this one loaded the row."""
    return sqlalchemy.text(statement)


BUMP = "UPDATE note SET version = version + 1"
GONE = "DELETE FROM note"


@pytest.mark.parametrize(
    ("versioned", "other"),
    [(True, BUMP), (True, GONE), (False, GONE)],
    ids=["changed", "deleted", "deleted-without-a-version"],
)
def test_a_stale_update_is_409(client, versioned, other):
    Note, NoteSchema = _note_model(versioned)

    @fr.include_view(client.app)
    class NoteView(fr.AsyncRestView):
        prefix = "/notes"
        model = Note
        schema = NoteSchema

        async def update(self, obj, data):
            await self.session.execute(_other_request(other))
            return await super().update(obj, data)

    create_tables()
    note = client.post("/notes", json={"text": "a"}).json()
    response = client.patch(
        f"/notes/{note['id']}", json={"text": "b"}, assert_status_code=409
    )
    assert response.json() == {"detail": DETAIL}
    # the change of this request, and here also the other one, is rolled back
    assert client.get(f"/notes/{note['id']}").json()["text"] == "a"


def test_a_stale_delete_is_409(client):
    Note, NoteSchema = _note_model()

    @fr.include_view(client.app)
    class NoteView(fr.AsyncRestView):
        prefix = "/notes"
        model = Note
        schema = NoteSchema

        async def delete(self, obj):
            await self.session.execute(_other_request(BUMP))
            await super().delete(obj)

    create_tables()
    note = client.post("/notes", json={"text": "a"}).json()
    client.delete(f"/notes/{note['id']}", assert_status_code=409)
    client.get(f"/notes/{note['id']}")


def test_sync_stale_writes_are_409(sync_db):
    engine, _ = sync_db
    Note, NoteSchema = _note_model()
    app = FastAPI()

    @fr.include_view(app)
    class NoteView(fr.RestView):
        prefix = "/notes"
        model = Note
        schema = NoteSchema

        def update(self, obj, data):
            self.session.execute(_other_request(BUMP))
            return super().update(obj, data)

        class Action(fr.Action):
            SHOUT = "shout"

        @fr.post("/{id}/shout", status_code=200)
        def shout(self, id: int):
            note = self.get_one(id)
            with self.write_action("shout", obj=note):
                self.session.execute(_other_request(BUMP))
                note.text = note.text.upper()
            return note

    SharedBase.metadata.create_all(engine)
    client = RestlyTestClient(app)
    note = client.post("/notes", json={"text": "a"}).json()
    client.patch(f"/notes/{note['id']}", json={"text": "b"}, assert_status_code=409)
    client.post(f"/notes/{note['id']}/shout", assert_status_code=409)


def test_the_conflict_names_its_cause(client):
    Note, NoteSchema = _note_model()
    causes = []

    @fr.include_view(client.app)
    class NoteView(fr.AsyncRestView):
        prefix = "/notes"
        model = Note
        schema = NoteSchema

        class Action(fr.Action):
            SHOUT = "shout"

        @fr.post("/{id}/shout", status_code=200)
        async def shout(self, id: int):
            note = await self.get_one(id)
            try:
                async with self.write_action("shout", obj=note):
                    await self.session.execute(_other_request(BUMP))
                    note.text = "A"
            except fr.exc.Conflict as exc:
                causes.append(exc.__cause__)
                raise

    create_tables()
    note = client.post("/notes", json={"text": "a"}).json()
    client.post(f"/notes/{note['id']}/shout", assert_status_code=409)
    assert isinstance(causes[0], StaleDataError)


def test_a_stale_row_inside_a_shared_block_raises_the_raw_error(client):
    """So a bulk route can catch the error of one row."""
    Note, NoteSchema = _note_model()
    caught = []

    @fr.include_view(client.app)
    class NoteView(fr.AsyncRestView):
        prefix = "/notes"
        model = Note
        schema = NoteSchema

        class Action(fr.Action):
            SHOUT = "shout"

        @fr.post("/shout", status_code=200)
        async def shout(self, id: int):
            async with self.shared_write_action_commit():
                note = await self.get_one(id)
                try:
                    async with self.session.begin_nested():
                        async with self.write_action("shout", obj=note):
                            await self.session.execute(_other_request(BUMP))
                            note.text = "A"
                except StaleDataError as exc:
                    caught.append(exc)

    create_tables()
    note = client.post("/notes", json={"text": "a"}).json()
    client.post(f"/notes/shout?id={note['id']}")
    assert len(caught) == 1


def test_a_stale_error_from_an_after_hook_stays_raw(client):
    """The write is saved by then, so a 409 would be wrong."""
    Note, NoteSchema = _note_model()

    @fr.include_view(client.app)
    class NoteView(fr.AsyncRestView):
        prefix = "/notes"
        model = Note
        schema = NoteSchema

        async def after_action_commit(self, action, new, old=None):
            raise StaleDataError("from the hook")

    create_tables()
    with pytest.raises(StaleDataError):
        client.post("/notes", json={"text": "a"})


@pytest.mark.parametrize("counted_by", ["sqlalchemy", "database", None])
def test_all_columns_marks_the_counted_version_read_only(counted_by):
    """A value from a client would set the version back. With
    ``version_id_generator=False``, the application sets it, or a trigger of the
    database when the column says so."""
    counted = counted_by is not None
    by_database = (
        {"server_onupdate": FetchedValue()} if counted_by == "database" else {}
    )

    class Base(DeclarativeBase):
        pass

    class Page(Base):
        __tablename__ = "page"
        id: Mapped[int] = mapped_column(primary_key=True)
        version: Mapped[int] = mapped_column(server_default="1", **by_database)

        __mapper_args__ = {
            "version_id_col": version,
            **({} if counted_by == "sqlalchemy" else {"version_id_generator": False}),
        }

    schema = fr.schemas.derive_schema(Page)
    create = fr.schemas.derive_create_schema(schema, Page)
    update = fr.schemas.derive_update_schema(schema, Page)
    assert "version" in schema.model_fields
    assert ("version" in create.model_fields) is not counted
    assert ("version" in update.model_fields) is not counted


def test_all_columns_creates_a_row_with_a_version(client):
    class Page(fr.IDMixin, SharedBase):
        text: Mapped[str]
        version: Mapped[int] = mapped_column(init=False)

        __mapper_args__ = {"version_id_col": version}

    @fr.include_view(client.app)
    class PageView(fr.AsyncRestView):
        prefix = "/pages"
        model = Page
        schema = fr.schemas.ALL_COLUMNS

    create_tables()
    page = client.post("/pages", json={"text": "a", "version": 7}).json()
    assert page["version"] == 1
    body = {"text": "b", "version": 0}
    assert client.patch(f"/pages/{page['id']}", json=body).json()["version"] == 2
