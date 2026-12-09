"""Under PEP 563 an endpoint annotation is a string.

Registration keeps a string, and FastAPI resolves it against the module the
method was written in. A string that holds a marker of
``fastapi_restly.views`` is the exception: registration evaluates it in that
module and puts the view's type in place of the marker. Kept in its own
``from __future__ import annotations`` module, with the schemas at module
level so the strings resolve.
"""

from __future__ import annotations

import functools
from typing import Any

import pytest
from fastapi import FastAPI
from sqlalchemy.orm import Mapped

import fastapi_restly as fr
from fastapi_restly.testing._client import RestlyTestClient
from fastapi_restly.views import ViewUpdate

from ._models import SharedBase
from .conftest import create_tables


class ProductSchema(fr.IDSchema):
    name: str
    price: float


class ProductReplace(fr.BaseSchema):
    name: str
    price: float


def _plain_decorator(function):
    """A decorator without async, also around an async function."""

    @functools.wraps(function)
    def inner(*args, **kwargs):
        return function(*args, **kwargs)

    return inner


def _client_and_tables(request, asynchronous):
    if asynchronous:
        return request.getfixturevalue("client"), create_tables

    engine, _ = request.getfixturevalue("sync_db")

    def make_tables():
        SharedBase.metadata.create_all(engine)

    return RestlyTestClient(FastAPI()), make_tables


@pytest.mark.parametrize("asynchronous", [False, True], ids=["sync", "async"])
def test_string_annotation_on_replaced_endpoint_is_kept(request, asynchronous):
    client, make_tables = _client_and_tables(request, asynchronous)

    class Product(fr.IDMixin, SharedBase):
        name: Mapped[str]
        price: Mapped[float]

    base: Any = fr.AsyncRestView if asynchronous else fr.RestView

    class ProductView(base):
        prefix = "/products"
        model = Product
        schema = ProductSchema

        if asynchronous:

            @fr.patch("/{id}")
            async def update_endpoint(self, id: int, schema_obj: ProductReplace):
                return await self.to_single_response(
                    await self.handle_update(id, schema_obj)
                )

        else:

            @fr.patch("/{id}")
            def update_endpoint(self, id: int, schema_obj: ProductReplace):
                return self.to_single_response(self.handle_update(id, schema_obj))

    assert ProductView.update_endpoint.__annotations__["schema_obj"] == "ProductReplace"
    fr.include_view(client.app, ProductView)
    make_tables()

    created = client.post("/products/", json={"name": "Lamp", "price": 1.0}).json()
    client.patch(
        f"/products/{created['id']}", json={"name": "Desk"}, assert_status_code=422
    )
    response = client.patch(
        f"/products/{created['id']}", json={"name": "Desk", "price": 2.0}
    )
    assert response.json() == {"id": created["id"], "name": "Desk", "price": 2.0}


@pytest.mark.parametrize("asynchronous", [False, True], ids=["sync", "async"])
def test_string_markers_on_replaced_endpoint_get_the_schema_types(
    request, asynchronous
):
    client, make_tables = _client_and_tables(request, asynchronous)

    class Product(fr.IDMixin, SharedBase):
        name: Mapped[str]
        price: Mapped[float]

    base: Any = fr.AsyncRestView if asynchronous else fr.RestView

    class ProductView(base):
        prefix = "/products"
        model = Product
        schema = ProductSchema

        if asynchronous:

            @fr.patch("/{id}")
            async def update_endpoint(
                self, id: fr.views.IDType, schema_obj: ViewUpdate
            ) -> fr.views.ViewResponse:
                return await self.handle_update(id, schema_obj)

        else:

            @fr.patch("/{id}")
            def update_endpoint(
                self, id: fr.views.IDType, schema_obj: ViewUpdate
            ) -> fr.views.ViewResponse:
                return self.handle_update(id, schema_obj)

    assert ProductView.update_endpoint.__annotations__ == {
        "id": "fr.views.IDType",
        "schema_obj": "ViewUpdate",
        "return": "fr.views.ViewResponse",
    }
    fr.include_view(client.app, ProductView)
    make_tables()

    # update_schema takes a partial body, and id takes the int primary key
    created = client.post("/products/", json={"name": "Lamp", "price": 1.0}).json()
    response = client.patch(f"/products/{created['id']}", json={"name": "Desk"})
    assert response.json() == {"id": created["id"], "name": "Desk", "price": 1.0}
    client.patch("/products/abc", json={"name": "Desk"}, assert_status_code=404)

    operation = client.app.openapi()["paths"]["/products/{id}"]["patch"]
    assert "requestBody" in operation
    response_schema = operation["responses"]["200"]["content"]["application/json"]
    assert response_schema["schema"]["$ref"].endswith("/ProductResponse")


@pytest.mark.parametrize("asynchronous", [False, True], ids=["sync", "async"])
def test_a_marker_in_quotes_works_as_one_without_quotes(request, asynchronous):
    client, make_tables = _client_and_tables(request, asynchronous)

    class Product(fr.IDMixin, SharedBase):
        name: Mapped[str]
        price: Mapped[float]

    base: Any = fr.AsyncRestView if asynchronous else fr.RestView

    class ProductView(base):
        prefix = "/products"
        model = Product
        schema = ProductSchema

        @fr.get("/{id}/quoted")
        def quoted(self, id: "fr.views.IDType") -> dict[str, Any]:  # noqa: UP037
            return {"id": id}

    fr.include_view(client.app, ProductView)
    make_tables()

    assert client.get("/products/5/quoted").json() == {"id": 5}
    operation = client.app.openapi()["paths"]["/products/{id}/quoted"]["get"]
    parameter = operation["parameters"][0]
    assert parameter["name"] == "id"
    assert parameter["schema"]["type"] == "integer"


@pytest.mark.parametrize("asynchronous", [False, True], ids=["sync", "async"])
def test_a_string_annotation_gets_the_name_of_id_path_param(request, asynchronous):
    client, make_tables = _client_and_tables(request, asynchronous)

    class Product(fr.IDMixin, SharedBase):
        name: Mapped[str]
        price: Mapped[float]

    base: Any = fr.AsyncRestView if asynchronous else fr.RestView

    class ProductView(base):
        prefix = "/products"
        model = Product
        schema = ProductSchema
        id_path_param = "product_id"

        @fr.get("/{id}/plain")
        def plain(self, id: fr.views.IDType) -> dict[str, Any]:
            return {"id": id}

        @fr.get("/{id}/quoted")
        def quoted(self, id: "fr.views.IDType") -> dict[str, Any]:  # noqa: UP037
            return {"id": id}

        # A route that names a class of its own gets no wrapper for the
        # response, so the wrapper for the name evaluates its strings.
        @fr.put("/{id}/replace")
        def replace(self, id: fr.views.IDType, data: ProductReplace) -> ProductReplace:
            return ProductReplace(name=data.name, price=float(id))

        if asynchronous:

            @fr.get("/{id}/decorated")
            @_plain_decorator
            async def decorated(self, id: fr.views.IDType) -> ProductReplace:
                return ProductReplace(name="decorated", price=float(id))

    fr.include_view(client.app, ProductView)
    make_tables()

    body = {"name": "Tea", "price": 2.5}
    assert client.put("/products/5/replace", json=body).json() == {
        "name": "Tea",
        "price": 5.0,
    }
    if asynchronous:
        assert client.get("/products/5/decorated").json() == {
            "name": "decorated",
            "price": 5.0,
        }
    created = client.post("/products", json={"name": "Tea", "price": 2.5}).json()
    assert client.get(f"/products/{created['id']}").json() == created
    for route in ("plain", "quoted"):
        assert client.get(f"/products/5/{route}").json() == {"id": 5}
        path = f"/products/{{product_id}}/{route}"
        (parameter,) = client.app.openapi()["paths"][path]["get"]["parameters"]
        assert parameter["name"] == "product_id"
        assert parameter["schema"]["type"] == "integer"
