"""Tests for pagination edge cases.

Pins down behavior for:
  - empty result set
  - page out of range, page=0, etc.
  - page_size bounds and per-view overrides
"""

from sqlalchemy.orm import Mapped

import fastapi_restly as fr

from ._models import SharedBase
from .conftest import create_tables


def _setup_view(client):
    class Widget(fr.IDMixin, SharedBase):
        name: Mapped[str]

    class WidgetSchema(fr.IDSchema):
        name: str

    @fr.include_view(client.app)
    class WidgetView(fr.AsyncRestView):
        prefix = "/widgets"
        model = Widget
        schema = WidgetSchema

    create_tables()
    return Widget, WidgetSchema


# ---------------------------------------------------------------------------
# Empty result set
# ---------------------------------------------------------------------------


def test_empty_result_returns_empty_data(client):
    _setup_view(client)

    response = client.get("/widgets/")
    assert response.status_code == 200
    payload = response.json()
    assert payload["data"] == []
    assert payload["total_count"] == 0
    assert payload["total_pages"] == 0


def test_empty_result_metadata_uses_default_page_size(client):
    """Empty result with the default page size: metadata is fully populated."""
    _setup_view(client)

    response = client.get("/widgets/")
    assert response.status_code == 200
    payload = response.json()

    assert payload["total_count"] == 0
    assert payload["data"] == []
    assert payload["page"] == 1
    assert payload["page_size"] == fr.query.DEFAULT_PAGE_SIZE
    assert payload["total_pages"] == 0


def test_empty_result_with_metadata_explicit_page_size(client):
    """When ``page_size`` is provided explicitly the metadata is populated."""
    _setup_view(client)

    response = client.get("/widgets/?page_size=10")
    assert response.status_code == 200
    payload = response.json()

    assert payload["total_count"] == 0
    assert payload["data"] == []
    assert payload["page"] == 1
    assert payload["page_size"] == 10
    # total_pages is the ceiling of total/page_size; 0/N = 0.
    assert payload["total_pages"] == 0


def test_single_item_page_size_one_metadata(client):
    """A one-row result with page_size=1 should report exactly one total page."""
    _setup_view(client)
    client.post("/widgets/", json={"name": "A"})

    response = client.get("/widgets/?page=1&page_size=1")
    assert response.status_code == 200
    payload = response.json()

    assert payload["total_count"] == 1
    assert len(payload["data"]) == 1
    assert payload["page"] == 1
    assert payload["page_size"] == 1
    assert payload["total_pages"] == 1


# ---------------------------------------------------------------------------
# Page bounds
# ---------------------------------------------------------------------------


def test_page_zero_returns_422(client):
    """``page=0`` is rejected by the Pydantic schema (``ge=1``) with a 422."""
    _setup_view(client)
    client.post("/widgets/", json={"name": "A"})

    response = client.get("/widgets/?page=0", assert_status_code=422)
    assert response.status_code == 422
    body = response.json()
    assert any("page" in str(err).lower() for err in body.get("detail", []))


def test_negative_page_returns_422(client):
    """``page=-1`` is rejected by the Pydantic schema (``ge=1``) with a 422."""
    _setup_view(client)

    response = client.get("/widgets/?page=-1", assert_status_code=422)
    assert response.status_code == 422


def test_page_size_zero_returns_422(client):
    """``page_size=0`` is rejected by the Pydantic schema (``ge=1``) with a 422."""
    _setup_view(client)
    client.post("/widgets/", json={"name": "A"})

    response = client.get("/widgets/?page_size=0", assert_status_code=422)
    assert response.status_code == 422
    body = response.json()
    assert body["detail"]
    assert any(
        err.get("loc") == ["query", "page_size"]
        and "greater than or equal to 1" in err.get("msg", "")
        and err.get("type") == "greater_than_equal"
        for err in body["detail"]
    )


def test_negative_page_size_returns_422(client):
    """Negative ``page_size`` is rejected by the Pydantic schema with a 422."""
    _setup_view(client)

    response = client.get("/widgets/?page_size=-10", assert_status_code=422)
    assert response.status_code == 422


def test_page_out_of_range_returns_empty_items(client):
    """Past last page returns empty items but the metadata still describes the
    requested page (not the last one). Pin this contract."""
    _setup_view(client)
    for name in ["A", "B", "C", "D"]:
        client.post("/widgets/", json={"name": name})

    response = client.get("/widgets/?page=999&page_size=10")
    assert response.status_code == 200
    payload = response.json()
    assert payload["total_count"] == 4
    assert payload["data"] == []
    assert payload["page"] == 999
    assert payload["page_size"] == 10
    assert payload["total_pages"] == 1


def test_page_at_largest_database_offset_returns_empty_items(client):
    """The largest page whose SQL offset fits a signed 64-bit int is valid."""
    _setup_view(client)
    page = (2**63 - 1) // fr.query.DEFAULT_PAGE_SIZE + 1

    response = client.get(f"/widgets/?page={page}")

    assert response.json()["data"] == []


def test_page_whose_offset_exceeds_database_integer_returns_422(client):
    """A page that would overflow a signed 64-bit SQL offset is rejected."""
    _setup_view(client)
    page = (2**63 - 1) // fr.query.DEFAULT_PAGE_SIZE + 2

    response = client.get(f"/widgets/?page={page}", assert_status_code=422)
    body = response.json()

    assert any(
        err.get("loc") == ["query"]
        and "page and page_size produce an offset above" in err.get("msg", "")
        for err in body["detail"]
    )


def test_very_large_page_size_is_capped_at_max(client):
    """``page_size`` is capped at :data:`fr.query.MAX_PAGE_SIZE`. Anything above is 422."""
    _setup_view(client)
    for i in range(3):
        client.post("/widgets/", json={"name": f"X{i}"})

    response = client.get(
        f"/widgets/?page_size={fr.query.MAX_PAGE_SIZE + 1}", assert_status_code=422
    )
    assert response.status_code == 422
    body = response.json()
    assert any("page_size" in str(err).lower() for err in body.get("detail", []))


def test_per_view_max_page_size_override_propagates_to_schema(client):
    """A subclass that bumps ``max_page_size`` should accept higher values."""

    class BigItem(fr.IDMixin, SharedBase):
        name: Mapped[str]

    @fr.include_view(client.app)
    class BigItemView(fr.AsyncRestView):
        prefix = "/big-items"
        model = BigItem
        schema = fr.schemas.ALL_COLUMNS
        pagination = fr.NumberedPagination(max_page_size=5000, default_page_size=500)

    create_tables()

    page_size_field = BigItemView.list_params_schema.model_fields["page_size"]
    le_meta = next(m for m in page_size_field.metadata if hasattr(m, "le"))
    assert le_meta.le == 5000
    assert page_size_field.default == 500

    # Values above the framework default but below the per-view max pass.
    response = client.get(f"/big-items/?page_size={fr.query.MAX_PAGE_SIZE + 100}")
    assert response.status_code == 200
