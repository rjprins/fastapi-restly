"""Organization view."""

from typing import Any

from fastapi import Response

import fastapi_restly as fr

from ..current import Current, SetCurrentContextDep
from ..users.roles import UserRole
from .models import Organization
from .schemas import (
    OrganizationCreate,
    OrganizationResponse,
    OrganizationSchema,
    OrganizationUpdate,
)


class OrganizationView(fr.AsyncRestView[Organization]):
    """CRUD endpoints for organizations.

    The owner of an organization can change it, and only a platform admin can
    delete it. The create route is public, because a new customer signs up
    before they have an identity. The read routes are public too. Limit them
    when the names of your customers are private.

    Demonstrates using different schemas per operation:
    - create_schema: Stricter validation for POST (slug format, name length)
    - update_schema: Limited fields for PATCH (only name can be updated)

    Also demonstrates a custom POST route that returns ``201 Created`` with a
    ``Location`` header pointing at the new resource. The default create route
    returns only the body. ``create_endpoint = None`` removes it so the custom route
    owns ``POST /``.
    """

    prefix = "/organizations"
    model = Organization
    schema = OrganizationSchema
    create_schema = OrganizationCreate
    update_schema = OrganizationUpdate
    create_endpoint = None

    # Restly documents a 403 on each write route of a view with an authorize.
    # Everyone may create an organization, so this route takes it off.
    @fr.post(
        "/", response_model=OrganizationResponse, status_code=201, responses={403: None}
    )
    async def create_with_location(
        self, data: OrganizationCreate, response: Response
    ) -> Organization:
        """Create + 201 Created + Location header.

        Calls ``handle_create`` (not the bare ``create``) so this custom route
        runs the full request handler: ``authorize`` plus the commit bracket
        (``before_action_commit`` -> commit -> ``after_action_commit``). The default create
        endpoint method does the same thing. This method adds the header.
        """
        org = await self.handle_create(data)
        response.headers["Location"] = f"{self.prefix}/{org.id}"
        return org

    # Bind the identity on the routes that change an existing organization. The
    # deletion also needs it for its relationship loads.
    update_endpoint = fr.modify_route(dependencies=[SetCurrentContextDep])
    delete_endpoint = fr.modify_route(dependencies=[SetCurrentContextDep])

    async def authorize(
        self, action: str, obj: Organization | None = None, data: Any = None
    ) -> None:
        if action in (fr.Action.GET_MANY, fr.Action.GET_ONE, fr.Action.CREATE):
            return  # public, so Current is not bound here
        if Current.is_admin():
            return
        if action != fr.Action.UPDATE:
            # a delete, and each action that is added later
            raise fr.exc.Forbidden("Deleting an organization requires a platform admin")
        own = obj is not None and obj.id == Current.org_id()
        if not own or Current.role() != UserRole.OWNER:
            raise fr.exc.Forbidden("Changing an organization requires its owner")
