# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

## [0.16.0] - 2026-12-31

This release is stricter about what a client can write. It closes a security
problem in schemas with `extra="allow"`; see Security below. A view refuses a
field that the model cannot store. A write answers `409`, not `500`, when
another request deleted the row first. `fr.configure()` takes the session
dependency that your application already has. To upgrade, work through these
steps. A step marked "Silent" gives no error when you miss it.

1. Silent: an async session of Restly now has `autoflush` on, as a sync
   session has. This is SQLAlchemy's default. In a route of your own and in
   `before_action_commit`, a query now first writes the changes that are
   still pending in the session, and it finds the rows that you added before
   it. An error of the database, such as a duplicate name, can then come
   from that query. A query can also write an object that is not complete
   yet, and fail. Put `with self.session.no_autoflush:` around such a query.
   Nothing changes in `create`, `update`, `delete` and a `write_action`
   block: Restly turns autoflush off there. Nothing changes either when you
   pass your own session factory or session generator to `fr.configure()`.
2. Silent: when a view overrides `authorize`, OpenAPI now lists `403` on each
   of its routes with a write method. The override can also be on a base class
   or on a mixin. The routes answer as before; only the spec changes. A client
   that you generate from the spec gets the new response, and a test that
   compares the spec changes. If you documented the `403` of these routes
   yourself, you can remove that, unless it has an error model. Keep the `403`
   that you documented on a read route: Restly does not add it there. To leave
   the `403` out on a route that refuses no caller, set its status code to
   `None`, as in `responses={403: None}`. An error model that you document for
   `403` on the app, the router, the view or the route stays. With
   `app.include_router(router, responses=...)`, set `responses = {403: None}`
   on your base view to keep that model.
3. A route that uses Restly's session now fails with
   `RestlyConfigurationError` when a request gets two sessions from the
   generator that you pass to `fr.configure()`. This happens when your own
   dependencies use `Depends(get_db, scope="function")` and you pass `get_db`.
   Pass the alias of your session instead:
   `fr.configure(async_session_generator=SessionDep)`. If you have no alias,
   pass the same `Depends(...)`. It can also happen with
   `Security(..., scopes=[...])`; the error says what to do. Before, there was
   no error: the view did not commit what your dependencies changed in their
   session. If a dependency needs a session of its own, open one there with
   `fr.open_async_session()` or `fr.open_session()`.
4. A view does not register when a client can send a field that Restly cannot
   write onto the model. Restly writes a column, a relationship, and any
   attribute with a setter, such as a property. The error names the field.
   Before, the value was often lost without an error. For each field, choose
   one:
   - The client may not send it, such as a computed total: mark it
     `fr.ReadOnly`.
   - Your `create` or `update` handles it: mark it `fr.CustomWrite`. Do this
     too when your method builds the object itself.
   - It goes into other columns: give the model a property with a setter.
   - It is a mistake, such as a typing error in the name: correct it. On a
     dataclass model, `note: Mapped[str] = ""` is not a column. Write
     `note: Mapped[str] = mapped_column(default="")`.

   The same error comes on a request when a custom route passes a body of its
   own to `handle_create` or `handle_update`, and from the functions in
   `fr.objects`. It comes on each request, so call each of these routes once.
5. A view on a model with subclasses, as with single table inheritance,
   answers 422 when a client sets a field that the class of the row does not
   have. Before, an update lost the value, and a create failed with a
   `TypeError`. `null` and the default of the field are still accepted.
6. Silent: when the schema of a request body has `extra="allow"`, Restly no
   longer writes the keys that the schema does not declare. If your
   application needs one of them on the model, declare it as a field, or read
   it from `data.model_extra` in your own `create` and `update`. The same
   holds for a value that your code adds to such a body, with
   `data.tenant_id = ...` or with `data.model_copy(update=...)`. Set it with a
   [column default](https://www.fastapi-restly.org/models.html#server-stamped-fields),
   or on the object after `super().create(data)` or `super().update(...)`. In a
   create, that works only when the constructor of the model does not require
   the value. A document in a JSON column keeps its extra keys.
7. When a schema has `extra="allow"` and a field has an alias, such as
   `userRole` for `user_role`, a client that sends both names gets a 422.
   Without `populate_by_name`, `user_role` alone gives it too. This also holds
   in a document of a JSON column.
8. Restly finds more schemas that let a client write a SQLModel table row, and
   refuses to register the view, as it did for the others. The new case is a
   nested schema with a field whose type is a table class that comes later in
   the file. The error names the field and says what to use instead.
9. `fr.configure()` raises when you pass more than one of the URL, the engine
   and the sessionmaker of one kind, such as `database_url` with `engine`.
   Pass only one. Restly already used the sessionmaker before the engine, and
   the engine before the URL, so keep that one.
10. Silent: a create, an update, a delete and a `write_action` block raise
    `fr.exc.Conflict` in place of SQLAlchemy's `StaleDataError`, as they do for
    an `IntegrityError`. So an `@app.exception_handler(StaleDataError)` no longer
    runs for them, and the client gets a `409`. Handle `fr.exc.Conflict` there,
    and look at its `__cause__` for the `StaleDataError`. Change an
    `except StaleDataError` around a block in the same way. Inside a
    `shared_write_action_commit()` block, the error stays a `StaleDataError`.
11. Silent: `fr.schemas.ALL_COLUMNS` marks the `version_id_col` of a model
    `ReadOnly`, unless your application sets the version itself. The create and
    update bodies no longer have the field, and a value that a client sends is
    ignored. To compare the version of the client with the row, see
    [Refuse a change to an old version](https://www.fastapi-restly.org/errors.html#version-conflict).
    When the constructor of the model requires the column, each create now fails
    with a `TypeError`. Declare the column as `mapped_column(init=False)`.
12. Silent: a class that you give to `fr.schemas.derive_create_schema()` keeps
    its name when the name already ends with `Create`. So `UserCreateCreate` in
    OpenAPI is now `UserCreate`. The same holds for `Update` and
    `derive_update_schema()`. A client that you generate from the spec gets
    the new name. When a custom route takes the class that you wrote, OpenAPI now
    has two classes with one name, and Restly warns. Name the schema of the view
    there with `ViewCreate`.
13. Silent: on a list with list params that you wrote, a sort key goes through
    each nested schema class only once, as on the lists that Restly generates. So
    `sort=parent.parent.name` gives a `400` when both steps have the same schema
    class. The same holds for a filter key in raw query params that you pass to
    `fr.query.apply_list_params()`. A filter that you declare as a field still
    works. To keep such a sort key, use another class for the second step; see
    [the list keys of related rows](https://www.fastapi-restly.org/filtering.html#relation-filtering).
14. Silent: OpenAPI shows a `404` on each route of a view when the prefix of its
    `APIRouter` has a path parameter, such as `/projects/{project_id}`, as it
    already did for a parameter in the prefix of the view. When your app
    documents an error model for `404`, set `responses = {404: None}` on the view
    to keep that model.

### Security

- With `extra="allow"` on a schema, a client could write every column of the
  model: a `ReadOnly` field, a column that the schema does not declare, a
  foreign key without its check, and the primary key. The view wrote each key
  that the client sent. When a field had an alias, such as `userRole`, a
  client could also send `user_role`. That value was written without the
  checks of the field, and your `authorize` did not see it. This also worked
  in a document of a JSON column. Versions 0.5.0 to 0.15.0 have this problem.
  If you stay on one of them, remove `extra="allow"` from the schemas of your
  views and of their JSON documents.

### Added

- `async_session_generator` and `session_generator` of `fr.configure()` also
  take the `Annotated` alias of your session, such as FastAPI's `SessionDep`,
  or a `Depends(...)`. So a view can share the session of an application that
  uses `Depends(get_db, scope="function")`.
- `fr.CustomWrite[T]` marks a field that your own `create` or `update`
  writes, such as tags that a client sends by name. Restly checks the value
  and does not copy it onto the model.
- A view without a `prefix` can put its list at the path of its router, as in
  `APIRouter(prefix="/contacts")`. Before, `fr.include_view` failed with
  "Prefix and path cannot be both empty".
- The docs show a shorter way to declare a field that only a create sets, such
  as a password: a subclass of the main schema, given to
  `fr.schemas.derive_create_schema()`. The update schema keeps the checks of
  the main schema. See
  [Write the create and update schemas yourself](https://www.fastapi-restly.org/schemas.html#explicit-write-schemas).

### Fixed

- An update that changes a value answers `409`, not `500`, when another request
  deleted the row after this one loaded it. On a model with a
  `version_id_col`, an update or a delete also does so when another request
  changed the row. Without that column, the last change wins.
- The `repr` of a model on `fr.ModelDefaults` leaves out a field with
  `repr=False`, as a dataclass does. Before, it showed the value, such as a
  password hash in a log.
- A client could sort through any number of relationships, as in
  `sort=parent.parent.parent.name`, on a view with hand-written list params and
  a schema that nests itself. Each step is a join, and a long key gave a `500`
  on SQLite. `fr.query.apply_list_params()` had the same problem with a filter
  key when it got the raw query params. See step 13. The list params that Restly
  generates did not have this problem.
- `fr.configure()` took a URL and an engine together. The app used the engine,
  and `fr.testing.configure_tests(alembic_upgrade=...)` migrated the database
  of the URL. See step 9.
- With FastAPI 0.129 or later, OpenAPI shows the `Content-Range` header, with the
  total, on the list of a react-admin view.
- A response with a nested schema failed with a `500` when that schema had a
  `WriteOnly` field and the related row could not give a valid value for it. An
  example is the author of an article, when a user has a `password_hash` and no
  `password`. A `POST` had then already saved the row. The view now reads such
  a related row without its `WriteOnly` fields. An error at any other field, or
  from a validator that refuses the row, still fails.
- An async view answered `500` for a relationship three levels deep, when the
  schemas in the file came before the schemas that they name. Restly did not
  see the deepest relationship, so it did not load it.
- `fr.schemas.derive_response_schema()` raised a `TypeError` for a class that it
  had built itself, and for a subclass of such a class.
- A write of one of your dependencies was lost without an error when your
  application used the session generator with `scope="function"`, or in some
  cases with `Security(..., scopes=[...])`. The view had a session of its own,
  and committed only that one. Restly now raises at the first request, and the
  error names the dependency and says what to change.
- A second `fr.configure()` with the same session generator no longer raises
  after you registered a view, when the generator is a method, such as
  `db.session`.
- A value from a client was lost without an error when the model had no
  attribute for the field: in an update, and on a SQLModel table in a create.
  A value for a `column_property` with a SQL expression was lost too. Now the
  view does not register.
- `fr.schemas.ALL_COLUMNS` marks a `Computed` column `ReadOnly`. Before, a
  client could send it, and the database refused the write.
- A create sets a property with a setter on every kind of model. Before, it
  failed with a `TypeError` on a dataclass model, such as each model on
  `fr.ModelDefaults`, and lost the value on a SQLModel table.
- An `fr.IDRef` or `fr.IDSchema` field with the name of a property with a
  setter gives the row to the setter. Before, Restly dropped it.

### Changed

- The async session factory that `fr.configure()` builds keeps SQLAlchemy's
  default `autoflush=True`. Before, it set `False`, so a query in the same
  code found other rows on an async view than on a sync view.
- A route of a CRUD view documents `403` when its method is `POST`, `PUT`,
  `PATCH` or `DELETE` and the view overrides `authorize`. Before, it
  documented only the `403` of a scope, and you added the one of `authorize`
  with `responses`.

## [0.15.0] - 2026-12-24

This release closes gaps in the access rules of a view. A view must set
`schema`, and a create or an update cannot put a row outside the scope. On an
async view, the methods that build the response are now `async def`. A new
setting, `id_path_param`, names the id in the path of the item routes. To
upgrade, work through these steps. A missed step fails with an error. A step
marked "Silent" gives no error when you miss it.

1. A view with a model must set `schema`. Add
   `schema = fr.schemas.ALL_COLUMNS` to a view without one, and Restly
   generates the schema from the model, as before. Set `schema` on the class
   that sets `model`, also when that is a base view. On a subclass, `schema`
   replaces the `response_schema`, the `create_schema` and the
   `update_schema` that the base view sets. A client can then read or write
   more columns, such as the role of a user. The error for a view without a
   schema names the class, and lists the columns that a client can then read
   and write.
   For a model with a column that a client must not see or set, such as a
   password hash or a role, write a schema class.
2. A view with `fr.schemas.ALL_COLUMNS` fails when it registers, if a foreign
   key of its model names a table that is not defined yet. Import the model
   of that table first. Two models that name each other must both be defined
   before the view of either one. A direct call of `fr.schemas.derive_schema`
   fails in the same way.
3. Silent: a generated schema checks a foreign key column, as `fr.MustExist`
   does. A missing id now answers `404` with the name of the field, not `409`.
   An id that does not fit the column, such as a number that is too large,
   answers `404` too, not `422`. An id of a row that the `default_scope` of its
   model hides answers `404`; before, the write went through. The check reads
   that `default_scope`, so bind the values that it reads, such as
   `Current.user_id`, on the write routes too. A write runs one more `SELECT`
   for each model that its foreign keys name.
4. Silent: a create or an update answers `403` when the saved row is outside
   the scope that the view reads with: its `scope`, else the `default_scope`
   of the model, and a rule on the session. The write is undone. This holds
   for `POST`, `PATCH`, the `PUT` of a react-admin view, and each route that
   calls `handle_create` or `handle_update`. Before, the write went through,
   and the caller could not read the row again. A delete and a `write_action`
   block are not checked. Look at these four cases:
   - A route that moves a row out of the scope on purpose, such as a `PATCH`
     that sets `archived` on a view that hides archived rows. Pass the rules
     that must still hold, such as the owner of the row:
     `handle_update(id, data, scope=NoteClauses.mine)`. Do not pass
     `fr.clauses.UNSCOPED` there. It also removes the owner rule, so each
     user can then change the rows of other users.
   - A route without a caller, such as a sign-up. The check reads the values
     of the scope, such as `Current.user_id`, and without a value the request
     fails with `LookupError`. Pass `scope=fr.clauses.UNSCOPED` to
     `handle_create`. This does not remove a rule on the session, such as a
     tenant rule. For that rule, see "Sign up a new tenant" on the
     Multi-Tenancy page of the docs.
   - A scope that reads another row, such as the members of a project. Add
     the first member in `create`. The check runs before
     `before_action_commit`, so there it is too late.
   - A write route that does not bind the values of the scope yet. Bind them,
     as on the read routes.
5. Silent: a create or an update runs one more `SELECT`, of the primary key
   through the scope. A test that counts statements counts one more. A test
   that creates a hidden row through `POST` needs another way to create it,
   such as a session.
6. On an `fr.AsyncRestView`, `to_single_response` and `to_list_response` are
   `async def`. Write an override with `async def`, and call
   `await super().to_single_response(obj)` in it. A plain `def` override fails
   when Python creates the class. A route that calls these methods writes
   `await self.to_single_response(obj)`, so a plain `def` route that calls one
   becomes `async def`. Without `await`, the request fails, and Python warns
   that the coroutine was never awaited. Also look at your hooks: without
   `await` in `after_action_commit`, the request fails after the row is saved.
   A sync `fr.RestView` does not change.
7. A method of an `fr.RestView` or an `fr.AsyncRestView`, or of a mixin of one,
   must be `async def` where Restly awaits the method that it replaces, and a
   plain `def` where it does not. Another kind now fails when Python creates
   the class, and the error says what to write. Before, an
   `async def authorize` on an `fr.RestView` refused nothing, and an
   `async def delete` there deleted nothing. The methods of your routes may
   have either kind. A mixin that a sync and an async view share, and that
   overrides such a method, now needs two versions: one for each kind of view.
8. A mixin must come before the view class in the bases when both have a
   method or a setting of the same name: write
   `class NoteView(EnvelopeMixin, fr.RestView)`. After the view class, the
   method or the setting of the mixin has no effect, and the view class now
   fails with an error. Before, there was no error: a `scope` in such a mixin
   hid no rows, and `delete_endpoint = None` left the route in place. When the
   error names a `scope`, check what your clients could read. One case worked
   before: a mixin that subclasses `fr.views.BaseRestView` and overrides
   `to_single_response` or `to_list_response`. Put it before the view class
   too, because `fr.RestView` and `fr.AsyncRestView` now define these two
   methods.
9. A route that yields its rows fails when the view registers if it declares
   the response with `response_model=ViewResponse` or as
   `list[ViewResponse]`. Declare `-> AsyncIterable[ViewResponse]`, or
   `-> Iterable[ViewResponse]` for a plain `def`. FastAPI filters the items
   of a stream only from version 0.141 on. An older FastAPI sends every
   attribute of the row, also a `WriteOnly` column, so there, return a list
   in place of a stream. Also check each route that yields rows without a
   response type. Restly does not refuse it, and it sends every column, as
   before.
10. Silent: OpenAPI now lists `409` on each route of a CRUD view with a write
    method, and `403` on the create and update routes of a view with a
    scope. Restly answered the `409` before, and the spec did not show it.
    The `403` is new; see step 4. A `POST` that takes a generated schema with
    a foreign key lists `404` too. A client that you generate from the spec
    gets the new responses, and a test that compares the spec changes. To
    leave one out, set its status code to `None`, as in
    `responses = {409: None}`. An error model that you document for the same
    status on the app, the router or the view stays. With
    `app.include_router(router, responses=...)`, set
    `responses = {403: None, 404: None, 409: None}` on your base view to keep
    that model.

### Added

- `fr.schemas.ALL_COLUMNS`: the value of `schema` for a view whose schema
  Restly generates from the model.
- `scope=` on `handle_create`, `handle_update` and `handle_delete`: a clause
  that replaces the scope of the view for that call, as on the read handlers.
- `id_path_param`: the name of the id in the path of the item routes, as in
  `id_path_param = "project_id"` for `/projects/{project_id}`. The endpoint
  methods keep their parameter `id`. Contributed by
  [Dino Hensen](https://github.com/dhensen) in
  [#10](https://github.com/rjprins/fastapi-restly/pull/10).

### Changed

- On an async view, `to_single_response` and `to_list_response` are
  `async def`, so an override can await, for example to read a value from
  the database.
- On an update, Restly does not check a `MustExist` id that the row already
  has. So a client that sends a whole row back, as react-admin does, can save
  a row whose foreign key names a row that a scope hides by now. This holds
  only for a field that the response of the view shows.
- Every method of an `fr.RestView` or an `fr.AsyncRestView` that Restly calls
  must have the right kind, `async def` or `def`. Before, Restly checked this
  only for `apply_list_params`, `apply_filters`, `where_id` and `not_found`.
- A route of a CRUD view documents `409` when its method is `POST`, `PUT`,
  `PATCH` or `DELETE`, and `403` on the create and update routes of a view
  that reads with a scope. Before, it documented only `404`.
- A view class fails when a mixin comes after the view class of Restly in
  the bases, and both have a method or a setting of the same name. Before,
  the one of the mixin had no effect, and nothing said so.
- Restly leaves out its own `404` in OpenAPI when the app, the router or the
  view documents that status, or all errors with `"4XX"` or `"default"`.
  Before, it replaced the `404` of the app or the router.

### Fixed

- On Python 3.11, a `functools.partialmethod` of an `async def` function got
  the error for a plain `def` on an async view.
- A view whose `schema` is a `SchemaType` did not register with
  `warn_on_misuse=True`: it raised `AttributeError`.
- A custom route with `id: IDType`, a `Path(...)` on that parameter, and a
  path parameter that nothing reads, such as `/by/{name}`, raises an error
  when the view registers. Before, the view registered, OpenAPI showed a path
  parameter `id` that the path does not have, and each request answered `422`.

### Security

- A view must set `schema`. Before, a view without one gave every column of
  its model to a client: to read, to write, to filter and to sort. This also
  held for a column that you added to the model later.
- A generated schema checks a foreign key to the primary key of another
  model. Before, with a tenant rule on the session, a client could create a
  row under a parent of another tenant, or move a row there. The docs name
  [the foreign keys without a check](https://www.fastapi-restly.org/schemas.html#auto-generated-schemas).
- On a sync `fr.RestView`, an `async def authorize` refused no request, and
  Python only wrote a warning to the log. Now the view class fails.
- A route that yields rows and has `response_model=ViewResponse` sent the
  `WriteOnly` columns too. Now the view does not register.
- A create or an update cannot put a row outside the scope of its view.
  Before, a client could create a document for another owner, or give one
  away.

## [0.14.0] - 2026-11-09

This release adds `SchemaType`, a type that depends on the view,
`fr.modify_route`, pages with `limit` and `offset`, and a setting for the list
response. The settings for a view's schemas now have names that end with what
they are. Each filter key has the type of its field, and a field has only the
keys that work for it. To upgrade, work through these steps. A missed step
fails with an error. A step marked "Silent" gives no error when you miss it.

Names:

1. Rename the settings `schema_response`, `schema_create`, `schema_update` and
   `schema_list_params` to `response_schema`, `create_schema`, `update_schema`
   and `list_params_schema`.
2. Rename the marker `fastapi_restly.views.ViewID` to `IDType`.
3. Rename `fr.schemas.derive_schema_response`,
   `fr.schemas.derive_schema_list_response` and
   `fr.query.derive_schema_list_params` to `derive_response_schema`,
   `derive_list_response_schema` and `derive_list_params_schema`. A parameter
   `schema_response`, here and in `apply_list_params`, `FilterKey` and
   `SortKey`, is now `response_schema`.
4. Rename `fr.views.PaginatedEnvelope` to `fr.views.NumberedEnvelope`. The JSON
   stays the same. In OpenAPI, `NumberedEnvelope[Summary]` gets the name
   `NumberedEnvelope_Summary_`.

Responses:

5. Remove `to_response` and `ResponseShape`. In a custom route, declare
   `-> ViewResponse` or `-> ViewListResponse`, and return the row or the
   `ListResult`. For `ResponseShape.EMPTY`, return
   `fastapi.Response(status_code=204)`. Move an override of `to_response` to
   `to_single_response`, or to endpoint methods on a base view; see "Change
   the shape of every route" in the guide.
6. Silent: a default endpoint method that you call, such as
   `await super().get_one_endpoint(id)`, returns the row or the `ListResult`,
   not the response. Call `to_single_response` or `to_list_response` where
   you need the response, also in a test.
7. Silent: a route without a response model, or with a type without fields
   such as `dict[str, Any]`, that returns rows of the view's model, sends only
   the fields of the response schema. Before, it sent each column, also a
   `WriteOnly` one. To send more fields, declare a class. In async code, load
   each relationship that the response schema names, or the route raises
   `MissingGreenlet`.
8. Silent: a custom route without a response model that calls an override of
   `to_single_response` sends all fields of the model that the override
   returns. Declare `-> ViewResponse` on the route.
9. Silent: on a react-admin view, `GET /` has the list type as its response
   model. An override of `to_list_response` that returns data loses the
   fields that this type does not have. Set `list_response_schema` to the type
   that you send.
10. Silent: the default `delete_endpoint` returns `None`, not a `Response`. So
    `.status_code` on the result of `super().delete_endpoint(id)` fails, and a
    route with `status_code=200` that calls it answers `200` with `null`.

Routes and OpenAPI:

11. Silent: a custom route keeps the name of its method. `stats` on `ItemView`
    gets the summary `Stats` and the operation ID `stats_items_stats_get`,
    without `itemview`. So does a method named after a CRUD route on a plain
    `View`. A generated client gets the new IDs. To keep an ID, pass
    `operation_id`.
12. Silent: a CRUD route with a `name` of your own gets its summary and
    operation ID from FastAPI: `name="search"` on `/items` gives `Search` and
    `search_items_get`. To keep the old ones, pass `summary` and
    `operation_id`.
13. Silent: a CRUD view documents `404` only on a route with a path parameter
    or a reference in its body. Add
    `responses={404: {"description": "Not found"}}` to a custom route that
    answers 404 for another reason. `BaseRestView.responses` is now `{}`.
14. Silent: a view on an `APIRouter` with tags of its own gets no tag from its
    prefix. To keep that tag, set `tags = ["Widgets"]` on the view.
15. Silent: OpenAPI no longer has `x-resource-ref`. To keep it on a field, set
    `pydantic.Field(json_schema_extra={"x-resource-ref": "authors"})`.
16. Replace `include_routes` and `exclude_routes`: set each route that the
    view leaves out to `None`, as in `delete_endpoint = None`. `fr.ViewRoute`
    is gone.
17. A wrapper of a decorator that reads `self` from `args[0]` gets an
    `IndexError` on a method that a view inherits, and on a route with
    `list_params`. Write `def wrapper(self, *args, **kwargs)`. Silent: on these
    methods, `self` comes as a keyword. So code under `if args:` no longer
    runs, also a permission check, and a cache key made from `kwargs` holds
    `self`.

Views that no longer register:

18. A view raises an error when it registers with one of these:
    - Two paths that differ only in the names of their parameters, such as
      `/users/{id}` and `/users/{user_id}`. Use one name.
    - A custom route with `id: IDType` and a path parameter that nothing
      reads, such as `/by/{name}`.
    - Two routes on the same path and method, such as `@fr.get("/{id}")` next
      to `get_one_endpoint`. Replace `get_one_endpoint`, or set it to `None`.
    - A route that reads a key of its list params itself, such as `limit` next
      to `list_params`. Read it from `list_params`, or rename the parameter.
    - List params of your own with two fields for one query key.
    - A subclass of `PagedListParams` or `OffsetListParams` that declares a
      page field again. Set the default and the bounds on the pagination.
    - A `page_size` or `limit` field with the default `None`. Give it a
      number.
    - A SQLModel table class as `schema`, `create_schema` or `update_schema`,
      or in a field that a client can write. Use a class without
      `table=True`. To let a client choose a row, use `fr.MustExist`,
      `fr.IDRef` or `fr.IDSchema`. To only show the row, mark the field
      `fr.ReadOnly`. The `derive_*_schema` functions refuse such a class too.
    - A subclass of a SQLModel table class as `response_schema`, as the items
      of `list_response_schema`, or inside a schema of the view.

Filters and list params:

19. Silent: only `__in` and the new `__not_in` split a value at commas.
    `?status=a,b` now looks for the text `a,b`, and `?status__ne=a,b` hides
    almost nothing. Search your clients for such URLs, and write
    `?status__in=a,b` or `?status__not_in=a,b`. On a type other than text,
    `?id=1,2` gets `422`. The spaces around each value of `__in` and
    `__not_in` are removed.
20. Silent: `__icontains` looks for the whole text, so
    `?name__icontains=john%20doe` looks for `john doe`, not for each word. For
    each word, write a filter of your own; see "Search for text" in the guide.
21. A key that takes one value gets `422` when it comes twice. Change
    `?name=a&name=b` to `?name__in=a,b`. Silent: `__in` and `__not_in` read
    each value of a repeated key.
22. A filter value that fails gets `422` in the form of FastAPI, not `400`,
    and `loc` names the key. A react-admin filter keeps `400`. Silent: a
    handler for `RestlyHTTPError` no longer gets these errors; a handler for
    `RequestValidationError` does.
23. Silent: a filter value no longer has the bounds of its field, such as
    `gt=0`, so `?price=-1` gets `200` with no rows. A number must be between
    `-1e50` and `1e50`, with at most 50 digits after the point. A value that a
    bound kept from a `Numeric`, `Float`, `Uuid` or dialect column now reaches
    the database, which can answer `500`. Write such a limit in a field
    validator.
24. Silent: the fields of generated list params hold the type of their field,
    not text: `list_params.price__gte` is a `Decimal`. Code that sets a value
    without validation, as with `model_copy(update=...)`, must set that type,
    such as `True`, not `"true"`.
25. Silent: `__ne` keeps the rows where the field is NULL. To leave them out,
    add `&status__isnull=false`.
26. Silent: a dotted filter key uses a `LEFT OUTER JOIN`. So
    `?vendor.id__isnull=true` finds the rows without a vendor, and
    `?vendor.name__ne=acme` keeps them.
27. These keys are gone, and a request with one gets `422`. Search your
    clients for them. Silent: on a view with
    `unknown_query_params = "ignore"`, such a request gets `200`, with the
    rows that the other keys find.
    - `__contains`. Use `__icontains`, or a filter of your own when the case
      counts. In list params of your own, a field `name__contains` gets `400`.
    - `__isnull` on a column that cannot be NULL.
    - `__gte`, `__lte`, `__gt` and `__lt` on a text column, unless the field
      is a `date`. On a field of type `Any`, also on a column type without an
      order, such as `Uuid` or `Boolean`.
    - `__icontains` on a column that does not hold text, and on an enum, a
      `Literal` or a `bool`. A field such as `HttpUrl` on a text column gets
      it.
    - The Python name of a field with a `serialization_alias`. A key now has
      the name that a response shows.
    - A sort key on a field whose public name starts with `_`, such as `_id`.
      Give the field another alias.
28. Silent: in `exclude_filters`, a name without a suffix leaves out every key
    of the field, also `name__in`. To keep the other keys, list them in
    `include_filters`.
29. The key settings `include_filters`, `exclude_filters`, `include_sort_keys`,
    `exclude_sort_keys` and `default_sort` take the Python names of the
    fields, also in each part of a dotted key. An alias there fails when the
    view registers. The URL stays the same.
30. A field with the name of a page or sort parameter raises
    `RestlyConfigurationError`, not `ValueError`.
31. Generated list params forbid a key that they do not have. In a route
    outside a view, with `Annotated[ListParams, Query()]`, an unknown key gets
    `422`.
32. A filter value that a validator turns into `None`, such as empty text,
    gets `422`, also inside `__in` or `__not_in`. Before, `?note=` found the
    rows where `note` is NULL. Send `?note__isnull=true` for these rows.
33. Silent: a dict that you pass as list params, such as
    `view.get_many({"id__in": allowed_ids})`, keeps its values. An empty list
    on `__in` matches no rows, where it matched every row. A set or a tuple
    holds several values. `None` as a value gets an error; leave the key out.
34. Silent: a field of another type over `Mapped[str]` now stores the text
    that a response shows. A filter does not find a row that an earlier
    version stored with other text, such as `1` for `true` on SQLite. Write
    the new text into these rows.

### Added

- `fr.modify_route`: change the options of a route that a view inherits, as
  in `create_endpoint = fr.modify_route(status_code=200)`.
- `atomic_write_actions = False`: code in a write action may commit, for a
  library that must. The action then has no savepoint.
- `fr.OffsetPagination` and `fr.query.OffsetListParams`: pages with `limit`
  and `offset`. `fr.Pagination` is the base class of the pagination settings.
- `__not_in`, on each field that has `__in`.
- `fastapi_restly.views.SchemaType(fn)`: a type that depends on the view.
- `list_response_schema`: the class of the list response. A list type, such
  as `list[UserSummary]`, sends a JSON array.
- `fr.schemas.derive_create_schema` and `fr.schemas.derive_update_schema`.
- A marker in the `model` of `responses=` gets the type of the view.
- You can read a view's schemas before it registers, as in
  `UserView.response_schema`.
- `None` in `responses` leaves a status code out of the spec, as in
  `responses = {404: None}`.
- `warn_on_misuse=True` warns about a method that replaces an inherited route
  and has no route decorator.

### Changed

- Each filter key in OpenAPI has the type of its field, such as `integer`.
- A view on a router with tags gets no tag from its prefix.
- A field whose public name has `.` or `__` gets no keys, and its view
  registers. Before, it raised `ValueError`.
- Restly builds a view's schemas when something first reads them.
- Registration raises `RestlyConfigurationError` for a schema setting of the
  wrong type, a marker in a setting or in a plain field, and a list response
  schema that `GET /` cannot fill.
- Two views with the same schema and model share one create schema and one
  update schema.
- A subclass of a view with a new `schema` gets the function of its base view
  back, or Restly's default.
- A subclass of a derived class can declare a field of `omit` again.
- The check for two classes with one name in OpenAPI also runs on an app with
  only plain views.
- On SQLite, Restly sends no `BEGIN` of its own before the savepoint of a
  write action. A write on aiosqlite with `autocommit=True` is saved again.
  See "Transactions on SQLite" in the guide.
- The error for a view that defines a handler, `get_one`, `get_many` or
  `select` says that you cannot override the method.
- The guide has a group "CRUD Routes", with a page for each route. "Request
  Lifecycle & Hooks" is gone.

### Removed

- `include_routes`, `exclude_routes` and `fr.ViewRoute`. Use
  `delete_endpoint = None`.
- `to_response`, `ResponseShape` and the filter `__contains`. See the upgrade
  steps.
- The `x-resource-ref` extension in OpenAPI.

### Fixed

These gave a 500, an error or wrong data before:

- `before_action_commit` after a `session.rollback()` or a `session.close()`
  in the write action.
- A filter on a `Literal` or an enum of numbers, and on an `Any` field over an
  `Enum` column with the value of a member.
- A field of another type over `Mapped[str]`, such as `HttpUrl`, `UUID`,
  `date` or `bool`. It now stores the text that a response shows.
- A filter on a `pydantic.Json` field, and a filter value that becomes a list
  or a dict.
- List params of your own: a route key next to `extra="forbid"`, a page field
  with only a `validation_alias`, and renamed page parameters.
- A marker inside a generic class, as in `Data[ViewResponse]`, or in a type
  alias.
- A subclass of a derived class: it could write a `ReadOnly` field, or it
  required a `WriteOnly` field.
- A SQLModel table class as `schema`: each create gave a 500.
- `/openapi.json` with a `pydantic.v1` class, on FastAPI 0.119 to 0.127.
- A decorator that reads the request from `args` or `kwargs`, such as
  `@limiter.limit` of slowapi, on a method that a view inherits. slowapi
  names a limit after the module and the function, so two views in one module
  share the limit of a method with the same name.
- An `id_type` with metadata that cannot be hashed, and `id: "IDType"` with
  quotes under `from __future__ import annotations`.

Other fixes: OpenAPI shows `page_size` without `null`, and the list of a
react-admin view as an array. A pagination checks its envelope when you
create it. The error for list params without page fields names
`fr.OffsetPagination`. `warn_on_misuse=True` no longer warns about
`session.commit()` on a plain `fr.View`.

### Security

- A field with a secret type in a union, such as `SecretStr | int`, has no
  filter or sort keys. Before, `?code__icontains=12` let a client find the
  hidden value.
- A SQLModel table class in a field that a client can write fails when the
  view registers. Before, `{"team": {"id": 777, "is_admin": true}}` on a field
  `team: Team` wrote that row, with any id and any column.

## [0.13.0] - 2026-11-01

This release adds `fr.models.PydanticJSON`, a JSON column that holds a
Pydantic type, and runs each write action in a savepoint. To upgrade, work
through these steps. A missed step fails with an error. A step marked
"Silent" gives no error when you miss it.

1. In `fr.configure()`, rename `session_generator=` to
   `async_session_generator=`, and `sync_session_generator=` to
   `session_generator=`.
2. Silent: SQLAlchemy now calls the `before_commit` and `after_commit`
   listeners of a session twice for a write action. The first call is for
   the savepoint. To run only at the commit, return early when
   `session.in_nested_transaction()` is true.
3. Move each `ReadOnly` field out of a document in a JSON column, into a
   column of its own.
4. Silent: a response now shows a NaN or an infinity as the text `"NaN"`,
   `"Infinity"` or `"-Infinity"`, not as `null`. A JSON column that Restly
   writes stores the same text. Check that your clients, and your own code
   that reads such a column, accept the text. To keep `null` in a response,
   set `ser_json_inf_nan="null"` in your schema.

### Added

- `fr.models.PydanticJSON(T)` and `fr.models.PydanticJSONB(T)`, JSON columns
  that hold a Pydantic type, such as `Address` or `dict[str, Address]`. On
  `fr.ModelDefaults`, `Mapped[Address]` alone gives such a column.
- `derive_schema` accepts a Pydantic model as the type of a column, as in
  `Mapped[Address] = mapped_column(JSON)`.
- The `env.py` of `restly new` writes these columns into a migration as
  `sa.JSON()` or `postgresql.JSONB()`. For an older `env.py`, copy
  `render_item` from the guide.

### Changed

- `fr.configure()` takes `async_session_generator` and `session_generator`,
  as it takes `async_engine` and `engine`. A generator of the wrong kind
  raises `TypeError`.
- Each outermost write action and `shared_write_action_commit()` block runs
  in a savepoint. An exception rolls back to it, so the session stays
  usable. Each write sends `SAVEPOINT` and `RELEASE SAVEPOINT`.
- What a route added to the session before a write action is written when
  the action begins, outside its savepoint.
- A response and a JSON column keep a NaN or an infinity as text; see "Keep
  NaN and infinity" in the guide. A response needs FastAPI 0.130 or later
  for it.
- A document with a `ReadOnly` field raises `RestlyConfigurationError`: a
  `PATCH` would set the field back to its default.
- Restly reads a row into the response class in lax mode, also for a strict
  class.
- `Envelope.data` is a `list`, not a `Sequence`.
- The `testing` extra needs `httpx2` 2.12.0 or later.

### Fixed

- A write that raised is no longer committed by the next write, and a caught
  `Conflict` no longer breaks the session.
- `RestlyUncommittedChangesWarning` no longer forgets a write when a later
  savepoint rolls back.
- On SQLite, a `session.begin_nested()` inside `shared_write_action_commit()`
  no longer commits its rows too early.
- A JSON column with a field such as `dict[str, Address]` or `list[datetime]`
  no longer gives a 500 error on each write. A secret in it raises
  `RestlyConfigurationError`.
- A JSON column stores the names of the fields, not their aliases, and no
  computed fields. It stores a `Json[T]` field as text. Before, each of these
  broke every response with the row.
- A document with a `Field(exclude_if=...)` field raises
  `RestlyConfigurationError`, as one with `Field(exclude=True)` does.
- A field on a JSON column gets only the `__isnull` filter and is no sort
  key. Other filters found no row on SQLite and gave a 500 error on
  PostgreSQL.
- `derive_schema` keeps each member of a union, as in
  `Mapped[Cat | Dog | None]`.
- A plain `View` that sets a `model` no longer fails when you register it.
- The react-admin list writes a NaN as text. Before, the list was not valid
  JSON.

## [0.12.0] - 2026-10-27

This release reworks how a view reads and writes. To upgrade, work through
these steps. A missed step fails with a message that names the replacement.
A step marked "Silent" gives no error when you miss it.

1. Declare a base of your own, `class Base(fr.ModelDefaults, DeclarativeBase)`,
   in place of `fr.DataclassBase`, and use `class Post(fr.IDMixin, Base)` in
   place of `fr.IDBase`. Use `Base` everywhere you used `fr.DataclassBase`,
   also in `alembic/env.py`. The tables stay the same.
2. Replace `fr.utils.CurrentSettingsMixin` with a `get_settings()` function.
3. Add `pydantic-settings` and `alembic` to the dependencies of your project
   if it uses them. Restly no longer installs them. A missed step fails with
   `ImportError`.
4. In `create` and `update`, call `super()`, change the object and return it.
   Drop `make_new_object`, `save_object` and each flush that only saved.
   Rename `schema_obj` to `data`.
5. Move a `get_one` or `get_many` override to `scope`, `where_id`,
   `not_found`, `to_single_response` or SQL on the model.
6. Pass `obj=` to `write_action`, also for a new object, in place of `as w`
   and `w.obj`.
7. Write each reference as `fr.MustExist[int, Model]`, in place of
   `fr.MustExist[int]` and `fr.RefExists`.
8. Declare your own actions in a class `Action` on the view, such as
   `class Action(fr.Action): PUBLISH = "publish"`, and pass
   `self.Action.PUBLISH` to `write_action`. A missed action fails when its
   route runs.
9. Let list params of your own on a view with pages subclass
   `fr.query.PagedListParams`, or set `pagination = None` on the view.
10. Silent: Restly now stores the times that clients send in UTC, also in a
    column without a time zone, and a response shows them with `Z`. If a
    column holds local times, give its field a validator that converts them.
11. Compare a time from the database with a time from a request through
    `fr.in_utc()`, as in `data.ends_at > fr.in_utc(obj.starts_at)`. A missed
    `<` or `>` raises `TypeError`. A missed `==` is silent: it is always
    `False`.
12. Silent: on PostgreSQL, an engine that Restly builds puts each session in
    UTC. Check SQL that depends on the time zone of the session, such as
    `date_trunc('day', created_at)`.
13. Silent: on SQLite, Restly now refuses a number that does not fit an
    `Integer` column, and text longer than a `String(n)` column. Give such a
    column a type that fits, such as `BigInteger`.
14. In a react-admin view, a field validator gets only its own field for a
    filter value, so `info.data` is `{}`. Use `info.data.get(...)`.

### Added

- `fr.ModelDefaults` and `fr.IDMixin`, for a base of your own.
- Hooks for the loads: `self.select()`, `where_id(id)` and `not_found(id)`.
- Markers for the view's own types, for routes on a base view or a mixin:
  `ViewID`, `ViewResponse`, `ViewListResponse`, `ViewCreate` and
  `ViewUpdate`.
- `include_routes`, the routes that a view serves.
- List settings: `include_filters`, `exclude_filters`, `include_sort_keys`,
  `exclude_sort_keys`, `sort_query_param`, `default_sort`, `sort_nulls` and
  `unknown_query_params`.
- `@fr.list_filter("key")`, a view method as the filter for a query key.
- `apply_filters(stmt, list_params)`: the filters, without the sort and the
  page.
- For list params of your own: `fr.query.PagedListParams`,
  `fr.query.FilterKey`, `fr.query.SortKey`, `fr.query.order_by_primary_key`
  and `fr.views.ReactAdminListParams`.
- `list[fr.MustExist[int, Model]]` checks each id of a list.
- A clause can go into the condition of another clause.
- `fr.UTCDatetime`, a `datetime` field in UTC, and `fr.in_utc()`.
- `fr.exc.RestlyExpireOnCommitWarning`, for a session that expires on commit.
- With `warn_on_misuse=True`, a warning for a writable field on a column that
  the model sets itself.

### Changed

Reads:

- `get_one`, `get_many` and `select` are final. `get_many` takes `where=`.
- `get_relationship_loader_options` is now `get_loader_options`.
- A model with a composite primary key needs `where_id`.
- A custom route that declares `ViewResponse`, or returns the view's model,
  goes through the view's response step.

Writes:

- The business methods no longer flush. Restly saves after them, so inside
  `create` the object has no id yet. Use `before_action_commit` or
  `session.flush()` for code that needs it.
- Business methods and `write_action` blocks run under
  `session.no_autoflush`.
- The request body is `data` everywhere, also in `fr.objects`.
- Restly checks the references after `authorize`, also in nested schemas.
- A write inside a `write_action` block joins its commit. A direct
  `session.commit()` there raises `RuntimeError`.
- A database conflict is a `fr.exc.Conflict` (409), with the `IntegrityError`
  as its `__cause__`. Catch `Conflict`, not `IntegrityError`.
- `new` and `old` in the hooks follow the row that the action is about.
- A replaced endpoint method gets the view's types only from the markers.
- A time without an offset is UTC, in bodies and in filters.
- A value that its column cannot hold gets a 422 or a 400, not a 500 on
  PostgreSQL. Restly checks only SQLAlchemy's generic integer and text types.

Lists:

- Dotted filter and sort keys are off by default. Turn them on with
  `include_filters = ("*", "*.*")` and `include_sort_keys = ("*", "*.*")`.
- An unknown or repeated sort key gets a 422.
- String enums, `Literal`s of strings and `Enum` columns get no range filters.
- NULLs sort last, on every database. `sort_nulls = None` gives the old order.
- A `dict`, `list` or JSON field is no sort key.
- The statement parameter is `stmt`, not `query`. On async views,
  `apply_list_params` is `async def`.
- The texts of a 400 name the problem, such as `Unknown sort key: 'nope'`.

React-admin:

- A filter value goes through the validation of its field, as in the
  generated filters. `null` works.
- A `sort`, `range` or `filter` with the wrong shape gets a 422.
- React-admin views refuse the key settings, `sort_query_param`,
  `default_sort` and `@fr.list_filter`.

Schemas and models:

- The update body keeps the type of each field, so `null` is valid only where
  the type allows `None`.
- In a generated schema, a field allows `null` only when its column is
  nullable, and each time column is a `fr.UTCDatetime`.
- In a generated create schema, a column with only an `insert_default` or a
  `server_default` is required. Add `default=None` to let clients leave it
  out.
- Models compare by identity. Their repr loads nothing.

Other:

- On PostgreSQL, an engine from a URL puts each session in UTC, and the
  `alembic/env.py` of `restly new` runs migrations in UTC.
- The test clients accept any 2xx status by default.
- `fr.clauses.UNSCOPED` is a `WhereClause`.
- `exclude_routes` is a `Collection`, not an `Iterable`.

### Removed

- Python 3.10.
- `fr.DataclassBase`, `fr.IDBase`, `fr.utils`, `fr.RefExists` and
  `fr.MustExist[int]` without a model. See the upgrade steps.
- The view methods `make_new_object`, `update_object` and `save_object`, and
  `run_write_action`. Use `super()` and `self.write_action()`.
- The dependencies on pydantic-settings and Alembic.
- `install_default_exception_handlers` and Restly's handler for
  `IntegrityError`. Register a handler for `fr.exc.Conflict`.
- `route_options`, `extra_query_params` and `react_admin_query_params`.
- The `warn_on_misuse` warning for CRUD routes on a plain `View`.

### Fixed

These gave a 500 or wrong data before:

- `?id=1` on PostgreSQL, and an id filter on a UUID key.
- A filter on an `Enum` column on PostgreSQL, and an `IntEnum` value.
- A list with pages of a model with a `json` column on PostgreSQL.
- A field of a secret type, such as `SecretStr`.
- A `timedelta` column: its view failed to register.
- A sort on a related field left out the rows without a related row.
- An expression for another table in `get_one` could change a wrong row.
- A field that the client left out stored `null` instead of the model's
  default.
- A react-admin filter: `"false"` matched the rows that are true, and a bad
  UUID gave a 500.
- A field name that ends in `_`, a flag type, a type alias, a `Sequence`
  field, `Annotated` inside `Optional`, and a schema that names itself.
- `restly new` after `pip install`.
- Many writes in one shared commit used memory that grew with the square of
  their number.

Other fixes give clearer errors, and fix type checking, FastAPI 0.115 and
Python 3.14.

### Security

- A generated schema marks each column with `init=False` as `ReadOnly`,
  foreign keys too. Before, a client could write such a column, such as a
  tenant column.

### Known issues

- A route that catches the error of a write action and goes on must put each
  write action in `session.begin_nested()`. See "When a write action raises"
  in the guide.
- On SQLite, a `session.begin_nested()` inside `shared_write_action_commit()`
  can commit its rows too early. See the warning in "Commit several writes
  together" in the guide.

## [0.11.0] - 2026-10-09

This release has many breaking changes. Before, we said to expect small
breaking changes in deeper extension points, and this release changes more
than that. If this affects your project: First of all, thank you for being one
of the very first users. Secondly, we are working towards the best API we can
make before freezing it in 1.0. That's when the promise of stability comes.
There will be more breaking changes every minor release until that time.

### Added

- `fr.NumberedPagination` and `fr.NoPagination` hold a view's pagination
  settings, including the model of the list response.
- A view can set its own response class with `schema_response`. A custom
  route can use `fr.schemas.derive_schema_response` and
  `fr.schemas.derive_schema_list_response` as its `response_model`.
- `fr.exc.RestlyDuplicateSchemaNameWarning` warns when two classes in the
  OpenAPI spec have the same name.

### Changed

- Names around lists and schemas follow the rules in CONTRIBUTING.md. A view
  that still uses an old name fails with an error that names the new one.
  - `listing_param_schema` is now `schema_list_params`.
  - `fr.ListingResult` is now `fr.ListResult`, and its `query_params` is now
    `list_params`.
  - `fr.ResponseShape.LISTING` is now `fr.ResponseShape.LIST`.
  - `to_listing_response(query_params, listing_result)` and react-admin's
    `to_react_admin_listing_response` are now `to_list_response(list_result)`.
  - `to_response_schema` is now `to_single_response`.
  - The `query_params` argument and route parameter are now `list_params`.
  - The view method `apply_query_params` is now `apply_list_params`.
  - `fr.query.apply_list_params(params, select_query, model, schema_cls)` is
    now `fr.query.apply_list_params(query, list_params, model,
    schema_response)`.
  - `fr.query.create_list_params_schema` is now
    `fr.query.derive_schema_list_params`.
  - `fr.schemas.create_schema_from_model(model_cls, schema_name)` is now
    `fr.schemas.derive_schema(model, name=...)`, without
    `include_readonly_fields` and `include_relationships`.
- Restly names the classes it generates `<Resource><Role>`, after the view's
  schema without a final `Schema`. For `UserSchema` they are `UserResponse`,
  `UserCreate`, `UserUpdate`, `UserListResponse` and `UserListParams`, so the
  types of generated clients change. A view without a schema gets
  `UserSchema` instead of `UserRead`.
- A response is an instance of the response class: the view's schema without
  its `WriteOnly` fields. Compare responses with `model_dump()`, not with `==`.
  A response cannot be pickled.
- The list params and the relationships that a view loads follow the response
  class. A `to_single_response` override that reads a relationship that only a
  `WriteOnly` field names must load it in `get_relationship_loader_options`.
- `pagination` replaces `paginated`, `default_page_size` and `max_page_size`,
  also in `fr.query.derive_schema_list_params`. Write `pagination = None` for
  `paginated = False`, and
  `pagination = fr.NumberedPagination(default_page_size=25, max_page_size=200)`
  for the sizes.
- `to_list_response` and `get_many_endpoint` return the list response model,
  not a dict.
- React-admin views answer `400` for a `range` with more rows than
  `max_page_size`, which is 1000 by default.
- Dotted filters and sorts join through SQL aliases. Set
  `include_aliases=True` on `with_loader_criteria` rules so they apply to
  these joins.
- Item routes use `/{id:int}` for integer keys and `/{id:uuid}` for UUID keys.
  An id that does not match answers `404` instead of `422`.
- Default route names are `get_many`, `get_one`, `create`, `update`, `delete`
  and react-admin's `put`. Operation IDs are `items_list`, `items_get` and so
  on, and the summary of `GET /{id}` is "Get". A view's `route_options` can
  set the old ones.
- Set custom session generators before you register routes that use
  `SessionDep` or `AsyncSessionDep`.
- SQLAlchemy 2.0.45 or newer is required.
- `fr.ContextParam` no longer has SQLAlchemy operator methods such as `in_()`.
- Generated create and update schemas leave out a primary key that the
  server generates. Declare `schema_create` to let clients send it.
- A view's `dependencies` and `responses` add up from the base class down, as
  `prefix` does, also from a mixin listed after the view base. A subclass can
  no longer remove a base dependency or response.
- The `fr.objects` write helpers no longer take `schema_cls`. A field that an
  explicit `schema_create` or `schema_update` declares is written even when the
  response schema marks it `ReadOnly`, so keep server-set fields, such as a
  tenant id, out of those schemas.
- A view class attribute with a `Query()` or other request parameter marker
  raises `RestlyConfigurationError`. Declare the parameter on the endpoint
  method instead.

### Fixed

- Restly works with FastAPI 0.137 and later.
- A field with a `default_factory` no longer makes `/openapi.json` answer
  `500`.
- A list endpoint accepts the query keys that its dependencies read, and a
  custom list route can take its own query parameters. A hand-written
  `schema_list_params` takes a field by its alias.
- A create saves the foreign key that the request sends, and works when a
  dataclass relationship has no default. An update can write a to-many
  relationship that the view does not load.
- A view subclass keeps the schemas that its base declares.
- The `{id}` path parameter takes the model's primary key type, so UUID and
  string keys work without `id_type`.
- Generated schemas take their fields from the SQLAlchemy mapper, so models
  with `from __future__ import annotations`, SQLModel tables and plain
  `Column` attributes get all their columns.
- A mapped class that does not subclass `DeclarativeBase`, such as a SQLModel
  table, works as a view's `model` and with reference types. A SQLModel class
  works as a view's `schema`.
- Configured session generators share one session per request with the app's
  own dependencies.
- Dotted filters and sorts work over a self-referential relationship.
- Context members work as `mapped_column(default=Current.user_id)` on models
  that are not dataclasses.
- React-admin views answer `400` for a negative or reversed `range`.
- Fixes for SQLAlchemy 2.1, Python 3.10, Python 3.14, mypy and pyright.

### Security

- List endpoints no longer filter or sort on `WriteOnly` fields or on fields
  with `Field(exclude=True)`, which let a client read a hidden value back. A
  response with `extra="allow"` no longer sends a key with the name of a
  `WriteOnly` field.

## [0.10.0] - 2026-09-23

### Added

- `fr.ContextNamespace` and `fr.ContextParam` support an application-defined
  `Current` context, with manual and FastAPI dependency binding.
- Reusable query predicates through `fr.where_clause`, boolean composition,
  and `fr.apply_clauses`. Group them with `fr.ClauseNamespace`.
- Model default scopes filter view reads and reference checks. Views and
  individual reads can replace the scope or opt out with `fr.clauses.UNSCOPED`.
- `shared_write_action_commit()` groups several write actions in one
  transaction. After-hooks run only after a successful commit.
- Retrieve, update, and delete handlers accept SQLAlchemy expressions to
  identify rows by natural or composite keys.
- Custom view routes can use generated `query_params`. Pass `where=` to
  `handle_get_many()` to narrow a listing without replacing its scope.
- `restly new <name>` generates a project with optional database and Alembic setup.
- `fr.configure(health="/health")` adds a liveness endpoint.
- `fr.utils.CurrentSettingsMixin` provides a shared `Settings.current` instance.

### Changed

- `Mapped[datetime]` and `TimestampsMixin` now use `DateTime(timezone=True)`.
  Datetime filters without an offset use UTC for these columns.

  Migrate affected PostgreSQL columns, preserving the timezone of existing
  values. A bare type change can shift stored timestamps. For values stored
  as naive UTC:

  ```sql
  ALTER TABLE example
    ALTER COLUMN created_at TYPE timestamptz
    USING created_at AT TIME ZONE 'UTC';
  ```

  Use `mapped_column(DateTime())` to keep naive wall-clock values.
- Rename `before_commit` and `after_commit` overrides to
  `before_action_commit` and `after_action_commit`.
- `get_one()` and `get_many()` overrides must accept and forward `scope=`.
  Include `ColumnElement[bool]` in a `get_one()` override's `id` annotation.
- `handle_*`, `make_new_object`, `update_object`, and `save_object` on
  `RestView` and `AsyncRestView` can no longer be overridden. Move custom logic
  to business methods, `authorize`, endpoint methods, or action hooks.
  Use SQLAlchemy column defaults for server-stamped fields.
- Engines created by `fr.configure()` enforce SQLite foreign keys and share
  in-memory databases across threads. Invalid references return 409.
- React-admin listings reject unknown query parameters with 422.
  Allow custom keys with `extra_query_params`.
- Pydantic 2.11.7 or newer is required.

### Removed

- `build_query`. Move visibility rules to `default_scope` or the view's
  `scope`, listing joins and ordering to `apply_query_params`, and eager loading
  to `get_relationship_loader_options`.
- `RestView.delete_object` and `AsyncRestView.delete_object`. Override `delete`
  for soft deletion. The `fr.objects` deletion helpers remain available.

### Fixed

- Query filters support recursive and frozen schemas without running
  cross-field validators. Field validators receive the correct field name.
- Nested Pydantic values serialize into JSON columns. Excluded fields and other
  unsupported document shapes require an explicit `TypeDecorator`.
- `MustExist` and `RefExists` honor session-level SQLAlchemy visibility rules.
- `save_object` no longer expires related objects during async writes.
- Stable listing order supports renamed and composite primary keys.
- SaaS example fixes for tenant isolation, authorization, and organization deletion.

## [0.9.0] - 2026-08-13

### Added

- `fr.testing.configure_tests()` for schema setup and per-test database isolation.
- `db_cleanup=` modes (`rollback`, `delete`, and `none`) with per-run
  `--restly-db-cleanup` and `RESTLY_DB_CLEANUP` overrides.
- Pooled asyncpg support for applications configured with only an async
  database; no synchronous database configuration or test-only `NullPool`
  engine is required.
- `AsyncRestlyTestClient` and the `restly_async_client` fixture.
- SQLAlchemy `AsyncAttrs` support through `awaitable_attrs` on Restly models.
- `get_relationship_loader_options()` as an eager-loading override.
- PostgreSQL CI coverage for dialect-specific behavior and database fixtures.
- Public `Envelope` and `PaginatedEnvelope` response models.

### Changed

- List endpoints now paginate by default. `GET /things` changes from an
  unbounded bare array to
  `{"data": [...], "total_count": ..., "page": ..., "page_size": ..., "total_pages": ...}`,
  capped at `default_page_size` (50). Existing paginated responses must rename
  `items` to `data` and `total` to `total_count`.
  `include_pagination_metadata` and `to_paginated_listing_response()` are
  removed: set `paginated = False` for an unpaginated `{"data": [...]}`
  response with no pagination query parameters, override
  `to_listing_response()` to customize that envelope, or replace
  `get_many_endpoint` with a matching `response_model` if the API must keep
  returning a bare array. `default_page_size` must now be an integer from 1
  through `max_page_size`; the old `None` value is replaced by
  `paginated = False`. Single-object responses are unchanged.

- After `configure_tests()`, rollback isolation now applies to every test that
  uses the configured database, including client-only tests and code that calls
  `fr.open_session()` or `fr.open_async_session()` without requesting a public
  session fixture. Sessions join one test transaction through SQLAlchemy
  savepoints, so `commit()` and `rollback()` behave as in production. A value
  added through a session fixture becomes visible to a request after `flush()`
  or `commit()`; the sessions do not share an identity map.

- Under rollback cleanup, an application configured with only an async database
  can no longer combine the synchronous `restly_client` with
  `restly_async_session` or other direct async database access. That would use
  one transaction from two event loops, so Restly raises a configuration error
  before database work begins and directs the test to `restly_async_client`.
  Under `"delete"` and `"none"`, the same check applies to drivers such as
  asyncpg that bind pooled connections to one event loop.

- Under rollback cleanup, requesting `restly_session` or
  `restly_async_session` with only a custom session generator now raises instead
  of skipping. Configure the corresponding database URL, engine, or
  sessionmaker as well so Restly can build the isolated session.

### Fixed

- `restly_client` now runs application lifespan startup and shutdown once per
  test. A view registered through `restly_client.app` after the fixture has
  constructed the client also keeps working, including Restly's integrity-error
  handling.
- PostgreSQL constraint errors now produce clean details with psycopg 3.
- Write responses now eager-load schema relationships, avoiding `MissingGreenlet` errors and sync N+1 queries.
- Rollback isolation now routes applications that configure a custom session
  generator alongside a matching sessionmaker through the isolated factory,
  instead of letting request writes escape the test transaction.
- `restly_project_root` now resolves from the requesting test file, including in monorepos.
- `restly_async_session` no longer errors when a synchronous sessionmaker is
  also configured. Under rollback cleanup, it uses the same pinned connection
  as `restly_session`, so committed writes are visible between them within a
  test.
- Engine and schema helpers now work inside session fixtures.

### Removed

- `activate_savepoint_only_mode()` and `deactivate_savepoint_only_mode()` are
  removed. They isolated each session separately rather than the whole test, so
  a write from one request was not reliably visible to the next. Call
  `fr.testing.configure_tests()` once in `conftest.py` instead; it gives the
  client, session fixtures, and directly opened sessions one transaction for
  the whole test.

## [0.8.0] - 2026-07-22

### Added

- `fr.MustExist[int, Post]` — an existence-checked scalar foreign key.
  `post_id: fr.MustExist[int, Post]` validates that the referenced row exists (a
  clean 404 on a miss, batched — no N+1) while the field stays a plain scalar
  everywhere: on the wire, in the column, in hooks (`data.post_id` is the id
  itself, not an `IDRef`/`IDSchema` wrapper), and to a type checker
  (`data.post_id` is `int`). The primary-key type comes first
  (`fr.MustExist[UUID, Account]` for a UUID key); when the column has a single
  `ForeignKey`, you can drop the model and let Restly infer it — `fr.MustExist[int]`.
  Reserve `IDRef` / `IDSchema` for relationship-named fields.

- The opt-in `fr.configure(warn_on_misuse=True)` lint now flags the
  `post_id: fr.IDRef[Post]` mistake — an `IDRef` / `IDSchema` reference typed on a
  scalar foreign-key **column**, where `data.post_id` becomes a wrapper instead of
  the plain id — steering to `fr.MustExist[int, Post]`. `IDRef` / `IDSchema` are
  now documented as relationship-named types, with `*_id` columns pointed at
  `MustExist`.

### Changed

- The tier vocabulary in docstrings and error messages now matches the docs:
  *endpoint method* (was "route shell"), *handler* (was "request handler"), and
  *business method* (was "business verb"). The misuse warning
  (`RestlyMisuseWarning`) and the bare-verb route-name `TypeError` use the new
  terms; match on `"endpoint method"` / `"business method"` if you asserted on
  those messages.

- `View.tags` is now typed `ClassVar[Iterable[str | Enum] | None]` instead of
  `ClassVar[Any]`, matching what FastAPI accepts for router tags. Runtime
  behaviour is unchanged; type checkers now flag a wrongly-typed `tags`.

- The `[testing]` extra now installs `httpx2` alongside `httpx`. Newer Starlette
  `TestClient` prefers `httpx2` and emits a `StarletteDeprecationWarning` when
  only `httpx` is present; shipping both keeps `RestlyTestClient` on the
  non-deprecated path without dropping support for the older Starlette versions
  in our range, which still import `httpx` directly.

- `RestlyTestClient` now prefers `httpx2` (falling back to `httpx`), matching
  Starlette's own `TestClient`. The "install the `[testing]` extra" hint that
  Restly raises when the test client is missing now also fires under newer
  Starlette, which signals the absence as `httpx2` (and via a `RuntimeError`)
  rather than a missing `httpx`.

### Removed

- The `orjson` dependency and the orjson serializer on URL-created engines.
  `JSON` columns now use SQLAlchemy's default encoder (the standard library
  `json`) on every engine: naive datetimes are no longer silently stamped as
  UTC, and datetime/UUID values or keys now raise `TypeError` at write time
  instead of being coerced to strings. To keep the old behavior, build your
  own engine with `json_serializer=`/`json_deserializer=` and pass it to
  `fr.configure()`.

### Fixed

- Filtering on a dotted path deeper than one relationship hop
  (`?city.country.code=NL`) no longer fails with a 500. Deep paths were
  advertised and resolved, but the filter clause collected its joins into an
  unordered set, so the second hop could be joined before the first — an
  implicit cartesian product that the database rejects as an ambiguous join.
  Filter joins now apply in path order, as sorting always did. Two shapes
  remain unsupported and are now documented as such: paths through a
  self-referential relationship, and two filter paths that reach the same
  table — those need per-path join aliasing.

- List views no longer advertise filter parameters that can never execute for
  collection-typed columns (`JSON`/`ARRAY`, i.e. fields typed `dict`,
  `list[...]`, `Sequence`, and similar). A query-string value cannot coerce
  into a collection, so `eq`/`__in`/`__ne` — and, for parametrized generics
  such as `list[str]`, the range family — answered 400 on every request;
  those parameters are now omitted from the generated schema and OpenAPI, and
  only `__isnull`, which works, is kept. On generated endpoints, requests
  using the removed parameters now fail validation as unknown parameters
  (422) instead of passing validation and failing at execution; callers
  passing raw `QueryParams` to `apply_list_params` still get the 400.
  `pydantic.Json[...]` fields keep their filters: their validation parses
  the query string into the collection, so they execute.

- Registering the same view class twice on the same app or router
  (`fr.include_view(app, V); fr.include_view(app, V)` — a double import, or the
  decorator form combined with an explicit call) no longer mounts its routes
  twice. The duplicate call is now a no-op: each parent tracks the view classes
  already mounted on it, and an app and its `.router` attribute count as one
  parent. The opt-in `fr.configure(warn_on_misuse=True)` lint flags the
  duplicate call with a `RestlyMisuseWarning`. Registering on *different*
  parents (a public and an admin app, `/v1` and `/v2` sub-apps) still mounts
  on each, as before.

- `fr.IDRef[T]` / `fr.IDSchema[T]` foreign-key fields now work under any column
  name, not only fields ending in `_id`. A field like
  `post_fk: fr.IDRef[Post]` backed by a non-`_id` FK column was silently
  misrouted — the resolved ORM object was assigned into the integer FK column
  and the request failed at flush (`sqlalchemy.exc.ProgrammingError`) instead of
  at validation. Reference routing (the create plan, the in-place update, and
  the both-supplied FK/relationship consistency check) now decides column vs.
  relationship and derives the partner attribute from the SQLAlchemy mapper
  rather than from the field name, so any FK column name resolves correctly.

- Creating with a relationship exposed as a reference field (e.g.
  `invoice: fr.IDRef[Invoice]`) no longer fails when the model's local FK column
  is a required constructor argument (no `init=False` and no default) and a
  reference to an existing row is supplied. The resolved row's id is now passed
  at construction instead of being assigned afterward, so the dataclass
  `__init__` no longer raises `TypeError: ... missing 1 required keyword-only
  argument`. Declaring the FK column `init=False` is still supported but no
  longer required.

- A null reference — an explicit `post=None` for a `post: fr.IDRef[Post] | None`
  field, or such a field omitted and defaulting to `None` — no longer raises
  `TypeError: __init__() missing 1 required keyword-only argument: 'post_id'`
  when the model's local FK column is a required constructor argument (no
  `init=False` and no default). A null reference now takes a dedicated plan
  path that writes the field's own slot and passes a partner kwarg (as
  `NULL`) at construction when the dataclass requires it — in either
  direction (FK column or relationship) and nothing more, so an unset sibling
  reference field (schemas may declare both names of an FK/relationship pair
  as reference fields) never clobbers the side the client supplied. A null
  reference to a *nullable* FK creates the row with a NULL FK; to a
  *non-nullable* FK it now fails at flush as a regular `IntegrityError` (the
  standard 409 path) instead of the 500 `TypeError`.

- `fr.IDRef[T]` now serializes through the type itself under plain Pydantic
  `from_attributes`, so a reference field validated outside a Restly route — a
  nested model, a custom endpoint, or `response_model=` on a raw schema — no
  longer crashes with a cryptic `int_type` error when the value is the related
  ORM row. Previously only the view layer's `to_response_schema` handled this,
  by pre-extracting the scalar id; that redundant special-casing is removed and
  both `IDRef[T]` and `IDSchema[T]` self-serialize from a related row or a raw
  scalar id along a single path. Response output is unchanged.

## [0.7.0] - 2026-06-11

### Added

- The generated route shells (`get_many_endpoint`, `create_endpoint`, ...)
  now carry one-line override-redirect docstrings, so `help(RestView)`, source
  readers, and coding agents see which tier to override (`<verb>` for domain
  logic, `handle_<verb>` for orchestration, `to_response` for shape). The
  docstrings are stripped from generated routes at registration so framework
  guidance never appears as OpenAPI operation descriptions in your API;
  endpoints you define or override yourself keep FastAPI's normal docstring
  behavior.

- Scalar `fr.IDRef[T]` foreign-key fields are now filterable on list endpoints
  by their own public name. Previously `post_id: fr.IDRef[Post]` — the FK form
  the tutorial teaches — generated no filter parameter at all, so
  `GET /comments/?post_id=1` returned a 422 that looked like client error; the
  only filterable form was a plain `post_id: int`. An `IDRef` id is treated as
  opaque, so it gets equality, `__in`, `__ne`, and `__isnull` (uniform across
  int/UUID/string primary keys) but not the range or substring operator
  families.
- Python 3.14 is now officially supported and tested. It was previously in the
  CI matrix as an experimental (allowed-to-fail) target while `orjson` lacked a
  3.14 wheel; that wheel now ships, the full test suite passes on 3.14, and the
  job gates CI like every other supported version.
- `fr.db.create_all(Base)` / `fr.db.async_create_all(Base)` — dev/demo helpers
  that create every table for a declarative base (or a `MetaData`) on the engine
  configured via `fr.configure()`, replacing the `engine =
  fr.db.get_async_engine(); async with engine.begin() as conn: await
  conn.run_sync(Base.metadata.create_all)` boilerplate in quickstarts and test
  setup. Use Alembic migrations in production.
- Opt-in registration-time misuse warnings: `fr.configure(warn_on_misuse=True)`
  makes `include_view` lint each registered view class and emit
  `fr.exc.RestlyMisuseWarning` for the three dominant misuse patterns —
  overriding a route shell (`<verb>_endpoint`) where a business-verb override
  was meant, calling `session.commit()` directly in a view method, and
  hand-rolling a CRUD route set on a bare `View` instead of subclassing
  `RestView` / `AsyncRestView`. Each message names the idiomatic fix. Off by
  default; intended for development, project templates, and CI.

### Changed

- The `RestlyUncommittedChangesWarning` message now leads with the fix
  (bracket the mutation with `write_action(...)` or reuse a `handle_<verb>`)
  and offers only the per-route suppression
  (`session.info["_fr_suppress_uncommitted"] = True`) for intentional
  dry runs. It no longer advertises the global
  `warn_on_uncommitted=False` opt-out, which readers took as a fix for the
  warning instead of committing their changes.
- **Breaking — top-level `fr.*` namespace curated.** Errors, HTTP exceptions, and
  the uncommitted-changes warning moved to `fr.exc` (`fr.exc.NotFound`,
  `fr.exc.RestlyError`, …) — the `exceptions` module is renamed `exc`, mirroring
  `sqlalchemy.exc`. Advanced helpers moved to their layer submodules: schema↔ORM
  helpers to `fr.objects.*` (`make_new_object` / `save_object` / `snapshot` / …
  and the `async_*` variants), list query helpers to `fr.query.*`
  (`create_list_params_schema`, `apply_list_params`), engine accessors to
  `fr.db.*` (`get_engine`, `get_async_engine`), and `IDMixin` to `fr.models.*`.
  The route decorators (`@fr.get` / `@fr.post` / … / `@fr.route`), views,
  registration, schemas, model bases, `configure`, the session
  helpers/dependencies, and the view support types (`Action` / `ViewRoute` /
  `ResponseShape` / `ListingResult`) stay top-level. **Migration:** e.g.
  `fr.NotFound` → `fr.exc.NotFound`,
  `fr.make_new_object` → `fr.objects.make_new_object`,
  `fr.get_async_engine` → `fr.db.get_async_engine`.

### Fixed

- `fr.open_session()` / `fr.open_async_session()` now resolve the same session
  source as `SessionDep` / `AsyncSessionDep`: a custom session generator passed
  to `fr.configure(session_generator=...)` / `sync_session_generator=...` takes
  precedence over the built-in factory. Previously the context managers always
  used the built-in factory, so a generator-only configuration worked inside
  request handlers but raised `RestlyConfigurationError` off-HTTP (in scripts,
  background jobs, or a custom dependency wrapping `open_*session()`). The two
  session entry points are now consistent.

## [0.6.1] - 2026-06-02

### Changed

- Reference resolution (`IDRef`/`IDSchema`) no longer mutates the validated
  request model in place. The resolver now returns a `{field: resolved}` mapping
  that the write path consumes, so the request model keeps its wire shape (its
  reference fields stay `IDRef[T]` values rather than being overwritten with ORM
  rows). Behavior of create/update is unchanged; the internal helpers
  `build_create_plan` / `apply_update_to_object` /
  `validate_resolved_reference_consistency` gained a `resolved` argument.
- The `standard` extra is now runtime-only and mirrors `fastapi[standard]`. It no
  longer pulls the test toolchain (`pytest`, `pytest-asyncio`, `pytest-cov`,
  `httpx`) or bundles the `aiosqlite` driver, so installing
  `fastapi-restly[standard]` for production no longer drags pytest into the image.
  Test tooling stays in the `testing` extra; the database driver is now an
  explicit choice (Restly remains driver-agnostic). **Migration:** if you relied
  on `[standard]` for test dependencies, switch to `[testing]`; if you ran on
  SQLite, add `aiosqlite` to your dependencies directly.
- The `testing` extra now includes only the third-party packages Restly's shipped
  test helpers import — `pytest`, `pytest-asyncio`, and `httpx` (for
  `RestlyTestClient` and the `restly_*` fixtures). `pytest-cov` is no longer
  pulled in; add it yourself if you want coverage reports.
- Removed the `docs` extra from the published extras. It only installed the
  toolchain for building Restly's own documentation site (a maintainer concern);
  those dependencies remain in the `dev` dependency group. The published extras
  are now `standard` and `testing`.

### Fixed

- `RestlyUncommittedChangesWarning` no longer false-positives on every write run
  under the savepoint test fixtures: the patched `commit` clears the
  pending-changes flag (mimicking the real `after_commit`), while a genuinely
  forgotten commit still warns.
- An `IDRef` list field that references the same id more than once no longer
  raises a confusing `Id not found: set()` 404 when the referenced rows all
  exist; a genuinely missing id is now named in the error.
- An `IDRef` list field now resolves in the client-sent order instead of
  silently reordering to the database's primary-key order (duplicate ids are
  collapsed, first occurrence wins).
- A `ReadOnly` or `WriteOnly` marker nested inside a field's type instead of
  wrapping it (such as `Optional[WriteOnly[str]]`, `WriteOnly[str] | None`, or
  `list[WriteOnly[str]]`) is now rejected with a `RestlyConfigurationError`
  instead of silently no-op'ing. Nested there the marker has no effect — a
  `WriteOnly` field would leak into responses and a `ReadOnly` field would stay
  writable — so the framework now raises when the schema is defined (and again at
  view registration for schemas that do not derive from `BaseSchema`), pointing
  to the safe `Marker[Optional[T]]` form.
- A list view no longer advertises filter query parameters for fields that are
  not filterable columns — a to-many relationship (`books: list[BookRef]`) or a
  reference field that does not resolve to a column. These appeared in OpenAPI
  but always returned 400. Filter-param generation now validates each field
  against the model with the same column-resolution predicate the request path
  uses, so non-column fields no longer get filter params; to-one dotted traversal
  is unchanged. (`create_list_params_schema` now takes the queried `model` as a
  required argument.)

## [0.6.0] - 2026-06-01

Reworks the class-based view API around a three-tier "handle" design. This is a
breaking change; views written for 0.5.x need updating.

### Changed (breaking)

- Each CRUD verb now has three tiers: route shell (`*_endpoint`), request
  handler (`handle_*`), and domain verb (`get_many`, `get_one`, `create`,
  `update`, `delete`). This replaces the `listing`/`get`/`create`/`update`/
  `delete` endpoints and the single `perform_*` tier.
- The framework owns commits. `handle_<verb>` and `write_action` run
  `before_commit` → commit → `after_commit`; request-session dependencies no
  longer commit on response. Custom write routes should reuse `handle_<verb>` or
  bracket mutations with `self.write_action(...)`. Manual `session.commit()` is
  only for shapes the bracket does not model, such as batch commits.
  `commit_session_on_response` is removed; custom session generators construct
  and clean up sessions but do not own commits.
- Renamed: `creation_schema`/`update_schema` → `schema_create`/`schema_update`;
  `build_from_schema`/`apply_schema` → `make_new_object`/`update_object`;
  `count_listing` → `count`. Response shaping goes through a single
  `to_response(obj_or_list, shape=ResponseShape.SINGLE)` method.
  `ViewRoute.LIST`/`GET` → `ViewRoute.GET_MANY`/`GET_ONE`.

### Added

- `authorize(action, obj, data)` override — an empty override by default; raise
  `fr.Forbidden` / `fr.NotFound` to gate a verb (row visibility goes in
  `build_query`).
- `before_commit` / `after_commit` transaction hooks and a `snapshot()` helper
  for old-vs-new comparison.
- Typed request-time exceptions `NotFound`, `Forbidden`, `Conflict`, and
  `BadQueryParam`, subclassing `fastapi.HTTPException` (so a single
  `app.add_exception_handler(fr.NotFound, ...)` can reshape them).
- Top-level `make_new_object` / `update_object` / `save_object` /
  `delete_object` / `snapshot` helpers (and their `async_*` variants where
  applicable) for use outside a view.
- `write_action(action, *, obj, data)` — a context manager for custom write
  actions. It shares the CRUD authorize + commit bracket. Create-shaped actions
  that omit `obj=` must assign the yielded handle's `.obj` before exit.
- `RestlyUncommittedChangesWarning` (default on; `warn_on_uncommitted=False` to
  disable) when a request finishes with uncommitted changes — the tell of a
  write route that forgot to commit.

### Fixed

- A `@route` method named like a bare verb (`create`/`update`/`delete`/
  `get_one`/`get_many`) is now rejected at registration: it shadowed the verb
  and collided with its `*_endpoint` route shell.
- Registering a View subclass alongside its parent on the same app no longer
  duplicates the child's routes.
- React Admin list/count/update paths now use the same `build_query`, `count`,
  authorization, and commit lifecycle as standard REST views; filter/sort
  resolution is limited to public schema fields.
- A paginated list sorted on a non-unique column now appends the primary key as
  a final `ORDER BY` tiebreaker, so rows are no longer skipped or repeated across
  pages. Applies to both the standard and React Admin sort paths.
- A `build_query` that joins a to-many relationship no longer fans out: `get_many`
  de-duplicates entities and the list total counts distinct rows, so the page and
  `total_count` agree. A no-op for queries without such a join.
- A `WriteOnly` field no longer leaks into a response, including from a nested
  response schema. `WriteOnly` fields are now excluded from serialization at the
  field level (`exclude=True` on the marker), so they are stripped recursively on
  the wire and dropped from the OpenAPI response schema, while staying required,
  documented request inputs. Prefer `WriteOnly[Optional[T]]` over
  `Optional[WriteOnly[T]]` — a `WriteOnly` marker buried only inside a union is
  not excluded.

## [0.5.1] - 2026-05-11

### Fixed

- Fixed `fr.include_view(...)` registration on `fastapi.APIRouter` parents.

## [0.5.0] - 2026-05-06

First public beta release.

### Added

- Class-based CRUD views for async and sync SQLAlchemy sessions with generated
  list, get, create, update, and delete routes.
- React Admin compatible `AsyncReactAdminView` and `ReactAdminView` variants
  for the `ra-data-simple-rest` wire contract.
- Generated schema support for read, create, and update payloads, including
  `ReadOnly`, `WriteOnly`, `IDSchema`, `IDRef`, and timestamp schema helpers.
- Standard list query support for filtering, sorting, pagination, relation
  aliases, and pagination metadata.
- Public `RestlyError` and `RestlyConfigurationError` exception hierarchy.
- Testing utilities through `RestlyTestClient`, savepoint-only mode helpers,
  and the `fastapi_restly.pytest_fixtures` pytest plugin.

### Changed

- Consolidated framework setup on `fr.configure(...)`, including async/sync
  engine configuration and response-session commit policy.
- Renamed built-in route methods to resource-oriented names:
  `list`, `get`, `create`, `update`, and `delete`.
- Renamed business-logic hooks to `perform_list`, `perform_get`,
  `perform_create`, `perform_update`, and `perform_delete`.
- Standardized schema component names on `ModelRead`, `ModelCreate`, and
  `ModelUpdate`.
- Made `sort` the standard list ordering parameter.
- Split `__contains` and `__icontains` so case-sensitive and
  case-insensitive matching have distinct public operators.
- Exposed savepoint-only testing helpers through `fastapi_restly.testing`
  instead of the top-level package namespace.
- Renamed `build_listing_query` to `build_query` and broadened its role:
  `perform_get` now also routes through this hook, so a single override filters
  listing, the pagination total, and single-row fetches. A row hidden from
  listing returns 404 from `GET /{id}` too, and `perform_update` /
  `perform_delete` inherit the visibility check via `perform_get`.
- `perform_get` now issues `SELECT ... WHERE pk = ?` instead of
  `session.get(...)`. Single-column primary-key behavior is unchanged.
  Composite-primary-key subclasses must override `perform_get`.
- Advanced schema-to-object helpers now live in `fastapi_restly.objects`:
  `build_from_schema`, `apply_schema`, `save_object`, and `delete_object`,
  with async equivalents. The view methods use the same names for the mapping
  hooks and keep persistence at the `save_object` / `delete_object` boundary.

### Removed

- Removed the pre-stable `query=` argument from `perform_listing`. Override
  `build_query()` for SQL-level base query changes so listing, pagination
  totals, and single-row fetches stay aligned.

- Removed pre-release route and hook names such as `index`, `get`, `post`,
  `patch`, `delete`, `handle_list`, and `handle_get` from the public view API.
- Removed unsupported `get_one_or_create` helpers before the first stable
  release.
- Removed internal model helpers such as `TableNameMixin`, `underscore`, and
  `utc_now` from the public API surface.
- Removed duplicate pytest fixture exports from `fastapi_restly.testing`;
  the pytest plugin path is `fastapi_restly.pytest_fixtures`.

[Unreleased]: https://github.com/rjprins/fastapi-restly/compare/v0.16.0...HEAD
[0.16.0]: https://github.com/rjprins/fastapi-restly/compare/v0.15.0...v0.16.0
[0.15.0]: https://github.com/rjprins/fastapi-restly/compare/v0.14.0...v0.15.0
[0.14.0]: https://github.com/rjprins/fastapi-restly/compare/v0.13.0...v0.14.0
[0.13.0]: https://github.com/rjprins/fastapi-restly/compare/v0.12.0...v0.13.0
[0.12.0]: https://github.com/rjprins/fastapi-restly/compare/v0.11.0...v0.12.0
[0.11.0]: https://github.com/rjprins/fastapi-restly/compare/v0.10.0...v0.11.0
[0.10.0]: https://github.com/rjprins/fastapi-restly/compare/v0.9.0...v0.10.0
[0.9.0]: https://github.com/rjprins/fastapi-restly/compare/v0.8.0...v0.9.0
[0.8.0]: https://github.com/rjprins/fastapi-restly/compare/v0.7.0...v0.8.0
[0.7.0]: https://github.com/rjprins/fastapi-restly/compare/v0.6.1...v0.7.0
[0.6.1]: https://github.com/rjprins/fastapi-restly/compare/v0.6.0...v0.6.1
[0.6.0]: https://github.com/rjprins/fastapi-restly/compare/v0.5.1...v0.6.0
[0.5.1]: https://github.com/rjprins/fastapi-restly/compare/v0.5.0...v0.5.1
[0.5.0]: https://github.com/rjprins/fastapi-restly/releases/tag/v0.5.0
