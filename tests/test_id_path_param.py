"""``id_path_param`` names the id in the path of the item routes."""

from collections.abc import Callable, Iterator
from typing import Annotated, Any
from uuid import UUID, uuid4

import pytest
from fastapi import Depends, FastAPI, Path
from sqlalchemy import Uuid
from sqlalchemy.orm import Mapped, mapped_column

import fastapi_restly as fr
from fastapi_restly._routes import iter_routes
from fastapi_restly.exc import RestlyConfigurationError
from fastapi_restly.testing import RestlyTestClient
from fastapi_restly.views import IDType, ViewListResponse, ViewResponse

from ._models import SharedBase
from .conftest import create_tables


class ProjectSchema(fr.IDSchema):
    name: str


@pytest.fixture
def Project() -> type:
    class Project(fr.IDMixin, SharedBase):
        name: Mapped[str]

    return Project


@pytest.fixture(params=[fr.RestView, fr.AsyncRestView], ids=["sync", "async"])
def view_base(request: pytest.FixtureRequest) -> Iterator[type]:
    if request.param is fr.RestView:
        request.getfixturevalue("sync_db")
    yield request.param


@pytest.fixture
def make_tables(request: pytest.FixtureRequest, view_base: type) -> Callable[[], None]:
    def make() -> None:
        if view_base is fr.RestView:
            engine, _ = request.getfixturevalue("sync_db")
            SharedBase.metadata.create_all(engine)
        else:
            create_tables()

    return make


@pytest.fixture
def make_app(
    view_base: type, Project: type, make_tables: Callable[[], None]
) -> Callable[..., tuple[FastAPI, RestlyTestClient]]:
    def make(**attrs: Any) -> tuple[FastAPI, RestlyTestClient]:
        view = type(
            "ProjectView",
            (view_base,),
            {
                "prefix": "/projects",
                "model": Project,
                "schema": ProjectSchema,
                "id_path_param": "project_id",
                **attrs,
            },
        )
        app = FastAPI()
        fr.include_view(app, view)
        make_tables()
        return app, RestlyTestClient(app)

    return make


def _parameters(app: FastAPI, path: str, method: str) -> list[dict[str, Any]]:
    return app.openapi()["paths"][path][method]["parameters"]


def test_item_routes_use_the_name_in_openapi(make_app):
    app, _ = make_app()
    paths = app.openapi()["paths"]
    assert "/projects/{project_id}" in paths
    assert "/projects/{id}" not in paths
    for method in ("get", "patch", "delete"):
        (parameter,) = _parameters(app, "/projects/{project_id}", method)
        assert parameter["name"] == "project_id"
        assert parameter["in"] == "path"
        assert parameter["schema"]["type"] == "integer"
    operation = paths["/projects/{project_id}"]["get"]
    assert operation["operationId"] == "projects_get"


def test_item_routes_answer(make_app):
    _, client = make_app()
    created = client.post("/projects", json={"name": "Apollo"}).json()
    url = f"/projects/{created['id']}"
    assert client.get(url).json() == created
    updated = client.patch(url, json={"name": "Gemini"}).json()
    assert updated["name"] == "Gemini"
    client.delete(url, assert_status_code=204)
    client.get(url, assert_status_code=404)
    # the int converter stays: a value that is not a number does not match
    client.get("/projects/abc", assert_status_code=404)


def test_a_route_of_your_own_with_id_gets_the_name(make_app):
    def stats(self, id: IDType) -> dict[str, Any]:
        return {"id": id}

    app, client = make_app(stats=fr.get("/{id}/stats")(stats))
    assert "/projects/{project_id}/stats" in app.openapi()["paths"]
    assert client.get("/projects/3/stats").json() == {"id": 3}


def _bare(self, id: IDType) -> dict[str, Any]:
    return {"id": id}


def _path_in_annotation(self, id: Annotated[IDType, Path(ge=1)]) -> dict[str, Any]:
    return {"id": id}


def _path_in_default(self, id: IDType = Path(ge=1)) -> dict[str, Any]:
    return {"id": id}


@pytest.mark.parametrize(
    ("route", "reads"),
    [
        (_bare, "the query"),
        (_path_in_annotation, "a path parameter id, and the path has none"),
        (_path_in_default, "a path parameter id, and the path has none"),
    ],
    ids=["bare", "path-in-annotation", "path-in-default"],
)
def test_a_path_writes_id_and_not_the_name(make_app, route, reads):
    with pytest.raises(
        RestlyConfigurationError,
        match=(
            rf"ProjectView\.summary: nothing reads the parameter project_id of the "
            rf"path /\{{project_id\}}/summary\. The parameter id reads {reads}\. "
            rf"Write \{{id\}} in the path"
        ),
    ):
        make_app(summary=fr.get("/{project_id}/summary")(route))


def test_only_the_parameter_id_of_a_path_gets_the_name(make_app):
    def link(self, id: IDType, id_x: int) -> dict[str, Any]:
        return {"id": id, "id_x": id_x}

    def typed(self, id: IDType) -> dict[str, Any]:
        return {"id": id}

    app, client = make_app(
        link=fr.get("/{id}/links/{id_x}")(link),
        # a converter that the route writes stays
        typed=fr.get("/{id:int}/typed")(typed),
    )
    paths = app.openapi()["paths"]
    assert "/projects/{project_id}/links/{id_x}" in paths
    assert "/projects/{project_id}/typed" in paths
    assert client.get("/projects/3/links/4").json() == {"id": 3, "id_x": 4}
    assert client.get("/projects/3/typed").json() == {"id": 3}
    client.get("/projects/abc/typed", assert_status_code=404)


def test_a_parameter_with_the_name_reads_the_path_as_in_fastapi(make_app):
    def summary(self, project_id: IDType) -> dict[str, Any]:
        return {"id": project_id}

    app, client = make_app(summary=fr.get("/{project_id}/summary")(summary))
    assert "/projects/{project_id}/summary" in app.openapi()["paths"]
    assert client.get("/projects/3/summary").json() == {"id": 3}
    # the converter of the id type: a value that is not a number does not match
    client.get("/projects/abc/summary", assert_status_code=404)


def test_another_parameter_with_the_name_is_refused(make_app):
    def copies(self, id: IDType, project_id: int | None = None) -> dict[str, Any]:
        return {"id": id, "project_id": project_id}

    with pytest.raises(RestlyConfigurationError, match="has a parameter project_id"):
        make_app(copies=fr.get("/{id}/copies")(copies))


def test_an_override_of_an_endpoint_keeps_the_parameter_id(make_app, view_base):
    if view_base is fr.AsyncRestView:

        async def get_one_endpoint(self, id: IDType) -> ViewResponse:
            return await self.handle_get_one(id)

    else:

        def get_one_endpoint(self, id: IDType) -> ViewResponse:
            return self.handle_get_one(id)

    app, client = make_app(get_one_endpoint=fr.get("/{id}")(get_one_endpoint))
    created = client.post("/projects", json={"name": "Apollo"}).json()
    assert client.get(f"/projects/{created['id']}").json() == created
    (parameter,) = _parameters(app, "/projects/{project_id}", "get")
    assert parameter["name"] == "project_id"


def test_path_options_of_the_annotation_stay(make_app):
    def check(
        self,
        id: Annotated[
            IDType,
            Path(
                ge=5,
                title="Project",
                description="The project",
                examples=[7],
                deprecated=True,
                openapi_examples={"seven": {"value": 7}},
            ),
        ],
    ) -> dict[str, Any]:
        return {"id": id}

    route = fr.get("/{id}/check")(check)
    plain_app, _ = make_app(id_path_param="id", check=route)
    app, client = make_app(check=route)
    (plain,) = _parameters(plain_app, "/projects/{id}/check", "get")
    (parameter,) = _parameters(app, "/projects/{project_id}/check", "get")
    # the same parameter as on a view without id_path_param, but for the name
    assert plain["description"] == "The project"
    assert plain["examples"] == {"seven": {"value": 7}}
    assert parameter == {**plain, "name": "project_id"}
    assert client.get("/projects/7/check").json() == {"id": 7}
    error = client.get("/projects/2/check", assert_status_code=422).json()
    assert error["detail"][0]["loc"] == ["path", "project_id"]


def test_a_parameter_that_the_spec_leaves_out_stays_out(make_app):
    def check(self, id: Annotated[IDType, Path(include_in_schema=False)]) -> None:
        return None

    app, _ = make_app(check=fr.get("/{id}/check")(check))
    operation = app.openapi()["paths"]["/projects/{project_id}/check"]["get"]
    assert "parameters" not in operation


def test_path_as_the_default_stays(make_app):
    def check(
        self, id: IDType = Path(ge=5, description="The project")
    ) -> dict[str, Any]:
        return {"id": id}

    app, client = make_app(check=fr.get("/{id}/check")(check))
    (parameter,) = _parameters(app, "/projects/{project_id}/check", "get")
    assert parameter["name"] == "project_id"
    assert parameter["description"] == "The project"
    assert parameter["schema"]["minimum"] == 5
    assert client.get("/projects/7/check").json() == {"id": 7}
    error = client.get("/projects/2/check", assert_status_code=422).json()
    assert error["detail"][0]["loc"] == ["path", "project_id"]


@pytest.mark.parametrize(
    "names",
    [("id", "project_id", "key"), ("project_id", "id", "key")],
    ids=["id-first", "name-first"],
)
def test_views_that_share_a_path_default_each_get_their_name(view_base, Project, names):
    # FastAPI writes the name of a parameter on its Path(...), and the views
    # share this object.
    def check(self, id: IDType = Path(ge=5)) -> dict[str, Any]:
        return {"id": id}

    base = type(
        "BaseProjectView",
        (view_base,),
        {
            "model": Project,
            "schema": ProjectSchema,
            "check": fr.get("/{id}/check")(check),
        },
    )
    app = FastAPI()
    for name in names:
        view = type(
            f"View_{name}", (base,), {"prefix": f"/{name}", "id_path_param": name}
        )
        fr.include_view(app, view)
    client = RestlyTestClient(app)
    for name in names:
        (parameter,) = _parameters(app, f"/{name}/{{{name}}}/check", "get")
        assert parameter["name"] == name
        assert client.get(f"/{name}/7/check").json() == {"id": 7}
        error = client.get(f"/{name}/2/check", assert_status_code=422).json()
        assert error["detail"][0]["loc"] == ["path", name]


def test_an_id_from_a_dependency_keeps_its_path(make_app):
    def fixed_id() -> int:
        return 42

    def in_default(self, id: IDType = Depends(fixed_id)) -> dict[str, Any]:
        return {"id": id}

    def in_annotation(self, id: Annotated[IDType, Depends(fixed_id)]) -> dict[str, Any]:
        return {"id": id}

    app, client = make_app(
        in_default=fr.get("/{id}/default")(in_default),
        in_annotation=fr.get("/{id}/annotation")(in_annotation),
    )
    paths = app.openapi()["paths"]
    assert "/projects/{id}/default" in paths
    assert "/projects/{id}/annotation" in paths
    assert client.get("/projects/7/default").json() == {"id": 42}
    assert client.get("/projects/7/annotation").json() == {"id": 42}


def test_a_dependency_reads_the_id_by_the_name(make_app):
    seen: list[int] = []

    def remember(project_id: int) -> None:
        seen.append(project_id)

    app, client = make_app(
        get_one_endpoint=fr.modify_route(dependencies=[Depends(remember)])
    )
    created = client.post("/projects", json={"name": "Apollo"}).json()
    assert client.get(f"/projects/{created['id']}").json() == created
    assert seen == [created["id"]]
    (parameter,) = _parameters(app, "/projects/{project_id}", "get")
    assert parameter["name"] == "project_id"


def test_a_list_route_under_an_id_gets_the_name(make_app, view_base, Project):
    if view_base is fr.AsyncRestView:

        async def others(self, id: IDType, list_params: Any) -> ViewListResponse:
            return await self.handle_get_many(list_params, where=Project.id != id)

    else:

        def others(self, id: IDType, list_params: Any) -> ViewListResponse:
            return self.handle_get_many(list_params, where=Project.id != id)

    app, client = make_app(others=fr.get("/{id}/others")(others))
    first = client.post("/projects", json={"name": "Apollo"}).json()
    second = client.post("/projects", json={"name": "Gemini"}).json()
    names = [
        parameter["name"]
        for parameter in _parameters(app, "/projects/{project_id}/others", "get")
    ]
    assert names[0] == "project_id"
    assert "page" in names
    assert client.get(f"/projects/{first['id']}/others").json()["data"] == [second]
    # the list params still refuse a key that the route does not read
    client.get(f"/projects/{first['id']}/others?nope=1", assert_status_code=422)


def test_a_modified_route_gets_the_name(make_app):
    app, client = make_app(
        get_one_endpoint=fr.modify_route("/{id}/detail", name="read_project"),
        delete_endpoint=fr.modify_route(status_code=200),
    )
    paths = app.openapi()["paths"]
    assert "get" in paths["/projects/{project_id}/detail"]
    assert sorted(paths["/projects/{project_id}"]) == ["delete", "patch"]
    created = client.post("/projects", json={"name": "Apollo"}).json()
    url = f"/projects/{created['id']}"
    assert client.get(f"{url}/detail").json() == created
    assert client.patch(url, json={"name": "Gemini"}).json()["name"] == "Gemini"
    client.delete(url, assert_status_code=200)


def test_the_default_keeps_id(view_base, Project):
    view = type(
        "ProjectView",
        (view_base,),
        {"prefix": "/projects", "model": Project, "schema": ProjectSchema},
    )
    app = FastAPI()
    fr.include_view(app, view)
    (parameter,) = _parameters(app, "/projects/{id}", "get")
    assert parameter["name"] == "id"


def test_a_subclass_can_set_another_name(view_base, Project):
    base = type(
        "BaseProjectView",
        (view_base,),
        {"model": Project, "schema": ProjectSchema, "id_path_param": "project_id"},
    )
    first = type("FirstView", (base,), {"prefix": "/first"})
    second = type("SecondView", (base,), {"prefix": "/second", "id_path_param": "key"})
    app = FastAPI()
    fr.include_view(app, first)
    fr.include_view(app, second)
    paths = app.openapi()["paths"]
    assert "/first/{project_id}" in paths
    assert "/second/{key}" in paths


def test_a_child_of_a_registered_view_can_set_another_name(
    view_base, Project, make_tables
):
    parent = type(
        "ParentView",
        (view_base,),
        {
            "prefix": "/parents",
            "model": Project,
            "schema": ProjectSchema,
            "id_path_param": "parent_id",
        },
    )
    app = FastAPI()
    fr.include_view(app, parent)
    child = type(
        "ChildView", (parent,), {"prefix": "/children", "id_path_param": "child_id"}
    )
    plain = type("PlainView", (parent,), {"prefix": "/plain", "id_path_param": "id"})
    fr.include_view(app, child)
    fr.include_view(app, plain)
    make_tables()
    paths = app.openapi()["paths"]
    client = RestlyTestClient(app)
    created = client.post("/parents", json={"name": "Apollo"}).json()
    for prefix, name in (
        ("/parents", "parent_id"),
        ("/parents/children", "child_id"),
        ("/parents/plain", "id"),
    ):
        (parameter,) = _parameters(app, f"{prefix}/{{{name}}}", "get")
        assert parameter["name"] == name
        assert f"{prefix}/{{{name}}}" in paths
        assert client.get(f"{prefix}/{created['id']}").json() == created


def test_uuid_ids_keep_the_converter(view_base):
    class Ticket(SharedBase):
        __tablename__ = "id_path_param_ticket"
        id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default_factory=uuid4)
        name: Mapped[str]

    class TicketSchema(fr.BaseSchema):
        id: fr.ReadOnly[UUID]
        name: str

    view = type(
        "TicketView",
        (view_base,),
        {
            "prefix": "/tickets",
            "model": Ticket,
            "schema": TicketSchema,
            "id_path_param": "ticket_id",
        },
    )
    app = FastAPI()
    fr.include_view(app, view)
    paths = {route.path for route in iter_routes(app.routes)}
    assert "/tickets/{ticket_id:uuid}" in paths


@pytest.mark.parametrize(
    "bad", ["", "project-id", "{id}", "project_id:int", "ïd", "class", 5]
)
def test_a_bad_name_is_refused(view_base, Project, bad):
    with pytest.raises(RestlyConfigurationError, match="id_path_param"):
        view = type(
            "ProjectView",
            (view_base,),
            {
                "prefix": "/projects",
                "model": Project,
                "schema": ProjectSchema,
                "id_path_param": bad,
            },
        )
        fr.include_view(FastAPI(), view)


def test_an_id_too_large_for_the_column_names_the_parameter(make_app):
    _, client = make_app()
    error = client.get(f"/projects/{2**70}", assert_status_code=422).json()
    assert error["detail"][0]["loc"] == ["path", "project_id"]


def test_the_put_route_of_react_admin_uses_the_name(Project):
    view = type(
        "ProjectView",
        (fr.AsyncReactAdminView,),
        {
            "prefix": "/projects",
            "model": Project,
            "schema": ProjectSchema,
            "id_path_param": "project_id",
        },
    )
    app = FastAPI()
    fr.include_view(app, view)
    create_tables()
    (parameter,) = _parameters(app, "/projects/{project_id}", "put")
    assert parameter["name"] == "project_id"
    client = RestlyTestClient(app)
    created = client.post("/projects", json={"name": "Apollo"}).json()
    updated = client.put(f"/projects/{created['id']}", json={"name": "Gemini"}).json()
    assert updated == {"id": created["id"], "name": "Gemini"}


def test_a_name_that_the_prefix_has_is_refused(view_base, Project):
    view = type(
        "TaskView",
        (view_base,),
        {
            "prefix": "/projects/{project_id}/tasks",
            "model": Project,
            "schema": ProjectSchema,
            "id_path_param": "project_id",
        },
    )
    # Starlette refuses a path with one name two times
    with pytest.raises(ValueError, match="Duplicated param name project_id"):
        fr.include_view(FastAPI(), view)
