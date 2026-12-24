"""The dialect-divergent surface, pinned on real PostgreSQL.

Everything here is invisible on SQLite and only runs when the subtree is pointed
at PostgreSQL (see ``conftest.py``). Eleven things are covered:

* ``icontains`` (``ILIKE``) folds case, for ASCII *and* non-ASCII input. On SQLite
  ``lower()`` is ASCII-only, so non-ASCII folding never happens.
* ``NULL`` ordering. By default a sort puts NULLs last in both directions,
  with ``NULLS LAST``. With ``sort_nulls = None`` the placement is the dialect
  default -- ``NULLS LAST`` ascending / ``NULLS FIRST`` descending on
  PostgreSQL, the reverse of SQLite.
* Pagination stays stable across pages when many rows share a sort key, because
  the id tiebreak makes row order deterministic (PostgreSQL gives no stable
  order otherwise, unlike SQLite's rowid).
* The count of a paginated list of a model with a ``json`` column.
  PostgreSQL cannot compare ``json`` values (it can compare ``jsonb``
  values), so ``DISTINCT`` over such a column fails. The count selects only
  the primary key.
* A native ENUM column. PostgreSQL rejects a filter value that is no label
  with an error, and it has no ``LIKE`` for an enum, so both would be a 500.
  Restly checks the value against the labels, and gives such a column no
  ``__icontains``.
* The psycopg cross-session connection sharing documented for
  ``restly_session`` / ``restly_async_session`` -- the async session runs over
  the sync fixture's pinned connection, so a write through either is visible to
  the other within a test. This path only exists on a psycopg stack.
* A text column takes text: PostgreSQL has no ``=`` for text and a number.
* ``__ne`` and ``__not_in`` keep a row with NULL, on each type of column, and a
  dotted key uses an outer join.
* Times: a time without an offset is UTC. psycopg leaves the time zone to
  PostgreSQL, which reads such a time in the time zone of the session, so
  these tests give the session another time zone.
* ``fr.models.PydanticJSON`` and ``fr.models.PydanticJSONB``: the document reads back as its
  type, and the ``jsonb`` operators, such as ``contains``, work on it. A NaN
  is stored as the text ``"NaN"``, in such a column and in a plain ``json``
  column that a view writes. PostgreSQL refuses NaN as a number in JSON.
* The access rules of a view, with real foreign keys and savepoints: a write
  that leaves the scope is undone and the transaction goes on, and a
  generated schema checks a foreign key before the INSERT.
"""

import asyncio
import enum
import json
import math
import uuid
from contextlib import asynccontextmanager
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal

import httpx
import pydantic
import pytest
from fastapi import FastAPI
from sqlalchemy import (
    JSON,
    CheckConstraint,
    DateTime,
    Enum,
    ForeignKey,
    String,
    and_,
    create_engine,
    select,
    text,
    type_coerce,
)
from sqlalchemy.dialects import postgresql
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.orm import Mapped, mapped_column, relationship, sessionmaker

import fastapi_restly as fr
from fastapi_restly._integrity import _build_integrity_detail

from .._models import SharedBase
from .conftest import PG_URL

# This module is only imported when the subtree is collected, which conftest
# gates on a PostgreSQL URL, so PG_URL is always set here. The read tests reuse
# this one module-level async engine across the sync TestClient's per-request
# event loops; that is safe on psycopg 3 (its async I/O binds to the running
# loop per wait) but would need a per-test engine on a loop-bound driver.
_sync_engine = create_engine(PG_URL)
_async_engine = create_async_engine(PG_URL)
_make_session = sessionmaker(bind=_sync_engine, expire_on_commit=False)
_async_make_session = async_sessionmaker(bind=_async_engine, expire_on_commit=False)

# Configure both legs on psycopg: the query tests drive the async app, and the
# cross-session sharing test needs a sync and an async factory on one DBAPI.
fr.configure(make_session=_make_session, async_make_session=_async_make_session)

_app = FastAPI()


class PgWord(fr.IDMixin, SharedBase):
    name: Mapped[str]
    code: Mapped[str | None] = mapped_column(String(3), default=None)


class PgWordSchema(fr.IDSchema):
    name: str
    code: str | None = None


class PgRanked(fr.IDMixin, SharedBase):
    label: Mapped[str]
    score: Mapped[int | None] = mapped_column(default=None)


class PgRankedSchema(fr.IDSchema):
    label: str
    score: int | None = None


class PgPaged(fr.IDMixin, SharedBase):
    label: Mapped[str]
    bucket: Mapped[int]


class PgPagedSchema(fr.IDSchema):
    label: str
    bucket: int


class PgDoc(fr.IDMixin, SharedBase):
    title: Mapped[str]
    # sqlalchemy.JSON is ``json`` on PostgreSQL, not ``jsonb``
    data: Mapped[dict] = mapped_column(JSON, default_factory=dict)


class PgDocSchema(fr.IDSchema):
    title: str
    data: dict = {}


class PgLabelled(fr.IDMixin, SharedBase):
    # a native ENUM type on PostgreSQL
    status: Mapped[str] = mapped_column(
        Enum("draft", "published", name="pg_labelled_status")
    )


class PgLabelledSchema(fr.IDSchema):
    status: str


class PgRichColor(enum.Enum):
    red = "red"


class PgRich(fr.IDMixin, SharedBase):
    # text columns, with fields of other types
    url: Mapped[str]
    ip: Mapped[str]
    token: Mapped[str]
    color: Mapped[str]
    day: Mapped[str]
    at: Mapped[str]
    moment: Mapped[str]
    span: Mapped[str]
    amount: Mapped[str]
    count: Mapped[str]
    flag: Mapped[str]


class PgRichSchema(fr.IDSchema):
    url: pydantic.HttpUrl
    ip: pydantic.IPvAnyAddress
    token: uuid.UUID
    color: PgRichColor
    day: date
    at: time
    moment: datetime
    span: timedelta
    amount: Decimal
    count: int
    flag: bool


class PgShared(fr.IDMixin, SharedBase):
    name: Mapped[str]


class PgSharedSchema(fr.IDSchema):
    name: str


# Write-path models. Each carries a database constraint whose violation only
# raises a psycopg error (with a real SQLSTATE + diag) on PostgreSQL; SQLite
# either enforces it through a different, string-only error path or -- for
# foreign keys -- does not enforce it at all by default.
class PgUnique(fr.IDMixin, SharedBase):
    code: Mapped[str] = mapped_column(unique=True)


class PgUniqueSchema(fr.IDSchema):
    code: str


class PgParent(fr.IDMixin, SharedBase):
    name: Mapped[str]  # NOT NULL, reused for the not-null violation


class PgNullable(fr.IDMixin, SharedBase):
    # each type in a filter that keeps NULL, which has its own SQL
    name: Mapped[str]
    count: Mapped[int | None]
    label: Mapped[str | None]
    day: Mapped[date | None]
    moment: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    token: Mapped[uuid.UUID | None]
    flag: Mapped[bool | None]
    amount: Mapped[Decimal | None]
    status: Mapped[str | None] = mapped_column(
        Enum("draft", "published", name="pg_nullable_status")
    )
    parent_id: Mapped[int | None] = mapped_column(ForeignKey(PgParent.id))
    parent: Mapped[PgParent | None] = relationship()


class PgParentSchema(fr.IDSchema):
    name: str


class PgNullableSchema(fr.IDSchema):
    name: str
    count: int | None = None
    label: str | None = None
    day: date | None = None
    moment: datetime | None = None
    token: uuid.UUID | None = None
    flag: bool | None = None
    amount: Decimal | None = None
    status: str | None = None
    parent_id: int | None = None
    parent: fr.ReadOnly[PgParentSchema | None] = None


class PgChild(fr.IDMixin, SharedBase):
    # A plain scalar FK (no fr.MustExist), so existence is not pre-validated in
    # the app and the insert reaches the database constraint.
    parent_id: Mapped[int] = mapped_column(ForeignKey(PgParent.id))


class PgChildSchema(fr.IDSchema):
    parent_id: int


class PgShelved(fr.IDMixin, SharedBase):
    # a reference that Restly checks before the insert
    parent_id: Mapped[int | None] = mapped_column(ForeignKey(PgParent.id), default=None)


class PgShelvedSchema(fr.IDSchema):
    parent_id: fr.MustExist[int, PgParent] | None = None


class PgKeyed(SharedBase):
    # a UUID key: the id of fr.IDSchema has the type Any
    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default_factory=uuid.uuid4)
    name: Mapped[str] = mapped_column(default="")


class PgKeyedSchema(fr.IDSchema):
    name: str = ""


class PgChecked(fr.IDMixin, SharedBase):
    amount: Mapped[int]
    __table_args__ = (CheckConstraint("amount >= 0", name="pg_checked_amount_nonneg"),)


class PgCheckedSchema(fr.IDSchema):
    amount: int


class PgMeeting(fr.IDMixin, SharedBase):
    name: Mapped[str]
    # a column without a time zone
    starts_at: Mapped[datetime] = mapped_column(DateTime())
    # a column with a time zone, from fr.ModelDefaults
    ends_at: Mapped[datetime]
    # a time zone only on PostgreSQL, from a variant
    held_at: Mapped[datetime | None] = mapped_column(
        DateTime().with_variant(postgresql.TIMESTAMP(timezone=True), "postgresql"),
        default=None,
    )


class PgMeetingSchema(fr.IDSchema):
    name: str
    starts_at: datetime
    ends_at: datetime
    held_at: datetime | None = None


class PgSpan(fr.IDMixin, SharedBase):
    name: Mapped[str]
    # a native INTERVAL on PostgreSQL, with a generated schema
    duration: Mapped[timedelta]


class PgAddress(pydantic.BaseModel):
    street: str
    number: int = 0


class PgShop(fr.IDMixin, SharedBase):
    name: Mapped[str]
    # jsonb, with a generated schema
    address: Mapped[PgAddress] = mapped_column(fr.models.PydanticJSONB(PgAddress))
    # json, the default, and SQL NULL for None
    old_address: Mapped[PgAddress | None] = mapped_column(
        fr.models.PydanticJSON(PgAddress, none_as_null=True), default=None
    )


class PgSeries(fr.IDMixin, SharedBase):
    points: Mapped[list[float]] = mapped_column(fr.models.PydanticJSONB(list[float]))


class PgTeam(fr.IDMixin, SharedBase):
    name: Mapped[str]
    members: Mapped[list["PgMember"]] = relationship(
        cascade="all, delete-orphan", order_by="PgMember.id", default_factory=list
    )


class PgMember(fr.IDMixin, SharedBase):
    name: Mapped[str]
    team_id: Mapped[int] = mapped_column(ForeignKey(PgTeam.id))
    left: Mapped[bool] = mapped_column(default=False)
    notes: Mapped[list["PgNote"]] = relationship(
        cascade="all, delete-orphan",
        order_by="PgNote.id",
        back_populates="member",
        default_factory=list,
    )


class PgNote(fr.IDMixin, SharedBase):
    text: Mapped[str]
    member_id: Mapped[int] = mapped_column(ForeignKey(PgMember.id))
    private: Mapped[bool] = mapped_column(default=False)
    member: Mapped[PgMember | None] = relationship(
        back_populates="notes", default=None, init=False
    )


class PgMemberClauses(fr.ClauseNamespace):
    model = PgMember
    default_scope = fr.where_clause(PgMember.left.is_(False))


class PgNoteClauses(fr.ClauseNamespace):
    model = PgNote
    default_scope = fr.where_clause(PgNote.private.is_(False))


class PgNoteRead(fr.IDSchema):
    text: fr.ReadOnly[str]


class PgMemberRead(fr.IDSchema):
    name: fr.ReadOnly[str]
    notes: fr.ReadOnly[list[PgNoteRead]] = []


class PgTeamSchema(fr.IDSchema):
    name: str
    members: fr.ReadOnly[list[PgMemberRead]] = []


class PgMemberSchema(fr.IDSchema):
    name: str
    team_id: fr.MustExist[int, PgTeam]
    left: bool = False


@fr.include_view(_app)
class PgTeamView(fr.AsyncRestView):
    prefix = "/teams"
    model = PgTeam
    schema = PgTeamSchema


@fr.include_view(_app)
class PgMemberView(fr.AsyncRestView):
    prefix = "/members"
    model = PgMember
    schema = PgMemberSchema


@fr.include_view(_app)
class PgAllMembersView(fr.AsyncRestView):
    prefix = "/all-members"
    model = PgMember
    schema = PgMemberSchema
    scope = fr.clauses.UNSCOPED


@fr.include_view(_app)
class PgAllNotesView(fr.AsyncRestView):
    """A generated schema: ``member_id`` gets the check of ``fr.MustExist``."""

    prefix = "/all-notes"
    model = PgNote
    schema = fr.schemas.ALL_COLUMNS
    scope = fr.clauses.UNSCOPED


@fr.include_view(_app)
class PgWordView(fr.AsyncRestView):
    prefix = "/words"
    model = PgWord
    schema = PgWordSchema


@fr.include_view(_app)
class PgRankedView(fr.AsyncRestView):
    prefix = "/ranked"
    model = PgRanked
    schema = PgRankedSchema


@fr.include_view(_app)
class PgRankedByDatabaseView(fr.AsyncRestView):
    prefix = "/ranked-by-database"
    model = PgRanked
    schema = PgRankedSchema
    sort_nulls = None


@fr.include_view(_app)
class PgRankedFirstView(fr.RestView):
    prefix = "/sync/ranked-first"
    model = PgRanked
    schema = PgRankedSchema
    sort_nulls = "first"


@fr.include_view(_app)
class PgPagedView(fr.AsyncRestView):
    prefix = "/paged"
    model = PgPaged
    schema = PgPagedSchema


@fr.include_view(_app)
class PgOffsetPagedView(fr.AsyncRestView):
    prefix = "/offset-paged"
    model = PgPaged
    schema = PgPagedSchema
    pagination = fr.OffsetPagination()


@fr.include_view(_app)
class PgNullableParentView(fr.AsyncRestView):
    prefix = "/nullable-parents"
    model = PgParent
    schema = PgParentSchema


@fr.include_view(_app)
class PgNullableView(fr.AsyncRestView):
    prefix = "/nullable"
    model = PgNullable
    schema = PgNullableSchema
    include_filters = ("*", "parent.*")


@fr.include_view(_app)
class PgRichView(fr.AsyncRestView):
    prefix = "/rich"
    model = PgRich
    schema = PgRichSchema


@fr.include_view(_app)
class PgDocView(fr.AsyncRestView):
    prefix = "/docs"
    model = PgDoc
    schema = PgDocSchema


@fr.include_view(_app)
class PgDocAdminView(fr.views.AsyncReactAdminView):
    prefix = "/admin/docs"
    model = PgDoc
    schema = PgDocSchema


@fr.include_view(_app)
class PgDocSyncView(fr.RestView):
    prefix = "/sync/docs"
    model = PgDoc
    schema = PgDocSchema


@fr.include_view(_app)
class PgDocSyncAdminView(fr.views.ReactAdminView):
    prefix = "/sync/admin/docs"
    model = PgDoc
    schema = PgDocSchema


@fr.include_view(_app)
class PgLabelledView(fr.AsyncRestView):
    prefix = "/labelled"
    model = PgLabelled
    schema = PgLabelledSchema


@fr.include_view(_app)
class PgLabelledAdminView(fr.views.AsyncReactAdminView):
    prefix = "/admin/labelled"
    model = PgLabelled
    schema = PgLabelledSchema


@fr.include_view(_app)
class PgUniqueView(fr.AsyncRestView):
    prefix = "/unique"
    model = PgUnique
    schema = PgUniqueSchema


@fr.include_view(_app)
class PgChildView(fr.AsyncRestView):
    prefix = "/children"
    model = PgChild
    schema = PgChildSchema


@fr.include_view(_app)
class PgCheckedView(fr.AsyncRestView):
    prefix = "/checked"
    model = PgChecked
    schema = PgCheckedSchema


@fr.include_view(_app)
class PgMeetingView(fr.AsyncRestView):
    prefix = "/meetings"
    model = PgMeeting
    schema = PgMeetingSchema


@fr.include_view(_app)
class PgMeetingAdminView(fr.views.AsyncReactAdminView):
    prefix = "/admin/meetings"
    model = PgMeeting
    schema = PgMeetingSchema


@fr.include_view(_app)
class PgSpanView(fr.AsyncRestView):
    prefix = "/spans"
    model = PgSpan
    schema = fr.schemas.ALL_COLUMNS


@fr.include_view(_app)
class PgShopView(fr.AsyncRestView):
    prefix = "/shops"
    model = PgShop
    schema = fr.schemas.ALL_COLUMNS


@fr.include_view(_app)
class PgShelvedView(fr.AsyncRestView):
    prefix = "/shelved"
    model = PgShelved
    schema = PgShelvedSchema


@fr.include_view(_app)
class PgKeyedView(fr.AsyncRestView):
    prefix = "/keyed"
    model = PgKeyed
    schema = PgKeyedSchema


_MODELS = [
    PgNullable,
    PgRich,
    PgWord,
    PgRanked,
    PgPaged,
    PgDoc,
    PgLabelled,
    PgShared,
    PgUnique,
    PgParent,
    PgChild,
    PgChecked,
    PgMeeting,
    PgSpan,
    PgShelved,
    PgKeyed,
    PgShop,
    PgSeries,
    PgTeam,
    PgMember,
    PgNote,
]


def _seed() -> None:
    with _make_session() as session:
        # LIKE/ILIKE fixtures: capitalised ASCII and non-ASCII so a lowercase
        # search only matches through case folding, never a plain substring.
        session.add_all([PgWord(name=n) for n in ("Alice", "Oxford", "Öland")])
        # NULL-ordering fixture: non-null scores out of order, with holes.
        session.add_all(
            [
                PgRanked(label="a", score=10),
                PgRanked(label="b", score=None),
                PgRanked(label="c", score=5),
                PgRanked(label="d", score=None),
                PgRanked(label="e", score=20),
            ]
        )
        # Pagination fixture: five rows sharing one sort key.
        session.add_all([PgPaged(label=f"p{i}", bucket=7) for i in range(5)])
        # json fixture: three rows, more than one page of two.
        session.add_all([PgDoc(title=f"d{n}", data={"n": n}) for n in range(3)])
        session.add_all([PgLabelled(status=s) for s in ("draft", "published")])
        session.commit()


@pytest.fixture(scope="session", autouse=True)
def _pg_schema():
    """Build this module's tables once, seed them, and drop them afterwards.

    Only this module's tables are touched (``tables=``), so a shared registry or
    a leftover from an interrupted run cannot bleed in, and ``drop_all`` first
    clears any table left behind on the persistent server.
    """
    tables = [model.__table__ for model in _MODELS]
    metadata = SharedBase.metadata
    metadata.drop_all(_sync_engine, tables=tables)
    metadata.create_all(_sync_engine, tables=tables)
    _seed()
    try:
        yield
    finally:
        metadata.drop_all(_sync_engine, tables=tables)
        _sync_engine.dispose()
        asyncio.run(_async_engine.dispose())


@pytest.fixture
def restly_app() -> FastAPI:
    """The app ``restly_client`` wraps."""
    return _app


def _names(response) -> list[str]:
    return sorted(row["name"] for row in response.json()["data"])


def _labels(response) -> list[str]:
    return [row["label"] for row in response.json()["data"]]


def test_a_text_column_takes_the_text_that_a_response_shows(restly_client):
    """PostgreSQL has no ``=`` for text and a number, a UUID or a date, so
    each of these filters was a 500. Several fields could not even be stored."""
    body = {
        "url": "https://a.example",
        "ip": "10.0.0.1",
        "token": "00000000-0000-0000-0000-000000000001",
        "color": "red",
        "day": "2026-01-02",
        "at": "03:04:05",
        "moment": "2026-01-02T03:04:05Z",
        "span": "PT1H",
        "amount": "1.50",
        "count": 7,
        "flag": True,
    }
    row = restly_client.post("/rich", json=body, assert_status_code=201).json()
    for name in body:
        found = restly_client.get("/rich", params={name: row[name]}).json()
        assert [item["id"] for item in found["data"]] == [row["id"]], name


def test_ne_and_not_in_keep_a_row_with_null(restly_client):
    """PostgreSQL has to find the type of the value in ``IS DISTINCT FROM`` too,
    on every type of column. Each row has a value or NULL in each column."""
    values = {
        "count": ("5", "6"),
        "label": ("a", "b"),
        "day": ("2026-01-02", "2026-01-03"),
        "moment": ("2026-01-02T03:04:05Z", "2026-01-03T03:04:05Z"),
        "token": (
            "00000000-0000-0000-0000-000000000001",
            "00000000-0000-0000-0000-000000000002",
        ),
        "flag": ("true", "false"),
        "amount": ("1.5", "2.5"),
        "status": ("draft", "published"),
    }
    parent = restly_client.post(
        "/nullable-parents", json={"name": "acme"}, assert_status_code=201
    ).json()
    restly_client.post(
        "/nullable",
        json={
            "name": "first",
            "parent_id": parent["id"],
            **{key: pair[0] for key, pair in values.items()},
        },
        assert_status_code=201,
    )
    restly_client.post("/nullable", json={"name": "none"}, assert_status_code=201)

    def found(**params: str) -> list[str]:
        rows = restly_client.get("/nullable", params=params).json()["data"]
        return sorted(row["name"] for row in rows)

    for key, (same, other) in values.items():
        assert found(**{f"{key}__ne": same}) == ["none"], key
        assert found(**{f"{key}__ne": other}) == ["first", "none"], key
        assert found(**{f"{key}__not_in": f"{same},{other}"}) == ["none"], key
        assert found(**{f"{key}__not_in": other}) == ["first", "none"], key

    assert found(**{"parent.name__ne": "acme"}) == ["none"]
    assert found(**{"parent.name__not_in": "acme,b"}) == ["none"]
    assert found(**{"parent.id__isnull": "true"}) == ["none"]
    assert found(**{"parent.name": "acme"}) == ["first"]


def test_icontains_folds_ascii_case(restly_client):
    assert _names(restly_client.get("/words/?name__icontains=ali")) == ["Alice"]


def test_icontains_folds_non_ascii_case(restly_client):
    # ILIKE folds Ö <-> ö through the database collation -- impossible on SQLite,
    # whose ASCII-only lower() leaves the umlaut untouched. The fold is
    # LC_CTYPE-dependent; it holds on the postgres:17 image's UTF-8 default (and
    # would fail loudly, not silently, on a C-locale database).
    response = restly_client.get("/words/", params={"name__icontains": "öl"})
    assert _names(response) == ["Öland"]


def test_a_value_outside_the_labels_of_a_native_enum_is_a_client_error(restly_client):
    response = restly_client.get("/labelled/", params={"status": "draft"})
    assert [row["status"] for row in response.json()["data"]] == ["draft"]
    response = restly_client.get(
        "/labelled/", params={"status": "bogus"}, assert_status_code=422
    )
    assert response.json()["detail"][0]["msg"] == "Use one of: draft, published."
    restly_client.get("/labelled/?status__icontains=dr", assert_status_code=422)
    response = restly_client.get(
        "/admin/labelled/",
        params={"filter": '{"status": "bogus"}'},
        assert_status_code=400,
    )
    assert response.json()["detail"] == (
        "Invalid filter value for 'status': 'bogus'. Use one of: draft, published."
    )


def test_nulls_come_last_in_both_directions_by_default(restly_client):
    # Non-nulls ascend (5, 10, 20) or descend, then the NULL rows follow,
    # ordered by the id tiebreak.
    assert _labels(restly_client.get("/ranked/?sort=score")) == [
        "c",
        "a",
        "e",
        "b",
        "d",
    ]
    assert _labels(restly_client.get("/ranked/?sort=-score")) == [
        "e",
        "a",
        "c",
        "b",
        "d",
    ]


def test_nulls_come_first_in_both_directions(restly_client):
    assert _labels(restly_client.get("/sync/ranked-first/?sort=score")) == [
        "b",
        "d",
        "c",
        "a",
        "e",
    ]
    assert _labels(restly_client.get("/sync/ranked-first/?sort=-score")) == [
        "b",
        "d",
        "e",
        "a",
        "c",
    ]


def test_null_ordering_of_the_database(restly_client):
    # PostgreSQL default: ascending sorts NULLs last, descending first.
    assert _labels(restly_client.get("/ranked-by-database/?sort=score")) == [
        "c",
        "a",
        "e",
        "b",
        "d",
    ]
    assert _labels(restly_client.get("/ranked-by-database/?sort=-score")) == [
        "b",
        "d",
        "e",
        "a",
        "c",
    ]


def test_pagination_is_stable_under_duplicate_sort_keys(restly_client):
    # Every row shares bucket=7, so without the id tiebreak PostgreSQL could
    # skip or repeat rows across pages. Paging must return each row exactly once.
    seen: list[int] = []
    for page in (1, 2, 3):
        payload = restly_client.get(
            f"/paged/?sort=bucket&page_size=2&page={page}"
        ).json()
        seen.extend(row["id"] for row in payload["data"])
    assert len(seen) == 5
    assert len(set(seen)) == 5
    # The id tiebreak makes the page order deterministic (ascending id).
    assert seen == sorted(seen)


def test_limit_and_offset_are_stable_under_duplicate_sort_keys(restly_client):
    seen: list[int] = []
    for offset in (0, 2, 4):
        payload = restly_client.get(
            f"/offset-paged/?sort=bucket&limit=2&offset={offset}"
        ).json()
        assert payload["total_count"] == 5
        seen.extend(row["id"] for row in payload["data"])
    assert len(seen) == 5
    assert seen == sorted(seen)


def test_the_largest_offset_reaches_the_database(restly_client):
    # The bound in the list params says that PostgreSQL takes this offset, with
    # any limit next to it.
    payload = restly_client.get(
        f"/offset-paged/?sort=bucket&limit=1000&offset={2**63 - 1}"
    ).json()
    assert (payload["data"], payload["total_count"]) == ([], 5)


def test_the_doc_column_is_json_not_jsonb():
    with _sync_engine.connect() as conn:
        data_type = conn.scalar(
            text(
                "SELECT data_type FROM information_schema.columns "
                "WHERE table_name = 'pg_doc' AND column_name = 'data'"
            )
        )
    assert data_type == "json"


@pytest.mark.parametrize("prefix", ["/docs", "/sync/docs"])
def test_paginated_list_of_a_json_model(restly_client, prefix):
    # The count ran DISTINCT over every column, and PostgreSQL has no equality
    # operator for json, so this list failed with a ProgrammingError.
    payload = restly_client.get(f"{prefix}/", params={"page_size": 2}).json()
    assert payload["total_count"] == 3
    assert [doc["data"] for doc in payload["data"]] == [{"n": 0}, {"n": 1}]


@pytest.mark.parametrize("prefix", ["/admin/docs", "/sync/admin/docs"])
def test_react_admin_list_of_a_json_model(restly_client, prefix):
    response = restly_client.get(f"{prefix}/", params={"range": "[0,1]"})
    assert response.status_code == 200, response.text
    assert response.headers["content-range"] == "items 0-1/3"


def test_a_json_column_is_no_sort_key(restly_client):
    """PostgreSQL's json type has no order, so a sort on it failed with a 500
    on every request. The column is no sort key: the generated list params
    answer 422 and the react-admin view 400."""
    restly_client.get("/docs/", params={"sort": "data"}, assert_status_code=422)
    response = restly_client.get(
        "/admin/docs/", params={"sort": '["data","ASC"]'}, assert_status_code=400
    )
    assert response.json()["detail"] == "Unknown sort key: 'data'"


@pytest.mark.asyncio
async def test_psycopg_cross_session_sharing(restly_session, restly_async_session):
    """The documented psycopg sharing: async session runs over the sync fixture's
    pinned connection, so writes cross between them within one test and roll back
    at teardown. This path does not exist on SQLite.
    """
    # Write through the async session; commit releases its savepoint onto the
    # shared connection.
    restly_async_session.add(PgShared(name="from_async"))
    await restly_async_session.commit()

    # The sync fixture session, on the same pinned connection, sees it.
    from_sync_view = restly_session.execute(select(PgShared.name)).scalars().all()
    assert "from_async" in from_sync_view

    # And the reverse: a sync write is visible to the async session.
    restly_session.add(PgShared(name="from_sync"))
    restly_session.commit()
    result = await restly_async_session.execute(select(PgShared.name))
    assert set(result.scalars().all()) == {"from_async", "from_sync"}


# ---------------------------------------------------------------------------
# Write path
# ---------------------------------------------------------------------------
#
# The read tests above run over a committed seed, but the most dialect-divergent
# behaviour is on writes: a real constraint violation on PostgreSQL raises a
# psycopg error whose SQLSTATE and ``diag`` drive the 409 detail. Until now the
# only "postgres" in the suite fabricated that error shape
# (``SimpleNamespace(pgcode=..., diag=...)``) and never touched a server, so
# nothing proved psycopg actually produces it. These tests drive the app's
# create endpoint against real constraints and assert the end-to-end 409, under
# the savepoint fixtures so every write rolls back. They use an async HTTP
# client because RestlyTestClient is sync and cannot share the async fixture's
# pinned connection.


@asynccontextmanager
async def _async_client():
    transport = httpx.ASGITransport(app=_app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        yield client


# The assertions below check the exact *classified* detail, not a substring of
# the raw driver text. The raw psycopg message also contains "unique" etc., so a
# substring check would pass even when the classifier degrades to the generic
# fallback -- the very psycopg3 `sqlstate`-vs-`pgcode` bug this leg surfaced.


@pytest.mark.asyncio
async def test_unique_violation_returns_409(restly_async_session):
    async with _async_client() as client:
        first = await client.post("/unique/", json={"code": "dup"})
        assert first.status_code == 201
        conflict = await client.post("/unique/", json={"code": "dup"})
    assert conflict.status_code == 409
    assert conflict.json()["detail"] == "Unique constraint violated: pg_unique_code_key"


@pytest.mark.asyncio
async def test_session_recovers_after_integrity_conflict(restly_async_session):
    """A 409 leaves the connection usable for the next request.

    On PostgreSQL an IntegrityError aborts the transaction; without a rollback the
    next statement raises InFailedSqlTransaction and the follow-up request would
    500. The framework rolls the per-request session back at request end (here, to
    its savepoint), so a distinct valid POST after the conflict still succeeds.
    This recovery is invisible on SQLite, which has no failed-transaction state.
    """
    async with _async_client() as client:
        assert (await client.post("/unique/", json={"code": "rec"})).status_code == 201
        conflict = await client.post("/unique/", json={"code": "rec"})
        assert conflict.status_code == 409
        # The real assertion: the connection recovered from the aborted insert, so
        # a distinct valid row still goes in on the same request flow.
        recovered = await client.post("/unique/", json={"code": "rec-2"})
        assert recovered.status_code == 201
        listed = await client.get("/unique/")
    assert listed.status_code == 200
    # Only the two successful writes survive; the conflicting insert left nothing.
    assert sorted(row["code"] for row in listed.json()["data"]) == ["rec", "rec-2"]


@pytest.mark.asyncio
async def test_foreign_key_violation_returns_409(restly_async_session):
    # SQLite does not enforce foreign keys by default, so this path only fires on
    # PostgreSQL. No parent row exists, so the insert violates the FK.
    async with _async_client() as client:
        response = await client.post("/children/", json={"parent_id": 999999})
    assert response.status_code == 409
    detail = response.json()["detail"]
    assert detail == "Foreign key constraint violated: pg_child_parent_id_fkey"


@pytest.mark.asyncio
async def test_check_constraint_violation_returns_409(restly_async_session):
    async with _async_client() as client:
        response = await client.post("/checked/", json={"amount": -1})
    assert response.status_code == 409
    detail = response.json()["detail"]
    assert detail == "Check constraint violated: pg_checked_amount_nonneg"


@pytest.mark.asyncio
async def test_not_null_violation_detail_from_real_error(restly_async_session):
    # PgParent has no registered view on purpose: a NOT NULL column becomes a
    # required request field, so any app path would 422 before the database sees
    # the NULL. Drive the violation through the session instead, to confirm the
    # real psycopg error carries the SQLSTATE and column the classifier
    # (unit-tested with a fabricated error) expects.
    restly_async_session.add(PgParent(name=None))  # type: ignore[arg-type]
    with pytest.raises(IntegrityError) as excinfo:
        await restly_async_session.flush()
    assert excinfo.value.orig.sqlstate == "23502"  # type: ignore[union-attr]
    detail = _build_integrity_detail(excinfo.value)
    assert detail == "Not-null constraint violated on column 'name'"


# ---------------------------------------------------------------------------
# A time without an offset is UTC. psycopg leaves the time zone to
# PostgreSQL, which reads such a time in the time zone of the session.
# ---------------------------------------------------------------------------


async def _set_session_time_zone(session, name: str) -> None:
    """Give the pinned connection of the test another time zone, until the
    rollback at the end of the test."""
    await session.execute(text(f"SET LOCAL TIME ZONE '{name}'"))
    await session.commit()


@pytest.mark.asyncio
async def test_a_body_time_without_an_offset_is_utc_on_psycopg(restly_async_session):
    await _set_session_time_zone(restly_async_session, "America/New_York")
    async with _async_client() as client:
        created = await client.post(
            "/meetings/",
            json={
                "name": "standup",
                "starts_at": "2024-01-01T09:30:00",
                "ends_at": "2024-01-01T09:45:00",
            },
        )
        listed = await client.get(
            "/meetings/",
            params={
                "ends_at__gte": "2024-01-01T09:45:00",
                "ends_at__lte": "2024-01-01T09:45:00",
            },
        )
    assert created.status_code == 201, created.text
    ends_at = datetime.fromisoformat(created.json()["ends_at"])
    assert ends_at == datetime(2024, 1, 1, 9, 45, tzinfo=timezone.utc)
    assert created.json()["starts_at"] == "2024-01-01T09:30:00"
    assert [row["name"] for row in listed.json()["data"]] == ["standup"]


@pytest.mark.asyncio
async def test_a_time_with_an_offset_is_utc_for_a_column_without_one_on_psycopg(
    restly_async_session,
):
    await _set_session_time_zone(restly_async_session, "America/New_York")
    async with _async_client() as client:
        for name, starts_at in [
            ("early", "2024-01-01T08:30:00Z"),
            ("late", "2024-01-01T10:30:00+01:00"),
        ]:
            created = await client.post(
                "/meetings/",
                json={
                    "name": name,
                    "starts_at": starts_at,
                    "ends_at": "2024-01-01T12:00:00Z",
                },
            )
            assert created.status_code == 201, created.text
        with_offset = await client.get(
            "/meetings/", params={"starts_at__gte": "2024-01-01T10:15:00+01:00"}
        )
        without_offset = await client.get(
            "/meetings/", params={"starts_at__gte": "2024-01-01T09:15:00"}
        )
    assert created.json()["starts_at"] == "2024-01-01T09:30:00"
    assert [row["name"] for row in with_offset.json()["data"]] == ["late"]
    assert [row["name"] for row in without_offset.json()["data"]] == ["late"]


@pytest.mark.asyncio
async def test_a_type_with_a_variant_keeps_the_offset_on_psycopg(restly_async_session):
    """The variant stores a time zone on PostgreSQL, where the type itself has
    none. Restly passes the time on with its offset, so PostgreSQL stores the
    right moment, whatever the time zone of the session."""
    await _set_session_time_zone(restly_async_session, "America/New_York")
    async with _async_client() as client:
        created = await client.post(
            "/meetings/",
            json={
                "name": "standup",
                "starts_at": "2024-01-01T09:30:00",
                "ends_at": "2024-01-01T09:45:00Z",
                "held_at": "2024-01-01T10:30:00+01:00",
            },
        )
    assert created.status_code == 201, created.text
    held_at = datetime.fromisoformat(created.json()["held_at"])
    assert held_at == datetime(2024, 1, 1, 9, 30, tzinfo=timezone.utc)


@pytest.mark.asyncio
async def test_a_time_out_of_range_in_utc_is_a_client_error_on_psycopg(
    restly_async_session,
):
    """psycopg sends a time with an offset as it is, and PostgreSQL stores a
    year after 9999, which Python cannot read back. Restly rejects the time
    first."""
    late = "9999-12-31T23:30:00-01:00"
    async with _async_client() as client:
        created = await client.post(
            "/meetings/",
            json={"name": "late", "starts_at": "2024-01-01T09:30:00", "ends_at": late},
        )
        listed = await client.get("/meetings/", params={"ends_at__gte": late})
    assert created.status_code == 422, created.text
    assert listed.status_code == 422, listed.text


@pytest.mark.asyncio
async def test_a_react_admin_filter_time_is_utc_on_psycopg(restly_async_session):
    await _set_session_time_zone(restly_async_session, "America/New_York")

    async def names(client: httpx.AsyncClient, **filter_: str) -> list[str]:
        params = {"filter": json.dumps(filter_)}
        response = await client.get("/admin/meetings/", params=params)
        assert response.status_code == 200, response.text
        return [row["name"] for row in response.json()]

    async with _async_client() as client:
        created = await client.post(
            "/meetings/",
            json={
                "name": "standup",
                "starts_at": "2024-01-01T09:30:00Z",
                "ends_at": "2024-01-01T09:45:00Z",
            },
        )
        assert created.status_code == 201, created.text
        assert await names(client, starts_at="2024-01-01T10:30:00+01:00") == ["standup"]
        assert await names(client, ends_at="2024-01-01T09:45:00") == ["standup"]


@pytest.mark.asyncio
async def test_a_value_that_does_not_fit_its_column_is_a_client_error_on_psycopg(
    restly_async_session,
):
    """PostgreSQL refuses a number beyond an INTEGER, a NUL character in
    text, and stored text longer than a VARCHAR(n), with a data error, which
    was a 500. Restly checks each value against its column first. A reference
    that cannot fit names no row. A filter compares text of any length."""
    async with _async_client() as client:
        responses = {
            "filter": await client.get("/ranked/", params={"score": str(2**31)}),
            "in": await client.get("/ranked/", params={"score__in": f"1,{2**40}"}),
            "path": await client.get(f"/ranked/{2**31}"),
            "body": await client.post("/children/", json={"parent_id": 2**31}),
            "reference": await client.post("/shelved/", json={"parent_id": 2**40}),
            "nul": await client.get("/words/", params={"name": "a\x00b"}),
            "nul contains": await client.get(
                "/words/", params={"name__icontains": "a\x00b"}
            ),
            "nul body": await client.post("/words/", json={"name": "a\x00b"}),
            "long body": await client.post(
                "/words/", json={"name": "a", "code": "abcd"}
            ),
            "long filter": await client.get("/words/", params={"code": "abcd"}),
            "id text": await client.get("/ranked/", params={"id": "abc"}),
            "id range": await client.get("/ranked/", params={"id": str(2**31)}),
            "uuid text": await client.get("/keyed/", params={"id": "nope"}),
        }
    assert {name: response.status_code for name, response in responses.items()} == {
        "filter": 422,
        "in": 422,
        "path": 422,
        "body": 422,
        "reference": 404,
        "nul": 422,
        "nul contains": 422,
        "nul body": 422,
        "long body": 422,
        "long filter": 200,
        "id text": 422,
        "id range": 422,
        "uuid text": 422,
    }


@pytest.mark.asyncio
async def test_an_id_filter_on_a_uuid_key_on_psycopg(restly_async_session):
    """The id of fr.IDSchema has the type Any, so a filter on it gives the
    value the Python type of the key column."""
    async with _async_client() as client:
        made = [(await client.post("/keyed/", json={"name": n})).json() for n in "ab"]
        one = await client.get("/keyed/", params={"id": made[0]["id"]})
        both = await client.get(
            "/keyed/", params={"id__in": ",".join(row["id"] for row in made)}
        )
    assert [row["name"] for row in one.json()["data"]] == ["a"]
    assert sorted(row["name"] for row in both.json()["data"]) == ["a", "b"]


@pytest.mark.asyncio
async def test_a_timedelta_column_is_a_native_interval_on_psycopg(restly_async_session):
    """A generated schema gives an ``Interval`` column a ``timedelta`` field.
    On PostgreSQL the column is a native ``INTERVAL``, and its range filters
    compare durations."""
    assert str(PgSpan.__table__.c.duration.type.compile(postgresql.dialect())) == (
        "INTERVAL"
    )
    async with _async_client() as client:
        for name, duration in [("long", "PT1H30M"), ("short", "PT10M")]:
            created = await client.post(
                "/spans/", json={"name": name, "duration": duration}
            )
            assert created.status_code == 201, created.text
        listed = await client.get("/spans/", params={"duration__gte": "PT1H"})
    assert listed.status_code == 200, listed.text
    assert [(row["name"], row["duration"]) for row in listed.json()["data"]] == [
        ("long", "PT1H30M")
    ]


def test_pydantic_json_is_json_and_pydantic_jsonb_is_jsonb():
    with _sync_engine.connect() as conn:
        rows = conn.execute(
            text(
                "SELECT column_name, data_type FROM information_schema.columns "
                "WHERE table_name = 'pg_shop' AND column_name LIKE '%address'"
            )
        )
        assert dict(rows.all()) == {"address": "jsonb", "old_address": "json"}


@pytest.mark.asyncio
async def test_a_json_document_reads_back_as_its_type_on_psycopg(restly_async_session):
    """The view writes the validated document, and a list reads it back. A
    count of a paginated list works with the ``json`` column too."""
    async with _async_client() as client:
        for name, street in [("one", "Main"), ("two", "Dock")]:
            created = await client.post(
                "/shops/", json={"name": name, "address": {"street": street}}
            )
            assert created.status_code == 201, created.text
        moved = await client.patch(
            f"/shops/{created.json()['id']}",
            json={"old_address": {"street": "Dock", "number": 2}},
        )
        assert moved.status_code == 200, moved.text
        listed = await client.get("/shops/", params={"page_size": 1})
    assert listed.status_code == 200, listed.text
    assert listed.json()["total_count"] == 2
    assert listed.json()["data"][0]["address"] == {"street": "Main", "number": 0}

    rows = await restly_async_session.execute(
        select(PgShop.address, PgShop.old_address).order_by(PgShop.id)
    )
    assert rows.all() == [
        (PgAddress(street="Main"), None),
        (PgAddress(street="Dock"), PgAddress(street="Dock", number=2)),
    ]
    # none_as_null: None is SQL NULL, not JSON null.
    stmt = select(PgShop.name).where(PgShop.old_address.is_(None))
    assert (await restly_async_session.scalars(stmt)).all() == ["one"]


def test_a_nan_in_a_json_document_is_stored_as_text(restly_session):
    """PostgreSQL refuses NaN and infinity as numbers in ``json`` and
    ``jsonb``. The column stores the text that ``to_jsonb()`` writes, and a
    ``float`` field reads it back as a number."""
    restly_session.add(PgSeries(points=[1.0, math.nan, math.inf, -math.inf]))
    restly_session.flush()
    restly_session.expire_all()

    stored = restly_session.scalars(select(type_coerce(PgSeries.points, JSON)))
    assert stored.one() == [1.0, "NaN", "Infinity", "-Infinity"]
    to_jsonb = restly_session.scalar(text("SELECT to_jsonb('NaN'::float8)"))
    assert to_jsonb == "NaN"
    points = restly_session.scalars(select(PgSeries.points)).one()
    assert points[0] == 1.0
    assert math.isnan(points[1])
    assert points[2:] == [math.inf, -math.inf]


@pytest.mark.asyncio
async def test_a_nan_in_a_plain_json_column_is_stored_as_text(restly_async_session):
    """A view stores a NaN in a plain ``json`` column as text too, so
    PostgreSQL does not refuse the row."""
    async with _async_client() as client:
        # httpx refuses to encode NaN, so the body is sent as text.
        created = await client.post(
            "/docs/",
            content='{"title": "nan", "data": {"x": NaN}}',
            headers={"content-type": "application/json"},
        )
    assert created.status_code == 201, created.text
    stmt = select(PgDoc.data).where(PgDoc.title == "nan")
    assert (await restly_async_session.scalars(stmt)).one() == {"x": "NaN"}


def test_the_jsonb_operators_work_on_a_json_document(restly_session):
    """A value in a query is dumped but not validated, so ``contains`` takes a
    part of a document. A part of a document has the JSON type."""
    restly_session.add_all(
        [
            PgShop(name="one", address=PgAddress(street="Main", number=1)),
            PgShop(name="two", address=PgAddress(street="Dock", number=2)),
        ]
    )
    restly_session.flush()

    def names(condition):
        stmt = select(PgShop.name).where(condition).order_by(PgShop.id)
        return restly_session.scalars(stmt).all()

    assert names(PgShop.address.contains({"street": "Dock"})) == ["two"]
    assert names(PgShop.address == PgAddress(street="Main", number=1)) == ["one"]
    assert names(PgShop.address["street"].astext == "Main") == ["one"]
    assert names(PgShop.address["number"].as_integer() > 1) == ["two"]
    assert names(PgShop.address.has_key("street")) == ["one", "two"]


# ---------------------------------------------------------------------------
# Context members embedded in a clause: a placeholder is a numbered bind, and
# psycopg sends numbered parameters its own way.
# ---------------------------------------------------------------------------


class _PgFloor(fr.ContextNamespace):
    score: fr.ContextParam[int]


class _PgCeiling(fr.ContextNamespace):
    """A second namespace that picks the same member name."""

    score: fr.ContextParam[int]


_in_band = fr.where_clause(
    and_(PgRanked.score >= _PgFloor.score, PgRanked.score <= _PgCeiling.score)
)


def _band_stmt():
    # bound tightly: the statement runs after both binds have ended
    with _PgFloor.bind(score=6), _PgCeiling.bind(score=15):
        return fr.apply_clauses(select(PgRanked.label), _in_band)


def test_same_name_members_bind_separately_on_psycopg():
    with _make_session() as session:
        assert session.scalars(_band_stmt()).all() == ["a"]


@pytest.mark.asyncio
async def test_same_name_members_bind_separately_on_async_psycopg():
    async with _async_make_session() as session:
        assert (await session.scalars(_band_stmt())).all() == ["a"]


def _team_with_a_member_that_left(client) -> dict[str, int]:
    """A team with Ann and Bob. Each has a note and a private note. Then Bob
    leaves, so the scope of ``PgMember`` hides him."""
    ids = {"team": client.post("/teams", json={"name": "crew"}).json()["id"]}
    for name in ("ann", "bob"):
        member = {"name": name, "team_id": ids["team"]}
        ids[name] = client.post("/members", json=member).json()["id"]
        for text, private in ((f"{name} plan", False), (f"{name} diary", True)):
            note = {"text": text, "member_id": ids[name], "private": private}
            client.post("/all-notes", json=note, assert_status_code=201)
    client.patch(f"/all-members/{ids['bob']}", json={"left": True})
    return ids


def test_a_write_that_leaves_the_scope_is_undone_and_the_transaction_goes_on(
    restly_client,
):
    """The refusal rolls back to the savepoint of the write. The requests after
    it run in the same transaction, which PostgreSQL would refuse after an
    error without a savepoint."""
    team = restly_client.post("/teams", json={"name": "crew"}).json()["id"]
    all_members = lambda: restly_client.get(  # noqa: E731
        "/all-members", params={"team_id": team, "sort": "id"}
    ).json()["data"]

    refused = restly_client.post(
        "/members",
        json={"name": "bob", "team_id": team, "left": True},
        assert_status_code=403,
    )
    assert refused.json() == {
        "detail": "This request would save a PgMember that you cannot read on this route."
    }
    assert all_members() == []

    ann = restly_client.post("/members", json={"name": "ann", "team_id": team}).json()
    restly_client.patch(
        f"/members/{ann['id']}", json={"left": True}, assert_status_code=403
    )
    assert all_members() == [ann]
    renamed = restly_client.patch(f"/members/{ann['id']}", json={"name": "anna"})
    assert all_members() == [renamed.json()]


def test_a_generated_schema_checks_a_foreign_key(restly_client):
    """A hidden row and a missing row give the same 404, before the INSERT.
    Without the check, the missing row is a 409 from the foreign key."""
    ids = _team_with_a_member_that_left(restly_client)

    for member_id in (ids["bob"], 999999):
        response = restly_client.post(
            "/all-notes",
            json={"text": "late", "member_id": member_id},
            assert_status_code=404,
        )
        assert response.json() == {"detail": f"Id not found for member_id: {member_id}"}
