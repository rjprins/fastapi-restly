# Authorization

Restly asks one method whether the caller may perform an action:
{meth}`authorize(action, obj=None, data=None) <fastapi_restly.views.RestView.authorize>`.
The default does nothing, so every action is allowed. Override it on a view,
and raise {class}`fr.exc.Forbidden <fastapi_restly.exc.Forbidden>` to refuse
an action. The client then gets a 403.

Restly calls `authorize` for every action, reads included:

| Route | `action` | `obj` | `data` |
|---|---|---|---|
| `GET /` | `"get_many"` | `None` | `None` |
| `GET /{id}` | `"get_one"` | the loaded row | `None` |
| `POST /` | `"create"` | `None` | the validated request body |
| `PATCH /{id}` | `"update"` | the loaded row | the validated request body |
| `DELETE /{id}` | `"delete"` | the loaded row | `None` |
| a `write_action` block | its name, such as `"publish"` | the `obj` it gets when that is a row from the database; `None` for a new object or no object | the `data` it gets |

For `get_one`, `update` and `delete`, the handler first loads the row through
the view's scope, and then calls `authorize` with it. So `authorize` only gets
rows that the caller can see. For `get_many`, it runs before the query and
gets no row. On a write, it runs before the change is made.
[How a CRUD route runs](#view-request-steps) shows where `authorize` runs
among the steps of a route, and the page of each route shows all its steps.

A refusal from `authorize` is a 403: the caller can see the row, but may not
do this. To hide a row, so that the caller gets a 404 as if the row did not
exist, use a [scope](scopes.md) instead.

`authorize` sees the row before the change. A rule about the row after the
change, such as "a user cannot give a document to another user", belongs in
the scope: a create or an update that would put the row outside the scope
gets a 403 without code in `authorize`. See
[Keep a write inside the scope](#write-scope-check).

Restly does not check who the caller is. Your app does that with FastAPI's
security tools, and binds the caller with
[Request Context](#current-request-binding).

So a rule goes in one of two places. A rule about who the caller is, such as
"the caller is logged in" or "the caller is an admin", goes in a FastAPI
dependency: on the app, on a router, or in the view's
{attr}`dependencies <fastapi_restly.views.View.dependencies>`. A rule that
depends on the action, the row or the request body goes in `authorize`. A
dependency runs before Restly loads the row, so it cannot see the row.

(authorize-gate)=
## Allow or refuse an action

The blog example lets everyone read, lets every user create, and lets only the
author change a post or a comment:

```{literalinclude} ../example-projects/blog/blog/main.py
:language: python
:pyobject: AuthoredView
```

- A read returns at once. The scope already decides which posts each reader
  sees.
- A write needs a user. `Current.user_id()` is the caller, bound for each
  request ([Request Context](context.md)). Without a user, the
  answer is a 401, from a plain `fastapi.HTTPException`.
- Every user may create.
- Every other action changes one row, and `obj` is that row. Only its author
  may change it. This rule also covers actions that you add later, such as
  `publish`: only the author can run them, until you write another rule.

`PostView` and `CommentView` both inherit from `AuthoredView`, so the rule is
written once. [Views](#share-behaviour-with-base-views) shows more ways to
share behavior between views. The full file is
[`blog/main.py`](https://github.com/rjprins/fastapi-restly/blob/main/example-projects/blog/blog/main.py).

`authorize` is an `async def` on
{class}`AsyncRestView <fastapi_restly.views.AsyncRestView>` and a plain `def`
on {class}`RestView <fastapi_restly.views.RestView>`. To refuse, raise
{class}`fr.exc.Forbidden <fastapi_restly.exc.Forbidden>` or any other
`fastapi.HTTPException`. [Errors](errors.md) lists the
exceptions that Restly provides.

:::{admonition} Details
:class: details

A rule that needs the database can query `self.session`. In the SaaS example,
a member may change the labels of a task only when the task is assigned to
them
([`app/labels/views.py`](https://github.com/rjprins/fastapi-restly/blob/main/example-projects/saas/app/labels/views.py)).
:::

(authorize-field)=
## Decide who may set a field

A rule can be about one field of the request body. `authorize` gets the
validated body as `data`, and `data.model_fields_set` names the fields that
the client sent. In this view, HR and admins may change users. But only HR
sets a salary, and only HR gives or takes away the HR role:

```python
from typing import Annotated
from fastapi import Depends


class UserSchema(fr.IDSchema):
    name: str
    role: str
    salary: fr.WriteOnly[int | None] = None


@fr.include_view(app)
class UserView(fr.AsyncRestView):
    prefix = "/users"
    model = User
    schema = UserSchema
    current_user: Annotated[User, Depends(get_current_user)]

    async def authorize(self, action, obj=None, data=None):
        if action in (fr.Action.GET_MANY, fr.Action.GET_ONE):
            return
        if self.current_user.role == "hr":
            return
        if self.current_user.role != "admin":
            raise fr.exc.Forbidden("Only HR and admins can change a user")

        # From here on, the caller is an admin.
        sent = data.model_fields_set if data is not None else set()
        if "salary" in sent:
            raise fr.exc.Forbidden("Only HR can set a salary")
        old_role = obj.role if obj is not None else None
        new_role = data.role if "role" in sent else old_role
        if new_role != old_role and "hr" in (old_role, new_role):
            raise fr.exc.Forbidden("Only HR can give or take away the HR role")
```

The two fields need different rules, because an admin can read the role but
not the salary:

- **A field that the caller can read:** let an unchanged value pass. A form
  often sends all its fields back, also the ones that nobody changed. So
  compare the new value with the one in `obj`, as the rule about `role` does.
  Without this, an admin who corrects the name of an HR user in such a form
  gets a 403.
- **A field that the caller cannot read:** refuse it whenever the client
  sends it, also when the value is the same. `salary` is `WriteOnly`, so no
  response shows it. If the same value passed, an admin could find a salary
  by guessing: a wrong value gets a 403, and the right one a 200. This rule
  does not break a form, because a form cannot send back a salary that it
  never got.

A rule about a role often needs both the old and the new value. If this rule
read only the new role, an admin could take the HR role away from a user. If
it read only the old role, an admin could give the HR role to anyone.

The SaaS example has rules like these for the role and the salary of a user,
in `UserView.authorize`
([`app/users/views.py`](https://github.com/rjprins/fastapi-restly/blob/main/example-projects/saas/app/users/views.py)).

:::{admonition} Details
:class: details

`data` is `None` on a delete, and `obj` is `None` on a create. That is why the
example checks both before it reads them.

`current_user` is a dependency that the view declares as a class attribute;
see
[Declare dependencies as class attributes](#dependency-injection-on-class-attributes).
`Current` works as well here.

A field that no client may set needs no rule in `authorize`. Mark it
`ReadOnly`; see
[Hide a field from requests or from responses](#readonly-and-writeonly).
:::

(action-names)=
## Action names and `fr.Action`

Each view has a class `Action` that lists all its actions.
{class}`fr.Action <fastapi_restly.views.Action>` has the five CRUD actions:

| Constant | Value |
|---|---|
| {attr}`fr.Action.GET_MANY <fastapi_restly.views.Action.GET_MANY>` | `"get_many"` |
| {attr}`fr.Action.GET_ONE <fastapi_restly.views.Action.GET_ONE>` | `"get_one"` |
| {attr}`fr.Action.CREATE <fastapi_restly.views.Action.CREATE>` | `"create"` |
| {attr}`fr.Action.UPDATE <fastapi_restly.views.Action.UPDATE>` | `"update"` |
| {attr}`fr.Action.DELETE <fastapi_restly.views.Action.DELETE>` | `"delete"` |

A view without actions of its own has this class. A view that adds an action
declares a subclass with the same name. The blog's `PostView` adds
`publish`:

```{literalinclude} ../example-projects/blog/blog/main.py
:language: python
:start-at: class PostView(AuthoredView):
:end-at: PUBLISH = "publish"
```

An `Action` class has only actions. An action has an UPPER_CASE name, and its
value is that name in lower case: `PUBLISH = "publish"`. Any other attribute
raises
{class}`RestlyConfigurationError <fastapi_restly.exc.RestlyConfigurationError>`
when Python creates the class.

{meth}`write_action <fastapi_restly.views.RestView.write_action>` takes only an
action that the view's `Action` declares. Another value raises `ValueError`.
So the class shows every action that `write_action` and the CRUD routes pass
to `authorize` and the hooks. Use the constants in your code, such as
`self.Action.PUBLISH` in a route. Your editor completes them, and a type
checker reports a typo.

The transaction hooks get the same name as their `action` argument:
{meth}`before_action_commit <fastapi_restly.views.RestView.before_action_commit>`
and
{meth}`after_action_commit <fastapi_restly.views.RestView.after_action_commit>`.
Reads do not call the hooks, so the hooks only see write actions. See
[Run code before or after the commit](#transaction-hooks).

:::{admonition} Details
:class: details

A mixin or a base view with actions of its own declares its `Action` class in
the same way. A view that adds more actions inherits from the `Action` class
of each such base:

```python
class TrashMixin:
    class Action(fr.Action):
        RESTORE = "restore"


class PostView(TrashMixin, AuthoredView):
    class Action(TrashMixin.Action):
        PUBLISH = "publish"
```

Restly checks this when it creates the view. When the view's `Action` does
not inherit from the `Action` of a base, it raises `RestlyConfigurationError`
and names the base. This also catches a view without an `Action` of its own and with two
bases that each have one. Python would take the `Action` of the first base
and drop the other.

An `authorize` on a base view, such as the blog's `AuthoredView`, runs for
each view that inherits it. For a type checker, `self.Action` there has only
the actions of the base. So compare an action of a subclass with its value,
such as `action == "publish"`, or put that rule on the subclass. Keep the
rule strict for an action that it does not know, as the blog does.
:::

(authorize-custom-actions)=
## Authorize a custom action

A custom route reaches `authorize` in one of these ways:

- A {meth}`write_action <fastapi_restly.views.RestView.write_action>` block
  calls it with the block's name: `write_action(self.Action.PUBLISH, obj=post)`
  calls `authorize("publish", obj=post, data=None)`. For a new object, such as the
  copy that a clone route creates, `authorize` gets `obj=None`, as on
  `POST /`; pass the request as `data=`, so a create rule sees what is
  created. If `authorize` raises, the block does not run. But a check before
  the block has then already run, so
  [put a check that reads the row inside the block](#check-inside-the-block).
- A handler that the route calls authorizes its CRUD action, also under
  another path. `handle_update(...)` calls `authorize("update", ...)`, and
  {meth}`handle_get_one <fastapi_restly.views.RestView.handle_get_one>` calls
  `authorize("get_one", ...)`.
- The route calls `self.authorize(...)` itself. A route that builds its own
  query does this, as the count route in
  [Use the scope in your own query](#reading-the-scope) does. This is a call
  to your own method, so Restly does not check the name. Use a name from the
  view's `Action` here too.

The loads and the business methods, such as
{meth}`get_one <fastapi_restly.views.RestView.get_one>` and
{meth}`update <fastapi_restly.views.RestView.update>`, never call
`authorize`. A custom route that only calls them checks nothing.

Write `authorize` so that an action name it does not know gets the strictest
rule, not no rule. The blog example does this: every action that is not a
read or a create needs the author. Then a new custom action is never open to
everyone. [Add a custom action route](#custom-action-route) shows the routes
themselves.

## See also

- [Scopes](scopes.md): which rows a caller can see, and the 404.
- [CRUD Routes](#view-request-steps): the steps of a route, and where
  `authorize` runs.
- [Request Context](context.md): who is calling.
- [Errors](errors.md): the exceptions to raise, and how errors
  look.
