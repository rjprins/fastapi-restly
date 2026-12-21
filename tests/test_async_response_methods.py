"""``to_single_response`` and ``to_list_response`` are ``async def`` on an
async view, and plain ``def`` on a sync view.

An override on an async view can await, for example to read from the
database. Restly awaits it on every route: the CRUD routes, a custom route
that returns a row or a ``ListResult``, and the list of a react-admin view.
``test_method_kinds.py`` checks that an override has the right kind.
"""

import asyncio
from collections.abc import Iterable
from typing import Any

import pytest
from fastapi import FastAPI
from sqlalchemy import func, select
from sqlalchemy.orm import Mapped

import fastapi_restly as fr
from fastapi_restly.exc import RestlyConfigurationError
from fastapi_restly.views import ViewListResponse, ViewResponse

from ._models import SharedBase
from .conftest import create_tables


def _note_model():
    class Note(fr.IDMixin, SharedBase):
        text: Mapped[str]

    class NoteSchema(fr.IDSchema):
        text: str
        total: fr.ReadOnly[int] = 0

    return Note, NoteSchema


def test_an_override_that_awaits_runs_on_every_route(client):
    Note, NoteSchema = _note_model()

    @fr.include_view(client.app)
    class NoteView(fr.AsyncRestView):
        prefix = "/notes"
        model = Note
        schema = NoteSchema

        async def to_single_response(self, obj):
            response = await super().to_single_response(obj)
            total = await self.session.scalar(select(func.count()).select_from(Note))
            return response.model_copy(update={"total": total})

        async def to_list_response(self, list_result):
            page = await super().to_list_response(list_result)
            return page.model_copy(update={"data": page.data[::-1]})

        @fr.get("/first")
        async def first(self) -> ViewResponse:
            return await self.get_one(1)

        @fr.get("/all")
        async def all(self, list_params: Any) -> ViewListResponse:
            return await self.handle_get_many(list_params)

        @fr.get("/called/{id}")
        async def called(self, id: int) -> ViewResponse:
            return await self.to_single_response(await self.get_one(id))

    create_tables()

    assert client.post("/notes/", json={"text": "a"}).json()["total"] == 1
    assert client.post("/notes/", json={"text": "b"}).json()["total"] == 2
    assert client.get("/notes/1").json() == {"id": 1, "text": "a", "total": 2}
    assert client.patch("/notes/2", json={"text": "c"}).json()["total"] == 2
    listed = client.get("/notes/").json()["data"]
    assert [(n["text"], n["total"]) for n in listed] == [("c", 2), ("a", 2)]
    assert client.get("/notes/first").json()["total"] == 2
    assert [n["text"] for n in client.get("/notes/all").json()["data"]] == ["c", "a"]
    assert client.get("/notes/called/2").json()["total"] == 2


def test_the_list_of_an_async_react_admin_view_awaits_the_override(client):
    Note, NoteSchema = _note_model()

    @fr.include_view(client.app)
    class NoteView(fr.AsyncReactAdminView):
        prefix = "/notes"
        model = Note
        schema = NoteSchema

        async def to_single_response(self, obj):
            response = await super().to_single_response(obj)
            total = await self.session.scalar(select(func.count()).select_from(Note))
            return response.model_copy(update={"total": total})

    create_tables()
    client.post("/notes/", json={"text": "a"})
    client.post("/notes/", json={"text": "b"})

    response = client.get("/notes/")

    assert [n["total"] for n in response.json()] == [2, 2]
    assert response.headers["Content-Range"] == "items 0-1/2"


def test_a_sync_route_on_an_async_view_gets_the_response_step(client):
    Note, NoteSchema = _note_model()

    @fr.include_view(client.app)
    class NoteView(fr.AsyncRestView):
        prefix = "/notes"
        model = Note
        schema = NoteSchema

        async def to_single_response(self, obj):
            response = await super().to_single_response(obj)
            return response.model_copy(update={"total": 7})

        @fr.get("/plain/{id}")
        def plain(self, id: int) -> ViewResponse:
            note = Note(text="built")
            note.id = id
            return note

    create_tables()

    assert client.get("/notes/plain/3").json() == {"id": 3, "text": "built", "total": 7}


def test_a_sync_route_on_an_async_view_runs_in_a_thread(client):
    """As FastAPI runs a plain ``def`` route, so it does not block the event
    loop: no loop runs in its thread."""
    Note, NoteSchema = _note_model()

    @fr.include_view(client.app)
    class NoteView(fr.AsyncRestView):
        prefix = "/notes"
        model = Note
        schema = NoteSchema

        @fr.get("/plain")
        def plain(self) -> ViewResponse:
            with pytest.raises(RuntimeError, match="no running event loop"):
                asyncio.get_running_loop()
            note = Note(text="a")
            note.id = 1
            return note

    assert client.get("/notes/plain").json()["text"] == "a"


def test_a_view_that_subclasses_base_rest_view_has_the_sync_methods(client):
    Note, NoteSchema = _note_model()

    @fr.include_view(client.app)
    class NoteView(fr.views.BaseRestView):
        prefix = "/notes"
        model = Note
        schema = NoteSchema

        def _note(self):
            note = Note(text="a")
            note.id = 1
            return note

        @fr.get("/one")
        async def one(self) -> ViewResponse:
            return self._note()

        @fr.get("/called")
        def called(self) -> ViewResponse:
            return self.to_single_response(self._note())

        @fr.get("/list")
        def list_route(self) -> ViewListResponse:
            return fr.views.ListResult([self._note()], 1, None)

    note = {"id": 1, "text": "a", "total": 0}
    assert client.get("/notes/one").json() == note
    assert client.get("/notes/called").json() == note
    assert client.get("/notes/list").json()["data"] == [note]


@pytest.mark.parametrize("base", [fr.RestView, fr.AsyncRestView])
@pytest.mark.parametrize("declared", ["annotation", "response_model"])
def test_a_route_that_yields_rows_cannot_declare_one_response(base, declared):
    """FastAPI does not filter the items of such a route, so a ``WriteOnly``
    column would go out."""
    Note, NoteSchema = _note_model()
    in_decorator = declared == "response_model"

    class NoteView(base):
        prefix = "/notes"
        model = Note
        schema = NoteSchema

        @fr.get("/all", **({"response_model": ViewResponse} if in_decorator else {}))
        def all(self) -> Iterable[Any] if in_decorator else list[ViewResponse]:
            yield Note(text="a")

    with pytest.raises(
        RestlyConfigurationError, match=r"NoteView\.all yields its rows"
    ) as raised:
        fr.include_view(FastAPI(), NoteView)
    # the text names response_model only for a route that sets it
    assert ("remove response_model" in str(raised.value)) == in_decorator
