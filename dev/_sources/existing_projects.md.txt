# Existing Projects

Restly adds views to a FastAPI application that you already have. It does
not replace the application, and it does not need its own project layout.
Three facts make this work:

- {func}`fr.include_view() <fastapi_restly.views.include_view>` registers the
  routes of a view on any `FastAPI` app or `APIRouter`, next to the routes
  that are already there.
- There is no global Restly router. A view has routes only where you call
  `fr.include_view()`.
- There is no autodiscovery. Nothing scans your packages for views or models.
  You import each view and register it yourself.

Restly also needs one call to
{func}`fr.configure() <fastapi_restly.db.configure>` at startup, which tells it
where its database sessions come from; see
[Database & Configuration](#configure-restly).

To start a new project instead, see [New Projects](new_projects.md). That
page also shows the layout that we recommend as an application grows.

(add-to-existing-app)=

## Add a view next to your existing routes

Call `fr.include_view()` where you already compose your routes. Your
existing routers and the new views can share the same app or router. They
also share your login check and your database session:

```python
from fastapi import APIRouter, Depends, FastAPI
import fastapi_restly as fr

from .auth import require_login       # the login check your routes already use
from .db import SessionDep            # the database session your routes already use
from .orders import router as orders_router

app = FastAPI()
fr.configure(app, async_session_generator=SessionDep)

api = APIRouter(prefix="/api")

api.include_router(orders_router, prefix="/orders")  # existing FastAPI routes


class UserView(fr.AsyncRestView):
    prefix = "/users"
    dependencies = [Depends(require_login)]
    model = User
    schema = UserSchema


fr.include_view(api, UserView)  # registers the /api/users CRUD routes

app.include_router(api)
```

You adopt Restly one resource at a time. In the example, the orders routes
stay hand-written, and the users routes come from `UserView`. If you add a
`ProductView` later, the orders router does not change.

`require_login` runs before every route of the view; see
[Run a dependency on every route](#run-a-dependency-on-every-route).

`SessionDep` is the alias from FastAPI's own docs:
`SessionDep = Annotated[AsyncSession, Depends(get_db)]`. Here `get_db` is the
function that yields your database session. If your code uses
`Depends(get_db)` without an alias, pass `get_db` itself:
`async_session_generator=get_db`. A sync app passes its alias or its `get_db`
as `session_generator`, and its views are `fr.RestView`. Before you pass one
of them, check the two rules for `get_db` in the next section.

FastAPI calls `get_db` once for each request, so the view and your
dependencies that use the same alias, such as `require_login`, get the same
session. An override of `get_db` in `app.dependency_overrides` gives the
views their session too, so a test setup that overrides `get_db` keeps
working; see
[Use the view's session in your own dependencies](#share-request-session).

:::{admonition} Details
:class: details

`fr.include_view()` also works as a class decorator;
[Views](#register-a-view) explains both forms. Pass `app` to
`fr.configure()`, also when the views are on a router. That call checks the
OpenAPI schema of the app for two classes with the same name, and
`fr.include_view()` on a router cannot do this; see
[Database & Configuration](#configure-restly). The check also covers the
routes that you had before Restly. So the first warning can name two classes
of your own, which OpenAPI already showed under long names; see
[Name your schemas](#name-your-schemas).

A plain FastAPI route can also sit next to a view, for an endpoint that is not
part of the CRUD routes:

```python
@api.get("/users/{id}/export")
async def export_user(id: int):
    ...
```
:::

(existing-get-db)=

## Two rules for your `get_db`

A `get_db` that works for your own routes can still break the views.

Create its sessionmaker with `expire_on_commit=False`, as Restly does:

```python
SessionLocal = async_sessionmaker(engine, expire_on_commit=False)
```

Restly reads the response from the object after the commit. With
SQLAlchemy's default, `expire_on_commit=True`, that read fails in an async
view with `MissingGreenlet`, so every `POST` and `PATCH` answers 500. A sync
view still works, but `snapshot(new)` in `after_action_commit` is empty.
Restly warns once for each view, sync or async, that writes through such a
session.

And `get_db` must not commit. A `get_db` that commits after the `yield` saves
changes that should be rolled back, such as those of a route that forgot to
commit. Remove that commit:

```python
async def get_db():
    async with SessionLocal() as session:
        yield session
        # no session.commit() here
```

:::{warning}
First add a commit to each of your own routes that writes. A route that
still relies on the commit in `get_db` answers 200, but its writes are lost,
and nothing warns you.
:::

[Build sessions with your own generator](#own-session-generator) has the
details of both rules.

(existing-code-that-commits)=

## Use your own code that commits

A view refuses a `session.commit()` in a write action, so a function of yours that
commits gives a 500 there. Remove the commit if you can. If other code needs that
commit, set `atomic_write_actions = False` on the view, or leave that route as a
plain FastAPI route. With that setting, a write action of the view is no longer
one transaction: when a step raises after the commit, the client gets an error,
and what was committed stays saved. See
[Code that must commit in a write action](#atomic-write-actions).

(hand-written-crud-route)=

## Write one CRUD route by hand

To write one of the default CRUD routes yourself, leave it out of the view
with [`delete_endpoint = None`](#leave-out-routes) and add your own FastAPI route:

```python
class UserView(fr.AsyncRestView):
    prefix = "/users"
    model = User
    schema = UserSchema
    delete_endpoint = None


fr.include_view(api, UserView)


@api.delete("/users/{id}", status_code=204)
async def delete_user(id: int):
    ...
```

`UserView` still serves list, create, read and update. Your FastAPI route
serves DELETE. When the HTTP contract stays the same and only the logic
changes, override a business method instead, such as
{meth}`delete <fastapi_restly.views.RestView.delete>`. For a different status
code, response shape or query interface, see the page of the route, such as
[Delete](crud_delete.md).

(move-back-to-fastapi)=

## Move a resource back to plain FastAPI

A resource has Restly routes only where you call `fr.include_view()`. To move
it back to plain FastAPI, remove that call and register an `APIRouter` with
the same prefix and path operations. Your models, schemas, dependencies and
session setup can stay where they are.

(replace-hand-written-router)=

## Replace a hand-written router with a view

Before you replace a hand-written CRUD router with a
{class}`RestView <fastapi_restly.views.RestView>`, compare the two HTTP
contracts:

1. Map your routes to the default CRUD routes of the view: `GET /`, `POST /`,
   and `GET`, `PATCH` and `DELETE` on `/{id}`
   ([the exact contract](#default-crud-behavior)). Other routes on the
   router, such as exports and actions, become custom routes on the view or
   stay as plain FastAPI routes next to it.
2. A route that differs in one option, such as its name, its status code or its
   path, stays on the view with
   {func}`fr.modify_route <fastapi_restly.views.modify_route>`; see
   [Change one option of a route](#modify-route). Keep routes with another
   contract out of the change. For example, a `PUT` update that replaces the whole
   row can stay hand-written: leave it out with `update_endpoint = None` until
   you change its contract. A route that stays outside the view must name
   its path parameter as the view does: `id`, as in `PUT /products/{id}`, or
   the name that you set with [`id_path_param`](#id-path-param). OpenAPI does not
   allow `/products/{product_id}` next to `/products/{id}`, and Restly cannot
   check a route outside the view.
3. Write tests before you change anything. Test the responses of the old
   router with [`RestlyTestClient`](#test-clients). Then replace the router
   with the view and run the same tests again. A changed payload or status
   code then shows at once.

A resource in the middle of this change looks like this:

```python
class ProductView(fr.AsyncRestView):
    prefix = "/products"
    model = Product
    schema = ProductSchema          # match your old response shape exactly
    delete_endpoint = None          # the old DELETE returns the object


fr.include_view(api, ProductView)
api.include_router(legacy_delete_router)  # until the contract is changed
```

## Keep your engine and your models

Restly can use the database setup and the models that your application
already has:

- [Reuse your existing engine or sessionmaker](#reuse-existing-engine)
  shows how to give your engine to `fr.configure()`, for an app that has no
  session generator.
- [Use your existing models](#existing-models) shows what Restly needs from
  your models.

## See also

- [Database & Configuration](database.md): the engine, the sessions, and
  `fr.configure()`.
- [Nest a resource under its parent](#nested-resources) and
  [Receive a webhook](#receive-a-webhook): shapes that your existing app
  probably has.
