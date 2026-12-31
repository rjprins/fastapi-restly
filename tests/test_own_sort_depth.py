"""How far the keys of hand-written list params can go.

Generated list params have a list of their keys, which follows each schema class
once in a path. Hand-written list params have no such list. A schema that nests
itself then gave keys of any length, and each step is a join.
"""

import pydantic
import pytest
import sqlalchemy
from sqlalchemy import ForeignKey
from sqlalchemy.orm import Mapped, mapped_column, relationship
from starlette.datastructures import QueryParams

import fastapi_restly as fr

from ._models import SharedBase
from .conftest import create_tables


def _node_models():
    class Node(fr.IDMixin, SharedBase):
        name: Mapped[str]
        parent_id: Mapped[int | None] = mapped_column(
            ForeignKey("node.id"), default=None
        )
        parent: Mapped["Node | None"] = relationship(
            remote_side="Node.id", init=False, viewonly=True
        )

    class NodeSchema(fr.IDSchema):
        name: str
        parent_id: int | None = None
        parent: fr.ReadOnly["NodeSchema | None"] = None

    return Node, NodeSchema


@pytest.fixture
def nodes(client):
    Node, NodeSchema = _node_models()

    class NodeListParams(fr.query.PagedListParams):
        sort: str | None = None

    @fr.include_view(client.app)
    class NodeView(fr.AsyncRestView):
        prefix = "/nodes"
        model = Node
        schema = NodeSchema
        list_params_schema = NodeListParams

        def get_loader_options(self):
            return [sqlalchemy.orm.raiseload("*")]

        async def to_single_response(self, obj):
            return NodeSchema.model_construct(id=obj.id, name=obj.name)

    create_tables()
    root = client.post("/nodes", json={"name": "b"}).json()
    client.post("/nodes", json={"name": "a", "parent_id": root["id"]})
    return client


def _key(steps: int) -> str:
    return "parent." * steps + "name"


@pytest.mark.parametrize("key", [_key(0), _key(1), f"-{_key(1)},{_key(0)}"])
def test_a_key_follows_the_schema_once(nodes, key):
    assert len(nodes.get(f"/nodes?sort={key}").json()["data"]) == 2


@pytest.mark.parametrize("steps", [2, 21, 70, 5000])
def test_a_sort_key_that_repeats_the_schema_is_400(nodes, steps):
    """A long key failed with a 500 on SQLite, which takes 64 tables."""
    response = nodes.get(f"/nodes?sort={_key(steps)}", assert_status_code=400)
    assert response.json() == {"detail": f"Unknown sort key: {_key(steps)!r}"}


@pytest.mark.parametrize("steps", [2, 70])
def test_a_filter_key_that_repeats_the_schema_is_refused(steps):
    """Only ``apply_list_params`` reads the raw keys of a request."""
    Node, NodeSchema = _node_models()

    def apply(key):
        keys = QueryParams({key: "b"})
        return fr.query.apply_list_params(
            sqlalchemy.select(Node), keys, Node, NodeSchema
        )

    assert str(apply(_key(1))).count("JOIN") == 1
    with pytest.raises(fr.exc.BadQueryParam, match="Unknown filter key"):
        apply(_key(steps))


def test_a_filter_that_the_list_params_declare_can_repeat_the_schema():
    """The application wrote this key, so a client cannot make it longer."""
    Node, NodeSchema = _node_models()

    class NodeListParams(pydantic.BaseModel):
        grandparent: str | None = pydantic.Field(None, alias=_key(2))

    params = NodeListParams.model_validate({_key(2): "b"})
    stmt = fr.query.apply_list_params(sqlalchemy.select(Node), params, Node, NodeSchema)
    assert str(stmt).count("JOIN") == 2


def test_many_keys_through_one_relationship_share_a_join():
    """A limit on the number of steps refused such a cheap request."""
    Node, NodeSchema = _node_models()
    keys = QueryParams({"sort": "parent.name,parent.id,-parent.parent_id"})
    stmt = fr.query.apply_list_params(sqlalchemy.select(Node), keys, Node, NodeSchema)
    assert str(stmt).count("JOIN") == 1


def test_another_schema_class_allows_a_second_step():
    Node, NodeSchema = _node_models()

    class Upper(fr.IDSchema):
        name: str
        parent: fr.ReadOnly[NodeSchema | None] = None

    class Top(fr.IDSchema):
        parent: fr.ReadOnly[Upper | None] = None

    keys = QueryParams({"sort": "parent.parent.name"})
    stmt = fr.query.apply_list_params(sqlalchemy.select(Node), keys, Node, Top)
    assert str(stmt).count("JOIN") == 2
