Typing compatibility fixtures for Restly consumer code.

These files are not pytest tests. They are small example applications that are
checked with Pyright to verify that normal Restly usage stays quiet in editors
like VS Code with Pylance, and with `mypy --strict` for projects that gate CI
on it. `mypy.ini` ignores errors inside the package, as mypy does for an
installed package.

Run them with:

```bash
make test-typing
```

Package inspection baseline:

```bash
uv run pyright fastapi_restly
```

As of 2026-05-05 this reports 22 package-internal errors. The previously
user-facing `ClassVar[type[SchemaT]]` cascade in `views/_base.py` and bare
`_ReactAdminMixin` attribute cascade in `views/_react_admin.py` are fixed.
The `schema_obj` annotations on inherited write endpoint methods are hidden from
consumers because FastAPI rewrites those signatures at route registration. The
remaining package errors are internal dynamic-framework edges: SQLAlchemy model
`id` access through `DeclarativeBase`, dynamic endpoint attributes installed
before route registration, pagination value narrowing, one pytest fixture
redeclaration, and FastAPI/Starlette stub mismatches.

Design rules:

- Keep examples focused on public Restly usage, not framework internals.
- Prefer one file per usage pattern.
- Avoid runtime assertions unless a fixture doubles as documentation.
- Name files without the `test_` prefix so pytest does not collect them.

Coverage checklist:

- [x] Async CRUD view with auto schema
- [x] Async CRUD view with explicit schema, including bare `IDSchema` subclassing
- [x] Relationship IDs with `IDSchema[...]`
- [x] Sync `RestView` with explicit create/update schemas
- [x] Plain Pydantic `BaseModel` create/update schemas
- [x] Custom extra routes via `@fr.get` and `@fr.route`
- [x] `perform_*` handler overrides
- [x] View options: `pagination`
- [x] A route left out with `delete_endpoint = None`
- [x] View options: class-level `dependencies`
- [x] `AsyncReactAdminView`
- [x] `ReactAdminView` sync variant
- [x] Inherited view configuration from base classes
- [x] Prefix concatenation across inherited views
- [x] Instance dependencies via annotated `Depends`
- [x] Schema aliases with list-params filtering
- [x] `IDRef[...]`
- [x] UUID / non-int primary key flows
- [x] SQLModel table as a view's `model`
- [x] A view's own `response_schema`, and `derive_response_schema` / `derive_list_response_schema` in custom routes
- [x] `fr.CustomWrite` keeps the type of the field, also inside `fr.WriteOnly`
- [x] The markers of `fastapi_restly.views` (`IDType`, `ViewResponse`, ...) in a base view and in a concrete view
- [x] Keyword-only dataclass models: a required column after a defaulted one
- [x] `fr.query.FilterKey` and `fr.query.SortKey` in list params of your own, also with a SQLModel table, and `fr.in_utc`
- [x] A Pydantic type in a JSON column: `Mapped[Address]`, `fr.models.PydanticJSON(...)`, `fr.models.PydanticJSONB(...)` and `MutableDict`
- [ ] Write-only and read-only field markers in consumer schemas
- [x] Direct override of built-in `get_many/get_one/create/update/delete` route methods as a documented pattern
