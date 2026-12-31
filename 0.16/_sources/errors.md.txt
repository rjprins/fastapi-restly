# Errors

Restly's request errors are FastAPI `HTTPException`s. FastAPI renders each
one through the exception handlers of the app, so by default every error has
FastAPI's body: `{"detail": ...}`. A database conflict in a write, such as a
duplicate unique value, becomes one of these errors too: a `409`.

Your own code raises errors in the same way. Raise one in any method of a
view, and the request stops there. If the error comes before the commit,
Restly does not commit the write.

Errors do not pass through
{meth}`to_single_response <fastapi_restly.views.RestView.to_single_response>`.
That method shapes only successful responses (see
[Responses](responses.md)). To change the error body, change the
exception handlers of the app, as in any FastAPI app.

(raise-http-error)=
## Raise an HTTP error

The HTTP errors live in `fr.exc`. Each one is a subclass of
{class}`fr.exc.RestlyHTTPError <fastapi_restly.exc.RestlyHTTPError>`, which is
a `fastapi.HTTPException`:

| Exception | Status | When |
|---|---|---|
| {class}`fr.exc.NotFound <fastapi_restly.exc.NotFound>` | `404` | The row does not exist, or the [scope](scopes.md) hides it. Restly raises it for `/{id}` routes and for a [reference](relationships.md) to a missing row. |
| {class}`fr.exc.Forbidden <fastapi_restly.exc.Forbidden>` | `403` | The caller may not do this action. Raise it in {meth}`authorize <fastapi_restly.views.RestView.authorize>`. Restly raises it for a [write that leaves the scope](#write-scope-check). |
| {class}`fr.exc.Conflict <fastapi_restly.exc.Conflict>` | `409` | The request does not fit the current state of the row, such as publishing a post that is already published. Restly raises it for a [database conflict](#default-exception-handling) in a write. |
| {class}`fr.exc.BadQueryParam <fastapi_restly.exc.BadQueryParam>` | `400` | Restly cannot apply a value that the list params did not validate, such as a key inside the `filter` of a react-admin view. |

Raise them from your own code: a business method, a hook or a custom route.
The publish route of the blog example raises `Conflict` inside its write
action, so the write is not committed:

```{literalinclude} ../example-projects/blog/blog/main.py
:language: python
:start-at: '@fr.post("/{id}/publish", status_code=200)'
:end-at: return post
:dedent: 4
```

The full file is
[`blog/main.py`](https://github.com/rjprins/fastapi-restly/blob/main/example-projects/blog/blog/main.py).
A plain `fastapi.HTTPException` works in the same places, for a status code
that has no class in `fr.exc`, such as `401`.

To check whether the caller may do an action, raise `Forbidden` from
[`authorize`](#authorize-gate). Restly calls it at the right moment, so the
business methods stay free of permission checks.

:::{admonition} Details
:class: details

The other names in `fr.exc` are not HTTP errors.
{class}`fr.exc.RestlyError <fastapi_restly.exc.RestlyError>` and
{class}`RestlyConfigurationError <fastapi_restly.exc.RestlyConfigurationError>`
report a setup mistake. The warnings
{class}`RestlyUncommittedChangesWarning <fastapi_restly.exc.RestlyUncommittedChangesWarning>`,
{class}`RestlyExpireOnCommitWarning <fastapi_restly.exc.RestlyExpireOnCommitWarning>`,
{class}`RestlyMisuseWarning <fastapi_restly.exc.RestlyMisuseWarning>`,
{class}`RestlyDuplicateSchemaNameWarning <fastapi_restly.exc.RestlyDuplicateSchemaNameWarning>`
and
{class}`RestlySkippedFilterMethodsWarning <fastapi_restly.exc.RestlySkippedFilterMethodsWarning>`
are there too.
:::

(list-request-errors)=
## Why a bad list request returns 422 or 400

A bad list request gets `422` in the form that FastAPI uses, with `loc` naming
the key. This covers an unknown key, such as `?nope=1`, a sort key that the list
does not have, such as `?sort=nope`, a value that fails the
[validation](#filter-value-validation) of its field, such as `?age=old` on an
`int` field, and a key that takes one value and
[comes twice](#match-several-values).

A list param that holds keys of its own is one value to FastAPI, so `loc` cannot
name a key inside it. A bad key or value in there gets `400`, such as in the
`filter` of a react-admin view. Restly raises
{class}`BadQueryParam <fastapi_restly.exc.BadQueryParam>`, and its `detail` names
the key and says what is wrong:

```text
Invalid filter value for 'age': 'old'. Input should be a valid integer, unable to parse string as an integer
```

:::{admonition} Details
:class: details

The reason is Pydantic's text. For a field validator of your own, it is
Pydantic's text for your error, such as `Value error, value is too long`. An exception that is not a validation
error, such as an `AttributeError` in your validator, is a bug and returns
`500`, as it does for a request body.

On a react-admin view, JSON in `sort`, `range` or `filter` that does not have
their shape gets `422`. A sort key or a filter inside them that the view cannot
apply gets `400`, from `BadQueryParam`. Restly checks a value in `filter`
against the type of its field, with Pydantic, so `"2020-01-01"` filters a
`date` field and `"false"` a `bool` field.

A handler for {class}`RestlyHTTPError <fastapi_restly.exc.RestlyHTTPError>`
shapes the `400` answers, and not the `422` answers; see
[Change the error body](#error-envelope).
:::

(default-exception-handling)=
## Unique values and other database conflicts: 409

A duplicate value in a unique column, a foreign key to a row that does not
exist, a `NULL` in a `NOT NULL` column, and a failed check constraint make
SQLAlchemy raise an `IntegrityError`, at a flush or at the commit. In a
Restly write, the request then returns `409`, not `500`. The response has
FastAPI's normal shape:

```json
{
  "detail": "Unique constraint violated on user.email"
}
```

The `detail` text depends on the database driver. Restly knows the common
PostgreSQL error codes and SQLite error messages. For other databases, it uses
a general conflict message.

Two requests can also change the same row at the same time. When one request
changes a row that the other one just deleted, SQLAlchemy raises a
`StaleDataError` at the flush, and the request gets a `409` too. When both
change the row, the last change wins, unless the model counts its versions; see
[Refuse a change to an old version](#version-conflict).

The write block makes the `409`. Each CRUD write, and each
[`write_action`](#custom-action-route) block in a custom route, turns the
`IntegrityError` or the `StaleDataError` into
{class}`fr.exc.Conflict <fastapi_restly.exc.Conflict>`, with the error of
SQLAlchemy as its `__cause__`. So a handler for
{class}`fr.exc.RestlyHTTPError <fastapi_restly.exc.RestlyHTTPError>` shapes
these conflicts too; see [Change the error body](#error-envelope).

:::{admonition} Details
:class: details

Three kinds of code get the raw error of SQLAlchemy instead:

- A write inside a
  [`shared_write_action_commit()`](#shared-write-action-commit) block. There
  the outermost block turns what escapes it into a `409`, so a bulk route can
  still catch the error of one row.
- Code outside a write block, such as a bare `View` route or a plain FastAPI
  route that commits itself. It owns its commit, and it must handle its own
  errors.
- {meth}`after_action_commit <fastapi_restly.views.RestView.after_action_commit>`,
  and the after-hooks that run after a shared commit. The write is already
  saved then, so a `409` would be wrong.

A custom route that catches the conflict of its own `write_action` block
catches `fr.exc.Conflict`:

```python
    class Action(fr.Action):
        RENAME = "rename"

    @fr.post("/{id}/rename", status_code=200)
    async def rename(self, id: int, name: str):
        tag = await self.get_one(id)
        try:
            async with self.write_action(self.Action.RENAME, obj=tag):
                tag.name = name
        except fr.exc.Conflict:
            raise fr.exc.Conflict(f"A tag named {name!r} already exists")
        return await self.to_single_response(tag)
```

Restly rolls back the change of the action that caused the conflict, so the
route can catch the conflict and write again in the same request; see
[When a write action raises](#write-action-error).

A `null` reaches the database only when the type of the schema field allows
`None`. Otherwise validation rejects it first, with `422`, in the create schema
and in the update schema; see [Validation](#validation).
:::

(version-conflict)=
### Refuse a change to an old version

SQLAlchemy can count the versions of a row. This is called optimistic locking.
Add a column for the version, and name it as
{ref}`version_id_col <sqlalchemy:mapper_version_counter>`:

```python
class Page(fr.IDMixin, Base):
    text: Mapped[str]
    version: Mapped[int] = mapped_column(init=False)

    __mapper_args__ = {"version_id_col": version}


class PageSchema(fr.IDSchema):
    text: str
    version: fr.ReadOnly[int]
```

SQLAlchemy adds one to `version` when a column of the row changes. When another
request changed the row after this request loaded it, the request gets a `409`:

```json
{
  "detail": "The row was changed or deleted by another request"
}
```

A change to a list of related rows, such as the tags of the page, does not count.
The version stays the same, so the last change to the tags wins.

This covers two requests that run at the same time. It does not cover a person
who opened the page an hour ago and saves it now, because the `PATCH` loads the
newest row first. For that, let the client send the version that it has, and
compare it in your own `update`:

```python
class PageUpdate(PageSchema):
    version: fr.CustomWrite[int]


class PageView(fr.AsyncRestView):
    prefix = "/pages"
    model = Page
    schema = PageSchema
    update_schema = fr.schemas.derive_update_schema(PageUpdate, Page)

    async def update(self, obj: Page, data: PageUpdate) -> Page:
        if data.version != obj.version:
            raise fr.exc.Conflict("The page has changed. Load it again.")
        return await super().update(obj, data)
```

A `PATCH` without a `version` gets the `409` too.

Mark the version `ReadOnly` or `CustomWrite` in each schema. A client that can
write it can set it back. With `schema = fr.schemas.ALL_COLUMNS`, Restly marks
it `ReadOnly`, unless your application sets the version itself.

(error-envelope)=
## Change the error body for the whole app

To replace the `{"detail": ...}` body, register a handler for
{class}`fr.exc.RestlyHTTPError <fastapi_restly.exc.RestlyHTTPError>`.
FastAPI finds a handler through the class of the exception and its base
classes, so this one handler covers all four errors in the table above,
including the [database conflicts](#default-exception-handling). The
handler below returns an RFC 9457 problem details body:

```python
from fastapi.responses import JSONResponse


@app.exception_handler(fr.exc.RestlyHTTPError)
async def problem_handler(request, exc):
    return JSONResponse(
        status_code=exc.status_code,
        content={
            "type": "about:blank",
            "title": exc.detail,
            "status": exc.status_code,
        },
        media_type="application/problem+json",
    )
```

With this handler, a missing row returns
`{"type": "about:blank", "title": "Doc with id 999 was not found", "status": 404}`
with the `application/problem+json` content type. The `400` errors of the
list routes get the same body, also on a react-admin view.

Some errors are not a `RestlyHTTPError`, so this handler does not change them:

- A `422` for a request body or a parameter that fails validation, such as
  `?page_size=oops` or a bad filter value, and for an unknown key of the list
  params. This is a
  `fastapi.exceptions.RequestValidationError`. Register a handler for it.
- A plain `fastapi.HTTPException`. Restly raises one for a foreign key and
  its relationship field that name different rows (`422`). Register a
  handler for `fastapi.HTTPException`.

## See also

- [CRUD Routes](#view-request-steps): where
  {meth}`authorize <fastapi_restly.views.RestView.authorize>` and the business
  methods run, and [when the commit happens](#what-commits).
- [Filtering, Sorting & Pagination](filtering.md): the list params that the
  `422` and `400` errors check.
- {doc}`api/exc`: every name in `fr.exc`.
