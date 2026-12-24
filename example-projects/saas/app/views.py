"""Application-wide view foundation for the SaaS example.

``AuthenticatedView`` provides shared auth-context dependencies and
transactional outbox emission. A request without an authenticated identity
does not reach an ``AuthenticatedView`` route (the context sources answer
401), so every tenant read and write acts as one user in one organization.
The routes that create or read an organization and the country routes take no
identity.
The view binds the identity and does not filter rows. Structural fields live on
the models: a subject's ``models.py`` mixes in ``TenantOwned``,
``AuditStamped``, or ``SoftDeletable`` from ``app.models``, which stamp
``organization_id`` and the audit ids from ``Current`` on every write
path; a session listener there restricts ORM reads of a tenant-owned
class to the same organization, so the namespaces declare only the
soft-delete rule as ``default_scope``. A view that should see something
else declares its own ``scope``, and a route names one per read; the
tenant restriction holds underneath either. The one write-side mixin
left here is
``SoftDeleteMixin``: ``delete`` flips ``deleted_at`` instead of removing
the row. Concrete subject views import the foundation and the mixin from
this root module. ``Current`` and ``SetCurrentContextDep`` live in
``app.current``.

Inheritance and prefix concatenation
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
Every view that needs an identity inherits from AuthenticatedView instead of
AsyncRestView directly. Prefixes from each class in the MRO are concatenated,
so adding a version prefix to AuthenticatedView (e.g. ``prefix = "/api/v1"``)
would automatically update each of those routes::

    class AuthenticatedView(fr.AsyncRestView[ModelT]):
        prefix = "/api/v1"          # shared namespace

    class ProjectView(AuthenticatedView[Project]):
        prefix = "/projects"         # → /api/v1/projects
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, ClassVar, TypeVar

import fastapi

import fastapi_restly as fr
from fastapi_restly.views import IDType, ViewListResponse, ViewResponse

from .current import SetCurrentContextDep
from .models import SoftDeletable

# Module level, not inside _emit(): Alembic reaches models through this graph.
from .outbox import OutboxEvent


def check_api_key(request: fastapi.Request) -> None:
    """Placeholder auth check.

    In production, validate a JWT or API key from the Authorization header
    and set ``request.state.org_id``, ``user_id``, ``user_role`` and
    ``is_admin`` from it; the sources in ``app.current`` read them and
    answer 401 when they are missing. An admin acting in another tenant
    gets that tenant as ``org_id`` (from an act-as header, say). This
    dependency runs before every route on every AuthenticatedView subclass.
    """
    pass  # Always passes in this example; replace with real auth logic


# The ``responses`` of a route that ``authorize`` can refuse. Restly documents the
# 403 of a scope by itself, but it cannot know what an ``authorize`` refuses.
FORBIDDEN: dict[int | str, dict[str, Any]] = {403: {"description": "Forbidden"}}

ModelT = TypeVar("ModelT")
SoftDeletableT = TypeVar("SoftDeletableT", bound=SoftDeletable)


class AuthenticatedView(fr.AsyncRestView[ModelT]):
    """Base for every view that needs an identity.

    Generic in the model, so a subclass that names it
    (``AuthenticatedView[Project]``) gets typed loads and saves.

    It binds the identity. It does not restrict rows to the tenant: the
    session listener in ``app.models`` does that, under every view.

    Subclasses inherit:
    - Router-level ``check_api_key`` dependency on every route
    - ``SetCurrentContextDep``, so ``Current`` reads work in every route and
      a request without an identity is a 401
    - ``before_action_commit`` with a placeholder for audit side effects
    """

    # Applied to every route registered by this view and all subclasses.
    dependencies: ClassVar[list[Any]] = [
        fastapi.Depends(check_api_key),
        SetCurrentContextDep,
    ]

    async def before_action_commit(
        self, action: str, new: Any, old: Any = None
    ) -> None:
        """Placeholder for an audit row, committed atomically with the write.

        Bulk routes share one commit across their handlers. Their per-row
        savepoints keep this hook's writes atomic with each row.
        """
        # In production: self.session.add(AuditRow(action=action, ...)), or
        # publish to an event bus from after_action_commit once durable.

    def _emit(
        self, event_type: str, aggregate: Any, payload: dict[str, Any] | None = None
    ) -> None:
        """Write an outbox row in the current session.

        Call it where ``aggregate.id`` is set: in ``before_action_commit``,
        which runs after the save, or after an explicit flush. Inside
        ``create``, the new object has no id yet. The outbox row joins the
        same transaction as the aggregate.

        Do not replace this with a direct ``await email_service.send(...)``
        before commit: if the transaction rolls back, the email still goes out
        and leaks a row that does not exist. The outbox is the durable boundary.
        """
        self.session.add(
            OutboxEvent(
                event_type=event_type,
                aggregate_type=type(aggregate).__name__,
                aggregate_id=getattr(aggregate, "id", 0) or 0,
                payload=payload or {},
            )
        )


class SoftDeleteMixin:
    """Set ``deleted_at`` on deletion instead of removing the row.

    The read-side counterpart lives in the model's namespace: the default
    scope hides deleted rows unconditionally, and a trash route on the
    view names ``is_deleted`` as its own scope per read
    (``handle_get_many(list_params, scope=...)``), restore likewise.
    For views of a ``SoftDeletable`` model (``app.models``): the column is
    there because the model said so, so there is nothing to guard.

    Concrete views can still replace the DELETE route when they need a
    different HTTP contract, such as ``200 + body``.
    """

    async def delete(self, obj: Any) -> None:
        obj.deleted_at = datetime.now(timezone.utc)


class TrashView(SoftDeleteMixin, AuthenticatedView[SoftDeletableT]):
    """A base view with a trash: ``GET /trash`` lists the soft-deleted rows,
    and ``POST /{id}/restore`` brings one back.

    Both routes read through ``trash_scope``, a clause that the view sets,
    such as ``ProjectClauses.is_deleted``. The view's own scope hides the
    deleted rows, so the trash is the only surface for them, and a live row
    is a 404 on restore. ``IDType``, ``ViewResponse`` and ``ViewListResponse``
    give each view its own id type and response schemas when it registers.
    """

    trash_scope: ClassVar[fr.WhereClause]

    class Action(fr.Action):
        RESTORE = "restore"

    @fr.get("/trash")
    async def trash(self, list_params: Any) -> ViewListResponse:
        """The trash: the deleted rows the caller may see, with the list params."""
        return await self.handle_get_many(list_params, scope=self.trash_scope)

    @fr.post("/{id}/restore")
    async def restore(self, id: IDType) -> ViewResponse:
        """Restore a soft-deleted row, loaded through the trash."""
        obj = await self.get_one(id, scope=self.trash_scope)
        async with self.write_action(self.Action.RESTORE, obj=obj):
            obj.deleted_at = None
        return obj
