"""User schema."""

from pydantic import BaseModel

import fastapi_restly as fr

from .roles import UserRole


class UserSchema(fr.TimestampsSchemaMixin, fr.IDSchema):
    """Schema for User model.

    It has no ``password``, so no response shows it and a PATCH that sends it
    has it ignored. Only a create takes one, see ``UserCreate``. After that, a
    password changes only through ``POST /users/{id}/change-password``, which
    checks the current password first.

    ``salary`` is write-only too. The create and update bodies take it from
    HR and owners (``UserView.authorize``), but the CRUD routes and
    ``/users/me`` never return it, and a client cannot filter or sort on it.
    HR and owners read it on ``GET /users/{id}/with-permissions``.

    Soft-delete + audit fields are ReadOnly so they appear in responses
    (e.g. ``deleted_at`` after a soft delete) but PATCH bodies can't spoof
    them. So is ``organization_id``, the tenant stamp: a user is created in
    the organization the request acts in, never in one the body names.
    """

    email: str
    name: str
    role: UserRole = UserRole.MEMBER
    organization_id: fr.ReadOnly[int]
    # Sensitive: only HR and owners see it (UserView.get_user_with_field_permissions)
    salary: fr.WriteOnly[int | None] = None

    # Stamped server-side by the view's mixin chain.
    deleted_at: fr.ReadOnly[fr.UTCDatetime | None] = None
    created_by_id: fr.ReadOnly[int | None] = None
    updated_by_id: fr.ReadOnly[int | None] = None


class UserCreate(UserSchema):
    """The fields of the main schema, and the password.

    The password is plain text in the request. The view's ``create`` (the bare
    business verb) hashes it into the ``User.password`` column before the row
    is persisted.
    """

    password: str = ""


class UserPublicResponse(BaseModel):
    """Public user schema - excludes sensitive fields like salary.

    This schema is returned to every role except HR and owners.
    """

    id: int
    email: str
    name: str
    role: UserRole
    organization_id: int


class UserFullResponse(BaseModel):
    """Full user schema - includes all fields including salary.

    This schema is only returned to HR and owners.
    """

    id: int
    email: str
    name: str
    role: UserRole
    organization_id: int
    salary: int | None = None
