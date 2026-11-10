"""ContextNamespace: the declaration surface for ContextParams.

A member is declared by annotation (`name: ContextParam[T]`), so the
attribute name is the bind name; assignment adopts an existing member so
namespaces can share one member. The namespace binds and explains as a
unit, and the standalone construction path is closed: the namespace is a
member's address.
"""

import asyncio
import operator

import pytest
import sqlalchemy
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column
from sqlalchemy.sql.base import _NoArg
from sqlalchemy.sql.operators import ColumnOperators

import fastapi_restly as fr

from ._models import SharedBase


class Base(DeclarativeBase):
    pass


class Thing(Base):
    __tablename__ = "ctxns_thing"

    id: Mapped[int] = mapped_column(primary_key=True)
    tenant_id: Mapped[int]


class Context(fr.ContextNamespace):
    tenant_id: fr.ContextParam[int]
    locale: fr.ContextParam[str]


def test_annotation_declares_a_param_under_the_attribute_name():
    assert isinstance(Context.tenant_id, fr.ContextParam)
    with Context.bind(tenant_id=7):
        assert Context.tenant_id() == 7


def test_namespace_bind_binds_several_members_at_once():
    with Context.bind(tenant_id=1, locale="nl"):
        assert Context.tenant_id() == 1
        assert Context.locale() == "nl"
    with pytest.raises(LookupError, match=r"\.bind\(tenant_id="):
        Context.tenant_id()


def test_namespace_bind_rejects_an_unknown_member():
    with pytest.raises(TypeError, match="no member"):
        with Context.bind(nope=1):
            pass


def test_nullable_member_requires_a_binding_but_accepts_none():
    class Current(fr.ContextNamespace):
        user_id: fr.ContextParam[int | None]

    with pytest.raises(LookupError, match="user_id"):
        Current.user_id()
    with Current.bind(user_id=None):
        assert Current.user_id() is None
    with pytest.raises(LookupError, match="user_id"):
        Current.user_id()


def test_assignment_adopts_the_same_slot():
    class Other(fr.ContextNamespace):
        tenant_id = Context.tenant_id

    assert Other.tenant_id is Context.tenant_id
    with Other.bind(tenant_id=9):
        assert Context.tenant_id() == 9


def test_members_are_inherited():
    class Wider(Context):
        region: fr.ContextParam[str]

    with Wider.bind(tenant_id=2, region="eu"):
        assert Wider.tenant_id() == 2
        assert Wider.region() == "eu"
    assert Wider.tenant_id is Context.tenant_id


def test_non_context_param_annotation_is_rejected():
    with pytest.raises(TypeError, match="ContextParam"):

        class _Bad(fr.ContextNamespace):
            x: int


def test_non_context_param_assignment_is_rejected():
    with pytest.raises(TypeError, match="ContextParam"):

        class _Bad(fr.ContextNamespace):
            x = 3


def test_direct_construction_is_closed():
    with pytest.raises(TypeError, match="ContextNamespace"):
        fr.ContextParam()


def test_member_works_in_expressions():
    visible = fr.where_clause(Thing.tenant_id == Context.tenant_id)
    with Context.bind(tenant_id=4):
        sql = str(visible().compile(compile_kwargs={"literal_binds": True}))
    assert "4" in sql


@pytest.mark.parametrize(
    "compare",
    [
        lambda: Context.locale == "nl",
        lambda: Context.locale != "nl",
        lambda: Context.tenant_id == Context.locale,
        lambda: Context.tenant_id == 1,
        lambda: Context.tenant_id != 1,
        lambda: Context.tenant_id == None,
        lambda: Context.tenant_id != None,
        lambda: Context.tenant_id == object(),
        lambda: Context.tenant_id != object(),
    ],
    ids=[
        "eq",
        "ne",
        "member-to-member",
        "int-eq",
        "int-ne",
        "none-eq",
        "none-ne",
        "object-eq",
        "object-ne",
    ],
)
def test_comparing_a_member_raises_instead_of_answering_as_an_object(compare):
    # object equality would answer False / True whatever is bound
    with Context.bind(tenant_id=1, locale="nl"):
        with pytest.raises(TypeError, match=r"locale\(\)|tenant_id\(\)"):
            compare()


@pytest.mark.parametrize(
    "compare, expected", [(operator.eq, False), (operator.ne, True)]
)
@pytest.mark.parametrize("reverse", [False, True])
def test_member_comparison_allows_only_sqlalchemy_no_argument_sentinel(
    compare, expected, reverse
):
    operands = (Context.tenant_id, _NoArg.NO_ARG)
    if reverse:
        operands = operands[::-1]

    assert compare(*operands) is expected
    with Context.bind(tenant_id=1):
        assert compare(*operands) is expected


def test_a_member_on_the_left_cannot_widen_a_rule_to_where_true():
    # Python evaluated `Context.locale != "nl"` to True, and SQLAlchemy
    # rendered or_(True, ...) as WHERE true: every row, no error
    with pytest.raises(TypeError, match="column first"):
        fr.where_clause(
            sqlalchemy.or_(Context.locale != "nl", Thing.tenant_id == Context.tenant_id)
        )


def test_a_member_is_not_a_boolean_and_says_how_to_read_it():
    with Context.bind(tenant_id=1):
        with pytest.raises(TypeError, match=r"tenant_id\(\)"):
            if Context.tenant_id:
                pass


@pytest.mark.parametrize(
    "condition, expected",
    [
        (Thing.tenant_id == Context.tenant_id, {1, 4}),
        (Thing.id != Context.tenant_id, {1, 9}),
        (Thing.id.in_([Context.tenant_id, 99]), {4}),
        (Thing.id.not_in([Context.tenant_id, 99]), {1, 9}),
        (Thing.id > Context.tenant_id, {9}),
        (Thing.id < Context.tenant_id, {1}),
        (Thing.id.between(Context.tenant_id, Context.tenant_id), {4}),
    ],
    ids=["eq", "ne", "in", "not-in", "gt", "lt", "between"],
)
def test_a_member_still_builds_sql_from_the_column_side(condition, expected):
    engine = sqlalchemy.create_engine("sqlite://")
    try:
        Base.metadata.create_all(engine)
        with Session(engine) as session:
            session.add_all(
                [
                    Thing(id=1, tenant_id=4),
                    Thing(id=4, tenant_id=4),
                    Thing(id=9, tenant_id=5),
                ]
            )
            session.flush()
            with Context.bind(tenant_id=4):
                stmt = fr.apply_clauses(
                    sqlalchemy.select(Thing.id), fr.where_clause(condition)
                )
            assert set(session.scalars(stmt)) == expected
    finally:
        engine.dispose()


@pytest.mark.parametrize(
    "member_first, column_first",
    [
        (lambda: Context.tenant_id < Thing.id, lambda: Thing.id > Context.tenant_id),
        (lambda: Context.tenant_id <= Thing.id, lambda: Thing.id >= Context.tenant_id),
        (lambda: Context.tenant_id > Thing.id, lambda: Thing.id < Context.tenant_id),
        (lambda: Context.tenant_id >= Thing.id, lambda: Thing.id <= Context.tenant_id),
    ],
    ids=["lt", "le", "gt", "ge"],
)
def test_an_ordering_comparison_with_the_member_first_is_the_column_side_one(
    member_first, column_first
):
    # the member defines no ordering, so Python hands the comparison to the column
    for tenant_id in (4, 9):
        with Context.bind(tenant_id=tenant_id):
            built = fr.where_clause(member_first())().compile()
            wanted = fr.where_clause(column_first())().compile()
        assert str(built) == str(wanted)
        assert list(built.params.values()) == [tenant_id]


@pytest.mark.parametrize(
    "use",
    [
        lambda: Context.tenant_id < 1,
        lambda: 1 < Context.tenant_id,
        lambda: Context.tenant_id + 1,
        lambda: 1 + Context.tenant_id,
        lambda: -Context.tenant_id,
        lambda: Context.tenant_id & Context.tenant_id,
        lambda: 1 in Context.tenant_id,
        lambda: Context.tenant_id[0],
    ],
    ids=["lt", "reflected-lt", "add", "reflected-add", "neg", "and", "in", "item"],
)
def test_a_member_has_no_operators_of_its_own(use):
    with Context.bind(tenant_id=1):
        with pytest.raises(TypeError):
            use()


def test_a_member_has_no_sql_operator_methods():
    # SQL is built from the column side; the member is only an operand
    assert not isinstance(Context.tenant_id, ColumnOperators)
    for name in ("in_", "like", "is_", "desc", "operate"):
        assert not hasattr(Context.tenant_id, name)


@pytest.mark.parametrize(
    "build",
    [
        lambda: Context.tenant_id - Thing.id < 0,
        lambda: Context.tenant_id + Thing.id > 0,
        lambda: sqlalchemy.tuple_(Thing.id, Thing.tenant_id).in_(
            [(Context.tenant_id, Context.tenant_id)]
        ),
    ],
    ids=["member-first-sub", "member-first-add", "plain-tuple"],
)
def test_a_member_passed_as_a_value_raises_when_the_clause_is_applied(build):
    # SQLAlchemy binds the member object itself; the driver would reject it
    clause = fr.where_clause(build())
    with Context.bind(tenant_id=4):
        with pytest.raises(TypeError, match="'tenant_id' is not its value"):
            fr.apply_clauses(sqlalchemy.select(Thing.id), clause)
        with pytest.raises(TypeError, match="'tenant_id' is not its value"):
            clause()


@pytest.mark.parametrize(
    "condition, expected",
    [
        (
            sqlalchemy.type_coerce(Context.tenant_id, sqlalchemy.Integer) - Thing.id
            < 0,
            {9},
        ),
        (
            sqlalchemy.tuple_(Thing.id, Thing.tenant_id).in_(
                [sqlalchemy.tuple_(Context.tenant_id, Context.tenant_id)]
            ),
            {4},
        ),
        (Context.tenant_id - Thing.__table__.c.id < 0, {9}),
    ],
    ids=["type-coerce", "sql-tuple", "core-column"],
)
def test_a_wrapped_member_works_where_a_bare_one_is_passed_as_a_value(
    condition, expected
):
    engine = sqlalchemy.create_engine("sqlite://")
    try:
        Base.metadata.create_all(engine)
        with Session(engine) as session:
            session.add_all(
                [
                    Thing(id=1, tenant_id=4),
                    Thing(id=4, tenant_id=4),
                    Thing(id=9, tenant_id=5),
                ]
            )
            session.flush()
            with Context.bind(tenant_id=4):
                stmt = fr.apply_clauses(
                    sqlalchemy.select(Thing.id), fr.where_clause(condition)
                )
            assert set(session.scalars(stmt)) == expected
    finally:
        engine.dispose()


def test_ordinary_bind_values_pass_the_member_check():
    clause = fr.where_clause(
        sqlalchemy.and_(
            Thing.id.in_([1, 4]),
            sqlalchemy.tuple_(Thing.id, Thing.tenant_id).in_([(1, 4), (4, 4)]),
            Thing.tenant_id == Context.tenant_id,
        )
    )
    with Context.bind(tenant_id=4):
        params = clause().compile().params
    assert 4 in params.values()


def test_a_member_stays_hashable():
    assert {Context.tenant_id: "a", Context.locale: "b"}[Context.tenant_id] == "a"
    assert len({Context.tenant_id, Context.tenant_id, Context.locale}) == 2


def test_in_list_resolves_members_again_for_each_binding():
    class Other(fr.ContextNamespace):
        tenant_id: fr.ContextParam[int]

    clause = fr.where_clause(
        Thing.id.in_([Context.tenant_id, Other.tenant_id, Context.tenant_id, 99])
    )
    for tenant_id in (4, 9):
        with Context.bind(tenant_id=tenant_id), Other.bind(tenant_id=7):
            params = clause().compile().params
        assert sorted(params.values()) == sorted([tenant_id, 7, 99])


def test_explain_shows_values_origins_and_unbound_members():
    with Context.bind(tenant_id=5):
        rendered = Context.explain()
    assert "tenant_id = 5" in rendered
    assert "test_context_namespace.py" in rendered  # the binding line
    assert "locale: UNBOUND" in rendered


# ---------------------------------------------------------------------------
# depends(): the generated bind dependency
# ---------------------------------------------------------------------------


def test_depends_binds_per_request_and_respects_overrides(client):
    from sqlalchemy.orm import Mapped

    class NsNote(fr.IDMixin, SharedBase):
        tenant_id: Mapped[int]
        name: Mapped[str]

    class Ctx(fr.ContextNamespace):
        tenant_id: fr.ContextParam[int]

    class NsNoteClauses(fr.ClauseNamespace):
        model = NsNote

        default_scope = fr.where_clause(NsNote.tenant_id == Ctx.tenant_id)

    class NsNoteSchema(fr.IDSchema):
        tenant_id: int
        name: str

    def get_tenant_id() -> int:
        return 1

    @fr.include_view(client.app)
    class NsNoteView(fr.AsyncRestView):
        prefix = "/ns-notes"
        model = NsNote
        schema = NsNoteSchema
        dependencies = [Ctx.depends(tenant_id=get_tenant_id)]

    from .conftest import create_tables

    create_tables()

    client.post("/ns-notes/", json={"tenant_id": 1, "name": "mine"})

    # the sources are the caller's own dependencies, so overrides work
    client.app.dependency_overrides[get_tenant_id] = lambda: 2
    try:
        client.post("/ns-notes/", json={"tenant_id": 2, "name": "theirs"})
    finally:
        client.app.dependency_overrides.pop(get_tenant_id)

    listed = client.get("/ns-notes/").json()
    assert [row["name"] for row in listed["data"]] == ["mine"]

    client.app.dependency_overrides[get_tenant_id] = lambda: 2
    try:
        listed = client.get("/ns-notes/").json()
        assert [row["name"] for row in listed["data"]] == ["theirs"]
    finally:
        client.app.dependency_overrides.pop(get_tenant_id)


def test_depends_rejects_an_unknown_member_and_a_non_dependency_source():
    with pytest.raises(TypeError, match="no member"):
        Context.depends(nope=lambda: 1)
    with pytest.raises(TypeError, match="dependency"):
        Context.depends(tenant_id=42)


def test_depends_origin_names_the_declaration_line():
    dependency = Context.depends(tenant_id=lambda: 11)  # <- the origin line

    async def run():
        agen = dependency.dependency(tenant_id=11)
        await agen.__anext__()  # enter: the bind is now active
        try:
            assert Context.tenant_id() == 11
            assert "test_context_namespace.py" in repr(Context.tenant_id)
            assert "test_context_namespace.py" in Context.explain()
        finally:
            await agen.aclose()
        with pytest.raises(LookupError):
            Context.tenant_id()  # the bind ended with the dependency

    asyncio.run(run())


def test_a_member_has_no_bind_or_depends_of_its_own():
    # one way to bind: through the namespace
    assert not hasattr(Context.tenant_id, "bind")
    assert not hasattr(Context.tenant_id, "depends")


def test_the_declared_type_is_kept_on_the_member():
    assert Context.tenant_id._type is int
    assert Context.locale._type is str


def test_a_member_adopted_under_another_name_binds_by_that_name():
    class Report(fr.ContextNamespace):
        tenant = Context.tenant_id

    with Report.bind(tenant=3):
        assert Context.tenant_id() == 3
    with pytest.raises(TypeError, match="no member"):
        with Report.bind(tenant_id=3):
            pass


@pytest.mark.parametrize("alias_value", [7, 8])
@pytest.mark.parametrize("reverse", [False, True])
def test_bind_rejects_two_names_for_one_member(alias_value, reverse):
    class Report(Context):
        tenant = Context.tenant_id

    values = {"locale": "en", "tenant_id": 7, "tenant": alias_value}
    if reverse:
        values = dict(reversed(list(values.items())))

    with Context.bind(tenant_id=1, locale="nl"):
        with pytest.raises(TypeError, match="same context member") as error:
            with Report.bind(**values):
                pytest.fail("a duplicate binding must not enter the block")
        assert "Report.tenant_id" in str(error.value)
        assert "Report.tenant" in str(error.value)
        assert Context.tenant_id() == 1
        assert Context.locale() == "nl"


@pytest.mark.parametrize("reverse", [False, True])
def test_depends_rejects_two_names_for_one_member_at_declaration(reverse):
    class Report(Context):
        tenant = Context.tenant_id

    sources = {"tenant_id": lambda: 7, "tenant": lambda: 8}
    if reverse:
        sources = dict(reversed(list(sources.items())))

    with pytest.raises(TypeError, match="same context member") as error:
        Report.depends(**sources)
    assert "Report.tenant_id" in str(error.value)
    assert "Report.tenant" in str(error.value)


@pytest.mark.parametrize("name", ["tenant_id", "tenant"])
def test_either_name_for_a_shared_member_can_bind_alone(client, name):
    class Report(Context):
        tenant = Context.tenant_id

    with Report.bind(**{name: 3}):
        assert Report.tenant_id() == Report.tenant() == 3

    @client.app.get(
        "/adopted-member", dependencies=[Report.depends(**{name: lambda: 9})]
    )
    def read_member():
        return {"tenant_id": Report.tenant_id(), "tenant": Report.tenant()}

    response = client.get("/adopted-member")
    assert response.status_code == 200
    assert response.json() == {"tenant_id": 9, "tenant": 9}
    with pytest.raises(LookupError):
        Context.tenant_id()


def test_an_inner_bind_restores_the_outer_value_also_after_an_error():
    with Context.bind(tenant_id=1):
        with pytest.raises(RuntimeError):
            with Context.bind(tenant_id=2):
                assert Context.tenant_id() == 2
                raise RuntimeError("boom")
        assert Context.tenant_id() == 1
    with pytest.raises(LookupError):
        Context.tenant_id()


def test_concurrent_tasks_each_read_their_own_value():
    async def as_tenant(tenant_id: int) -> int:
        with Context.bind(tenant_id=tenant_id):
            await asyncio.sleep(0)  # let the other task bind in between
            return Context.tenant_id()

    async def run():
        return await asyncio.gather(as_tenant(1), as_tenant(2))

    assert asyncio.run(run()) == [1, 2]


def test_a_member_is_callable_without_arguments_like_a_column_default():
    # SQLAlchemy inspects a default's signature: a positional parameter
    # would be read as "pass me the execution context"
    import inspect

    assert list(inspect.signature(Context.tenant_id).parameters) == []
