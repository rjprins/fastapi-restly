"""CRUD tests for the User model, the /me endpoints and the access rules."""

from collections.abc import Callable, Iterator
from itertools import product

import pytest
from app.users.roles import UserRole

OWNER, ADMIN, MEMBER, HR = (
    UserRole.OWNER,
    UserRole.ADMIN,
    UserRole.MEMBER,
    UserRole.HR,
)


class TestUserCRUD:
    """Test User CRUD operations."""

    def test_create_user(self, client, actor):
        """Test creating a user; it lands in the acting organization."""
        # Create user
        response = client.post(
            "/users", json={"email": "john@example.com", "name": "John Doe"}
        )
        user = response.json()

        assert user["email"] == "john@example.com"
        assert user["name"] == "John Doe"
        assert user["role"] == "member"  # Default role
        assert user["organization_id"] == actor.org_id
        assert user["created_by_id"] == actor.user_id

    def test_create_user_with_role(self, client):
        """Test creating a user with a specific role."""
        # Create admin user
        response = client.post(
            "/users",
            json={"email": "admin@example.com", "name": "Admin User", "role": "admin"},
        )
        user = response.json()

        assert user["role"] == "admin"


class TestMeEndpoints:
    """Test /users/me endpoints for self-service."""

    def test_get_me_is_the_acting_user(self, client, actor):
        """The client acts as Alice, so /users/me is Alice."""
        me = client.get("/users/me").json()

        assert me["id"] == actor.user_id
        assert me["organization_id"] == actor.org_id

    def test_get_me(self, client, auth_context):
        """Test GET /users/me returns current user."""
        # Create user
        response = client.post(
            "/users", json={"email": "current@example.com", "name": "Current User"}
        )
        created_user_id = response.json()["id"]

        with auth_context(user_id=created_user_id):
            response = client.get("/users/me")
            me = response.json()

            assert me["id"] == created_user_id
            assert "email" in me
            assert "name" in me

    def test_update_me(self, client, auth_context):
        """Test PATCH /users/me updates current user's profile."""
        # Create user
        response = client.post(
            "/users", json={"email": "update-me@example.com", "name": "Before Update"}
        )
        user_id = response.json()["id"]

        with auth_context(user_id=user_id):
            response = client.patch("/users/me", json={"name": "Updated Name"})
            updated = response.json()

            assert updated["name"] == "Updated Name"
            assert updated["email"] == "update-me@example.com"


class Staff:
    """One user of each role in Acme, each with a salary and a password."""

    def __init__(self, client, auth_context: Callable[..., Iterator[None]]) -> None:
        self._client = client
        self._auth_context = auth_context
        self.ids = {
            role: client.post(
                "/users",
                json={
                    "email": f"{role.value}@staff.test",
                    "name": role.value,
                    "role": role.value,
                    "salary": 50000,
                    "password": "old-pw",
                },
            ).json()["id"]
            for role in UserRole
        }

    def acting(self, role: UserRole) -> Iterator[None]:
        """Send requests as the user with this role."""
        return self._auth_context(user_id=self.ids[role], role=role)

    def url(self, role: UserRole) -> str:
        return f"/users/{self.ids[role]}"

    def stored(self, role: UserRole) -> dict:
        """The user as an owner reads it, with the salary."""
        return self._client.get(f"{self.url(role)}/with-permissions").json()


@pytest.fixture
def staff(client, auth_context) -> Staff:
    return Staff(client, auth_context)


class TestWhoSetsARole:
    """Owners give every role. Admins give only the admin and member roles."""

    @pytest.mark.parametrize(
        ("caller", "target", "new"),
        [
            (caller, target, new)
            for caller, target, new in product(UserRole, repeat=3)
            if target not in (caller, new)
        ],
    )
    def test_change_the_role_of_another_user(self, client, staff, caller, target, new):
        allowed = caller == OWNER or (
            caller == ADMIN and target in (ADMIN, MEMBER) and new in (ADMIN, MEMBER)
        )
        with staff.acting(caller):
            client.patch(
                staff.url(target),
                json={"role": new.value},
                assert_status_code=200 if allowed else 403,
            )
        assert staff.stored(target)["role"] == (new if allowed else target).value

    @pytest.mark.parametrize(
        ("caller", "new"),
        [(MEMBER, ADMIN), (MEMBER, OWNER), (HR, OWNER), (ADMIN, OWNER), (ADMIN, HR)],
    )
    def test_nobody_gives_themselves_more(self, client, staff, caller, new):
        """An admin with the HR role would see every salary."""
        with staff.acting(caller):
            client.patch(
                staff.url(caller), json={"role": new.value}, assert_status_code=403
            )
        assert staff.stored(caller)["role"] == caller.value

    def test_an_admin_can_step_down(self, client, staff):
        with staff.acting(ADMIN):
            client.patch(staff.url(ADMIN), json={"role": "member"})
        assert staff.stored(ADMIN)["role"] == "member"

    @pytest.mark.parametrize("new", list(UserRole))
    @pytest.mark.parametrize("caller", list(UserRole))
    def test_create_a_user_with_a_role(self, client, staff, caller, new):
        allowed = caller == OWNER or (caller == ADMIN and new in (ADMIN, MEMBER))
        with staff.acting(caller):
            client.post(
                "/users",
                json={"email": "new@staff.test", "name": "New", "role": new.value},
                assert_status_code=201 if allowed else 403,
            )
        found = client.get("/users?email=new@staff.test").json()["data"]
        assert [user["role"] for user in found] == ([new.value] if allowed else [])

    @pytest.mark.parametrize("caller", [HR, MEMBER])
    def test_create_without_a_role_needs_an_admin_too(self, client, staff, caller):
        with staff.acting(caller):
            client.post(
                "/users",
                json={"email": "new@staff.test", "name": "New"},
                assert_status_code=403,
            )


class TestWhoSetsASalary:
    """HR and owners set salaries, the same roles that see them."""

    @pytest.mark.parametrize("target", list(UserRole))
    @pytest.mark.parametrize("caller", list(UserRole))
    def test_change_a_salary(self, client, staff, caller, target):
        allowed = caller in (HR, OWNER)
        with staff.acting(caller):
            client.patch(
                staff.url(target),
                json={"salary": 90000},
                assert_status_code=200 if allowed else 403,
            )
        assert staff.stored(target)["salary"] == (90000 if allowed else 50000)

    @pytest.mark.parametrize("salary", [50000, 50001, None])
    @pytest.mark.parametrize("caller", [ADMIN, MEMBER])
    def test_the_answer_does_not_confirm_a_guess(self, client, staff, caller, salary):
        """The stored salary, 50000, gets the same answer as another one."""
        with staff.acting(caller):
            answer = client.patch(
                staff.url(MEMBER), json={"salary": salary}, assert_status_code=403
            )
        assert answer.json()["detail"] == "Only HR and owners set a salary"

    def test_an_admin_creates_a_user_without_a_salary(self, client, staff):
        new = {"email": "new@staff.test", "name": "New"}
        with staff.acting(ADMIN):
            client.post("/users", json=new | {"salary": 1}, assert_status_code=403)
            client.post("/users", json=new)

    def test_hr_changes_nothing_else_on_another_user(self, client, staff):
        with staff.acting(HR):
            client.patch(
                staff.url(MEMBER),
                json={"salary": 90000, "name": "Renamed"},
                assert_status_code=403,
            )
        stored = staff.stored(MEMBER)
        assert (stored["salary"], stored["name"]) == (50000, "member")


class TestWhoChangesAUser:
    """Each user changes their own name, email and password. Owners and admins
    change and delete the users that they manage."""

    @pytest.mark.parametrize("caller", list(UserRole))
    def test_everyone_changes_their_own_name(self, client, staff, caller):
        """Also when a form sends the role back unchanged."""
        body = {"name": "Renamed", "role": caller.value}
        with staff.acting(caller):
            client.patch(staff.url(caller), json=body)
        assert staff.stored(caller)["name"] == "Renamed"

    @pytest.mark.parametrize("caller", list(UserRole))
    def test_me_does_not_take_a_role_or_a_salary(self, client, staff, caller):
        with staff.acting(caller):
            client.patch(
                "/users/me", json={"name": "Me", "role": "owner", "salary": 90000}
            )
        stored = staff.stored(caller)
        assert stored["name"] == "Me"
        assert (stored["role"], stored["salary"]) == (caller.value, 50000)

    @pytest.mark.parametrize("body", [{"name": "X"}, {"email": "x@evil.test"}, {}])
    @pytest.mark.parametrize(
        ("caller", "target", "allowed"),
        [
            (MEMBER, OWNER, False),
            (MEMBER, ADMIN, False),
            (HR, MEMBER, False),
            (ADMIN, OWNER, False),
            (ADMIN, HR, False),
            (ADMIN, MEMBER, True),
            (OWNER, HR, True),
        ],
    )
    def test_change_another_user(self, client, staff, caller, target, allowed, body):
        before = staff.stored(target)
        with staff.acting(caller):
            client.patch(
                staff.url(target), json=body, assert_status_code=200 if allowed else 403
            )
        assert staff.stored(target) == (before | body if allowed else before)

    @pytest.mark.parametrize("target", list(UserRole))
    @pytest.mark.parametrize("caller", list(UserRole))
    def test_delete_a_user(self, client, staff, caller, target):
        """A member and HR cannot delete their own account either."""
        allowed = caller == OWNER or (caller == ADMIN and target in (ADMIN, MEMBER))
        with staff.acting(caller):
            client.delete(staff.url(target), assert_status_code=204 if allowed else 403)
        client.get(staff.url(target), assert_status_code=404 if allowed else 200)

    @pytest.mark.parametrize("current_password", ["old-pw", "wrong"])
    @pytest.mark.parametrize("caller", [OWNER, ADMIN, HR])
    def test_nobody_tries_the_password_of_another_user(
        self, client, staff, caller, current_password
    ):
        """The right password gets the same answer as a wrong one."""
        with staff.acting(caller):
            answer = client.post(
                f"{staff.url(MEMBER)}/change-password",
                json={"current_password": current_password, "new_password": "new-pw"},
                assert_status_code=403,
            )
        assert "incorrect" not in answer.json()["detail"]

    @pytest.mark.parametrize("caller", list(UserRole))
    def test_everyone_reads_the_users_of_the_organization(self, client, staff, caller):
        with staff.acting(caller):
            listed = client.get("/users").json()["data"]
            client.get(staff.url(OWNER))
        assert set(staff.ids.values()) <= {user["id"] for user in listed}
