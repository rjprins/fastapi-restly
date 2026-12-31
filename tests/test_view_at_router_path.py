"""A view without a prefix, on an ``APIRouter`` that has the prefix.

The list of such a view is at the router's own path. Plain FastAPI allows
this for a route on the router itself, ``@router.get("")``, but not for a
router inside a router: "Prefix and path cannot be both empty".
"""

import pytest
from fastapi import APIRouter, Depends, FastAPI
from fastapi.exceptions import FastAPIError
from fastapi.routing import APIRoute
from sqlalchemy.orm import Mapped

import fastapi_restly as fr
from fastapi_restly.testing import RestlyTestClient

from ._models import SharedBase
from .conftest import create_tables


def _contact_model():
    class Contact(fr.IDMixin, SharedBase):
        name: Mapped[str]

    return Contact


def _other_model():
    class Order(fr.IDMixin, SharedBase):
        name: Mapped[str]

    return Order


def _contact_view(view_prefix: str, contact_model=None, **attrs):
    Contact = contact_model or _contact_model()

    class ContactSchema(fr.IDSchema):
        name: str

    class ContactView(fr.AsyncRestView):
        prefix = view_prefix
        model = Contact
        schema = ContactSchema

        @fr.get("/total")
        async def total(self) -> int:
            return 7

    for name, value in attrs.items():
        setattr(ContactView, name, value)
    return ContactView


def _app(view, router: APIRouter, **include) -> FastAPI:
    app = FastAPI()
    fr.include_view(router, view)
    app.include_router(router, **include)
    return app


@pytest.mark.parametrize(
    ("router_prefix", "include"),
    [
        ("/contacts", {}),
        ("", {"prefix": "/contacts"}),
        ("/contacts", {"prefix": "/v1"}),
    ],
    ids=["on-the-router", "at-the-include", "both"],
)
def test_the_list_is_at_the_path_of_the_router(client, router_prefix, include):
    app = _app(_contact_view(""), APIRouter(prefix=router_prefix), **include)
    create_tables()
    path = include.get("prefix", "") + router_prefix
    assert list(app.openapi()["paths"]) == [f"{path}/total", path, f"{path}/{{id}}"]
    client = RestlyTestClient(app)
    contact = client.post(path, json={"name": "Anna"}).json()
    assert client.get(path).json()["data"] == [contact]
    # also with a slash at the end, as on every CRUD view
    assert client.get(f"{path}/").json()["data"] == [contact]
    assert client.get(f"{path}/{contact['id']}").json() == contact
    assert client.get(f"{path}/total").json() == 7
    client.delete(f"{path}/{contact['id']}")


def _refuse():
    raise AssertionError("runs only at a request")


@pytest.mark.parametrize("tags", [None, ["people"]])
def test_the_spec_is_the_one_of_a_view_with_the_prefix(tags):
    """Tags, dependencies, responses and operation IDs."""
    Contact = _contact_model()

    def spec(view_prefix: str, router_prefix: str):
        calls = []
        view = _contact_view(
            view_prefix,
            Contact,
            dependencies=[Depends(_refuse)],
            responses={402: {"description": "Pay"}},
        )
        router = APIRouter(
            prefix=router_prefix,
            tags=tags,
            responses={418: {"description": "Teapot"}},
            generate_unique_id_function=lambda route: (
                calls.append(route.name) or f"{route.path_format}-{route.name}"
            ),
        )
        app = _app(view, router)
        spec = app.openapi()
        assert calls
        return spec

    own, on_the_view = spec("", "/contacts"), spec("/contacts", "")
    assert own == on_the_view


def test_the_operation_ids_have_the_path_of_the_router():
    app = _app(_contact_view(""), APIRouter(prefix="/contacts"))
    operations = [
        operation["operationId"]
        for path in app.openapi()["paths"].values()
        for operation in path.values()
    ]
    assert operations[1:] == [
        "contacts_list",
        "contacts_create",
        "contacts_get",
        "contacts_update",
        "contacts_delete",
    ]


def test_each_dependency_runs_once(client):
    calls = []

    def count(name):
        return Depends(lambda: calls.append(name), use_cache=False)

    router = APIRouter(prefix="/contacts", dependencies=[count("router")])
    app = _app(_contact_view("", dependencies=[count("view")]), router)
    create_tables()
    RestlyTestClient(app).get("/contacts")
    assert calls == ["router", "view"]


def test_the_routes_keep_the_route_class_of_a_view():
    """A router with a route class of its own does not give it to the views on
    it, whatever their prefix."""

    class LoudRoute(APIRoute):
        pass

    router = APIRouter(prefix="/contacts", route_class=LoudRoute)
    fr.include_view(router, _contact_view(""))
    assert not any(isinstance(route, LoudRoute) for route in router.routes)


def test_a_route_keeps_a_route_class_of_its_own():
    class LoudRoute(APIRoute):
        pass

    @fr.get("/total", route_class_override=LoudRoute)
    async def total(self) -> int:
        return 7

    router = APIRouter(prefix="/contacts")
    fr.include_view(router, _contact_view("", total=total))
    loud = [route.path for route in router.routes if isinstance(route, LoudRoute)]
    assert loud == ["/contacts/total"]


def test_a_parameter_in_the_prefix_of_the_router_documents_404():
    app = _app(_contact_view(""), APIRouter(prefix="/teams/{team_id}/contacts"))
    for path in app.openapi()["paths"].values():
        for operation in path.values():
            assert "404" in operation["responses"]


def test_a_second_view_at_the_path_of_the_router_is_refused():
    """The second view probably misses its prefix. Its list would never answer,
    and the spec would show it in the place of the first one."""
    router = APIRouter(prefix="/api")
    fr.include_view(router, _contact_view(""))
    count = len(router.routes)

    class OrderView(_contact_view("", _other_model())):
        pass

    with pytest.raises(
        fr.exc.RestlyConfigurationError, match="OrderView has no prefix"
    ):
        fr.include_view(router, OrderView)
    assert len(router.routes) == count


@pytest.mark.parametrize("args", [{}, {"methods": ["get"]}])
def test_a_plain_view_at_the_path_of_the_router(args):
    """``fr.route()`` without ``methods`` is a GET."""

    def view(name):
        class PlainView(fr.View):
            @fr.route("", **args)
            async def read(self) -> str:
                return name

        return PlainView

    router = APIRouter(prefix="/plain")
    fr.include_view(router, view("first"))
    with pytest.raises(fr.exc.RestlyConfigurationError, match="already has a GET"):
        fr.include_view(router, view("second"))
    app = FastAPI()
    app.include_router(router)
    assert RestlyTestClient(app).get("/plain").json() == "first"


def test_a_second_registration_does_nothing():
    router = APIRouter(prefix="/contacts")
    view = _contact_view("")
    fr.include_view(router, view)
    count = len(router.routes)
    fr.include_view(router, view)
    assert len(router.routes) == count


def test_on_an_app_the_list_still_needs_a_path():
    with pytest.raises(FastAPIError, match="cannot be both empty"):
        fr.include_view(FastAPI(), _contact_view(""))
