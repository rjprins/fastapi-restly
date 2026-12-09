"""``to_single_response`` and ``to_list_response`` are ``async def`` on an
async view, and plain ``def`` on a sync view.

An override on an async view can await, for example to read from the
database. Restly awaits it on every route: the CRUD routes, a custom route
that returns a row or a ``ListResult``, and the list of a react-admin view.
"""

from typing import Any

import pytest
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


def test_a_route_without_await_gets_an_error_that_names_it(client):
    Note, NoteSchema = _note_model()

    @fr.include_view(client.app)
    class NoteView(fr.AsyncRestView):
        prefix = "/notes"
        model = Note
        schema = NoteSchema

        @fr.get("/forgot/{id}")
        async def forgot(self, id: int) -> ViewResponse:
            return self.to_single_response(await self.get_one(id))  # type: ignore[return-value]

    create_tables()
    client.post("/notes/", json={"text": "a"})

    with pytest.raises(TypeError, match=r"NoteView\.forgot returned a coroutine"):
        client.get("/notes/forgot/1")


@pytest.mark.parametrize("name", ["to_single_response", "to_list_response"])
def test_a_plain_def_override_on_an_async_view_fails(name):
    Note, NoteSchema = _note_model()

    def method(self, value):
        return value

    with pytest.raises(
        RestlyConfigurationError,
        match=f"must be 'async def {name}'|must be 'async def' on an async view",
    ):
        type(
            "NoteView",
            (fr.AsyncRestView,),
            {"prefix": "/notes", "model": Note, "schema": NoteSchema, name: method},
        )


@pytest.mark.parametrize("name", ["to_single_response", "to_list_response"])
def test_an_async_override_on_a_sync_view_fails(name):
    Note, NoteSchema = _note_model()

    async def method(self, value):
        return value

    with pytest.raises(
        RestlyConfigurationError, match="a sync view calls it without await"
    ):
        type(
            "NoteView",
            (fr.RestView,),
            {"prefix": "/notes", "model": Note, "schema": NoteSchema, name: method},
        )
