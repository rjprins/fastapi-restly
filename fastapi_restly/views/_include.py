"""Add a view to a FastAPI app or router.

``include_view`` prepares the view class once, puts the view's own classes
in place of the markers in each route, and adds each route to the router
with its tags and operation id.
"""

import copy
import dataclasses
import functools
import inspect
import itertools
import re
import warnings
from collections.abc import Generator, Iterable, Mapping, Sequence
from enum import Enum
from typing import (
    Any,
    Callable,
    Literal,
    NoReturn,
    Union,
    get_args,
    get_origin,
    get_type_hints,
    overload,
)
from uuid import UUID

import fastapi
import pydantic
from fastapi import Response
from fastapi.concurrency import run_in_threadpool
from fastapi.datastructures import Default
from fastapi.routing import APIRoute
from sqlalchemy import inspect as sa_inspect
from sqlalchemy.orm.state import InstanceState
from typing_extensions import TypeVar, is_typeddict

from .._routes import dependants
from ..clauses import UNSCOPED
from ..db._config import _fr_config
from ..exc import RestlyConfigurationError, RestlyMisuseWarning
from ..schemas._base import IDSchema, RefExists, _alias_value, _reject_buried_markers
from ._base import (
    _WRITE_SCHEMA_ROUTES,
    BaseRestView,
    ListResult,
    View,
    _added_dependencies,
    _ModifiedRoute,
    _serves_route,
    _uses_default,
    resolve_scope,
)
from ._class_based_view import (
    _copy_all_parent_class_endpoints_into_this_subclass,
    _init_all_endpoints,
    _init_class_based_view,
)
from ._generated import _drop_stale_settings, _list_params_schema
from ._guards import _check_removed_settings
from ._list_params import (
    _check_route_query_keys,
    _list_openapi_parameters,
    _list_params_fields,
    _ListRouteExtra,
)
from ._misuse_lint import _warn_on_misuse
from ._openapi_names import _ensure_patched
from ._schema_types import (
    SchemaType,
    _bare,
    _evaluated,
    _is_id_type,
    _is_view_id_param,
    _pydantic_generic_args,
    _replace_schema_types,
    _schema_type_in,
    _view_id_path_param,
    _view_id_type,
    _without_none,
)
from ._unwritable import reject_unwritable_fields

V = TypeVar("V", bound=type[View])

#: The types that leave the fields of a row open.
_OPEN_TYPES = (
    Any,
    object,
    dict,
    list,
    tuple,
    set,
    frozenset,
    Mapping,
    Sequence,
    Iterable,
)
#: How many values of a dict Restly looks at for a row.
_DICT_VALUES_TO_CHECK = 20


@overload
def include_view(
    parent_router: fastapi.APIRouter | fastapi.FastAPI, view_cls: V
) -> V: ...
@overload
def include_view(
    parent_router: fastapi.APIRouter | fastapi.FastAPI,
) -> Callable[[V], V]: ...


def include_view(
    parent_router: fastapi.APIRouter | fastapi.FastAPI, view_cls: V | None = None
) -> V | Callable[[V], V]:
    """
    Add a View class's routes to a FastAPI app or APIRouter.

    Prefer the direct call form from your app/router composition layer::

        include_view(app, MyView)

    For small apps, it can also be used as a decorator::

        @include_view(app)
        class MyView(AsyncRestView):
            ...

    Registering a view on several parents mounts its routes on each; calling
    ``include_view`` again with a parent the view is already registered on is
    a no-op.
    """
    if view_cls is not None:
        _init_view_cls_and_add_to_router(view_cls, parent_router)
        return view_cls

    def class_decorator(view_cls: V) -> V:
        _init_view_cls_and_add_to_router(view_cls, parent_router)
        return view_cls

    return class_decorator


def _init_view_cls_and_add_to_router(
    view_cls: type[View], parent_router: fastapi.APIRouter | fastapi.FastAPI
):
    """
    FastAPI builds routes from callable signatures and annotations. View classes
    need a small adapter layer before registration; that preparation happens here.

    FastAPI does a lot with annotations. For example, accepted or returned JSON is
    often described with Pydantic classes like this:

        def my_endpoint(foo: FooSchema) -> FooSchema:

    Most of this preparation sets the correct annotations on inherited class
    methods.

    The class-level preparation (copying parent endpoints, renaming, annotating,
    dataclass-style __init__) only runs once per View class —
    subsequent calls to ``include_view()`` reuse the prepared class and only
    construct a fresh APIRouter to mount on the new parent. This makes
    registering the same view on *different* routers safe (e.g. a public app and
    an admin app, or ``/v1`` and ``/v2`` sub-apps).

    Re-registering the same view on the *same* parent is a no-op (flagged by
    the opt-in misuse lint): each parent tracks the view classes already
    mounted on it, so a duplicate ``include_view()`` call (double import,
    decorator plus explicit call) cannot mount the same routes twice.
    """
    # A FastAPI app delegates include_router to its .router; track mounted
    # views on the router so app and app.router count as one parent.
    holder = (
        parent_router.router
        if isinstance(parent_router, fastapi.FastAPI)
        else parent_router
    )
    mounted: set[type[View]] = getattr(holder, "_fr_mounted_views", None) or set()
    if view_cls in mounted:
        if _fr_config.warn_on_misuse:
            warnings.warn(
                f"{view_cls.__name__} is already registered on this app/router; "
                f"this include_view() call is a no-op. Duplicate registration "
                f"usually means a double import or the decorator form combined "
                f"with an explicit include_view() call.",
                RestlyMisuseWarning,
                stacklevel=4,
            )
        return
    _prepare_view_class(view_cls)
    api_router, calls = _init_api_router(view_cls, holder)
    # Only an app builds a spec. fr.configure(app) covers views on an APIRouter.
    if isinstance(parent_router, fastapi.FastAPI):
        _ensure_patched(parent_router)
    has_own_path = not api_router.prefix and any(not path for path, *_ in calls)
    if has_own_path and not isinstance(parent_router, fastapi.FastAPI):
        _add_routes_at_own_path(parent_router, view_cls, api_router, calls)
    else:
        parent_router.include_router(api_router)
    # Record only after the mount succeeded: a failed registration must not be
    # marked as mounted, or the next call would silently no-op a view whose
    # routes never made it onto the parent.
    mounted.add(view_cls)
    setattr(holder, "_fr_mounted_views", mounted)


def _add_routes_at_own_path(
    parent_router: fastapi.APIRouter,
    view_cls: type[View],
    api_router: fastapi.APIRouter,
    calls: "list[_RouteCall]",
) -> None:
    """Add the routes of a view without a prefix to ``parent_router`` itself.

    The list of such a view is at the path of the router, as with
    ``@router.get("")``. ``include_router`` refuses a route without a path,
    also when ``parent_router`` has a prefix, or gets one later. Everything else
    is as ``include_router`` does it: the tags and dependencies of the view come
    after the ones of the router, and the route class is the one of the view. The
    tag that Restly makes comes from the prefix of the router.

    :raises RestlyConfigurationError: ``parent_router`` has a list or a create at
        its own path already. Then this view probably misses its prefix.
    """
    tags = _get_router_tags(view_cls, parent_router.prefix, bool(parent_router.tags))
    taken = {
        method
        for route in parent_router.routes
        if isinstance(route, APIRoute) and route.path == parent_router.prefix
        for method in route.methods
    }
    own_methods = {
        method.upper()
        for path, _, route_kwargs in calls
        if not path
        for method in route_kwargs.get("methods") or ("GET",)
    }
    if clash := sorted(taken & own_methods):
        raise RestlyConfigurationError(
            f"{view_cls.__name__} has no prefix, so its {clash[0]} route is at the "
            f"path of the router itself, and the router already has a {clash[0]} "
            f"route there. Set a prefix on {view_cls.__name__}."
        )
    for path, endpoint, route_kwargs in calls:
        own = {
            "tags": [*tags, *(route_kwargs.get("tags") or ())],
            "dependencies": [
                *api_router.dependencies,
                *(route_kwargs.get("dependencies") or ()),
            ],
            "route_class_override": (
                route_kwargs.get("route_class_override") or api_router.route_class
            ),
        }
        _add_api_route(parent_router, (path, endpoint, {**route_kwargs, **own}))


def _reject_buried_markers_in_view_schemas(view_cls: type[View]) -> None:
    """Backstop the ``BaseSchema`` import-time check at view registration.

    ``BaseSchema.__pydantic_init_subclass__`` already rejects a buried
    ReadOnly/WriteOnly marker as the schema class is defined, but a view may use
    a schema (and derived create/update schemas) that does not subclass
    ``BaseSchema``. Re-check the schemas this view actually uses so those are
    covered too.
    """
    checked: set[type] = set()
    for attr in ("schema", "response_schema", "create_schema", "update_schema"):
        schema = getattr(view_cls, attr, None)
        if schema is None or schema in checked:
            continue
        checked.add(schema)
        _reject_buried_markers(schema)


def _reject_unwritable_fields_in_view_schemas(view_cls: Any) -> None:
    """Raise when a create or update schema of the view has a field that
    Restly cannot write onto the model. A schema that no CRUD route of the view
    takes is left out, such as when the view has its own ``create_endpoint``
    with a body of its own. The write checks that body."""
    for name, routes in _WRITE_SCHEMA_ROUTES:
        schema = getattr(view_cls, name)
        endpoints = [getattr(view_cls, r) for r in routes if _serves_route(view_cls, r)]
        if any(_takes_body(endpoint, schema) for endpoint in endpoints):
            # Restly generates the write schemas from ``schema``.
            source = "schema" if _uses_default(view_cls, name) else name
            reject_unwritable_fields(
                schema,
                view_cls.model,
                f"{view_cls.__name__}.{source}",
                create=name == "create_schema",
            )


def _takes_body(endpoint: Callable, schema: type) -> bool:
    """Whether a parameter of a route has the type ``schema``. The route has
    that type in the place of a marker such as ``ViewCreate`` by now."""

    def holds(annotation: Any) -> bool:
        return annotation is schema or any(map(holds, get_args(annotation)))

    return any(
        holds(_evaluated(p.annotation, endpoint))
        for p in inspect.signature(endpoint).parameters.values()
    )


def _prepare_view_class(view_cls: type[View]) -> None:
    """Run the one-time class-level setup for a View.

    Guarded by the ``_fr_initialised`` marker (stored in ``__dict__`` so it is
    not inherited from a parent class that was registered separately). Calling
    this multiple times is a no-op after the first run.
    """
    if view_cls.__dict__.get("_fr_initialised", False):
        return
    if issubclass(view_cls, BaseRestView):
        # A class decorator can set a new schema after the class definition.
        _drop_stale_settings(view_cls)
    if _fr_config.warn_on_misuse:
        _warn_on_misuse(view_cls)
    _copy_all_parent_class_endpoints_into_this_subclass(view_cls)
    _init_all_endpoints(view_cls)
    view_cls.before_include_view()
    _reject_buried_markers_in_view_schemas(view_cls)
    if issubclass(view_cls, BaseRestView) and hasattr(view_cls, "model"):
        _reject_unwritable_fields_in_view_schemas(view_cls)
    _init_class_based_view(view_cls)
    view_cls._fr_initialised = True  # type: ignore[attr-defined]


def _fields_of(cls: Any) -> list[tuple[str, Any, Sequence[Any]]]:
    """The name, annotation and metadata of each field of a class that FastAPI
    can turn into a schema. Empty for anything else."""
    if not isinstance(cls, type):
        return []
    if issubclass(cls, pydantic.BaseModel):
        return [(n, f.annotation, f.metadata) for n, f in cls.model_fields.items()]
    is_named_tuple = issubclass(cls, tuple) and hasattr(cls, "_fields")
    if not (dataclasses.is_dataclass(cls) or is_typeddict(cls) or is_named_tuple):
        return []
    try:
        hints = get_type_hints(cls, include_extras=True)
    except (NameError, TypeError, AttributeError):
        hints = inspect.get_annotations(cls)
    return [(name, annotation, ()) for name, annotation in hints.items()]


def _schema_type_in_a_field(
    annotation: Any, seen: set[Any] | None = None
) -> tuple[type, str, SchemaType] | None:
    """The first marker in a field of a class that ``annotation`` names: the
    class, the name of the field and the marker. Or ``None``.

    Restly fills a route's own annotations, not the fields of a class that it
    names. Pydantic reads such a field as ``Any``.
    """
    seen = set() if seen is None else seen
    annotation = _alias_value(annotation, seen)
    for arg in (*get_args(annotation), *_pydantic_generic_args(annotation)):
        if (found := _schema_type_in_a_field(arg, seen)) is not None:
            return found
    if not isinstance(annotation, type) or annotation in seen:
        return None
    seen.add(annotation)
    for name, field_type, metadata in _fields_of(annotation):
        marker = next((m for m in metadata if isinstance(m, SchemaType)), None)
        if marker is None:
            marker = _schema_type_in(field_type)
        if marker is not None:
            return annotation, name, marker
        if (found := _schema_type_in_a_field(field_type, seen)) is not None:
            return found
    return None


def _holds_reference(annotation: Any, seen: set[Any] | None = None) -> bool:
    """Whether a value of this type can hold a reference to a row: an
    ``IDRef``, an ``IDSchema`` or a ``MustExist``, also in a field of a class
    that ``annotation`` names. A write answers 404 for a reference to a row
    that does not exist.
    """
    seen = set() if seen is None else seen
    annotation = _alias_value(annotation, seen)
    if any(isinstance(m, RefExists) for m in getattr(annotation, "__metadata__", ())):
        return True
    # IDSchema[Model] and IDRef[Model], not a schema that inherits from them
    if (
        isinstance(annotation, type)
        and issubclass(annotation, IDSchema)
        and annotation._get_sql_model_annotation() is not None
    ):
        return True
    for arg in (*get_args(annotation), *_pydantic_generic_args(annotation)):
        if _holds_reference(arg, seen):
            return True
    if not isinstance(annotation, type) or annotation in seen:
        return False
    seen.add(annotation)
    return any(
        _holds_reference(field_type, seen)
        or any(isinstance(m, RefExists) for m in metadata)
        for _, field_type, metadata in _fields_of(annotation)
    )


def _can_answer_not_found(prefix: str, path: str, endpoint: Callable) -> bool:
    """Whether a route of a CRUD view can answer 404 without code of the view:
    its path has a parameter, so the row or its parent can be missing, or its
    parameters hold a reference to a row."""
    if "{" in prefix + path:
        return True
    seen: set[Any] = set()
    return any(
        _holds_reference(_evaluated(parameter.annotation, endpoint), seen)
        for parameter in inspect.signature(endpoint).parameters.values()
    )


def _filled_responses(
    responses: Mapping[Any, Mapping[str, Any] | None], view_cls: type
) -> dict[Any, Any]:
    """``responses`` of a route or a view, with the view's types in place of the
    markers in each ``model``. A status set to ``None`` stays: it removes a
    response when the levels are merged."""
    filled: dict[Any, Any] = {}
    for status, response in responses.items():
        if response is None:
            filled[status] = None
            continue
        model = response.get("model")
        new_model = _replace_schema_types(model, view_cls)
        filled[status] = (
            response if new_model is model else {**response, "model": new_model}
        )
    return filled


def _merged_responses(*levels: Mapping[Any, Any]) -> dict[Any, Any]:
    """The responses of ``levels``, the last level wins. ``404`` and ``"404"`` are one
    status, and a status set to ``None`` is left out."""
    merged: dict[str, tuple[Any, Any]] = {}
    for level in levels:
        for status, response in level.items():
            merged[str(int(status)) if isinstance(status, int) else status] = (
                status,
                response,
            )
    return {
        status: response for status, response in merged.values() if response is not None
    }


#: Before 0.129, FastAPI merges ``openapi_extra`` into the dict that the app
#: documents, so a header would show on the other routes of the app too.
_FASTAPI_COPIES_RESPONSES = tuple(map(int, fastapi.__version__.split(".")[:2])) >= (
    0,
    129,
)


def _with_response_headers(
    openapi_extra: Mapping[str, Any],
    status: int,
    headers: Mapping[str, Any],
    *documented: Mapping[Any, Mapping[str, Any] | None],
) -> Mapping[str, Any]:
    """``openapi_extra`` with ``headers`` on the response for ``status``, without
    the ones that the user documents.

    FastAPI merges ``openapi_extra`` into the finished operation. So what the app
    or a router documents for this status stays, which the ``responses`` of the
    route would replace.
    """
    if not _FASTAPI_COPIES_RESPONSES:
        return openapi_extra
    status_key = str(int(status))
    shown = {
        name.lower()
        for responses in documented
        for key, response in responses.items()
        if str(key) == status_key and response
        for name in response.get("headers", {})
    }
    headers = {name: h for name, h in headers.items() if name.lower() not in shown}
    if not headers:
        return openapi_extra
    extra = copy.deepcopy(dict(openapi_extra))
    response = extra.setdefault("responses", {}).setdefault(status_key, {})
    response["headers"] = {**headers, **response.get("headers", {})}
    return extra


#: ``{id}`` in a path, also with a converter, as in ``{id:int}``.
_ID_IN_PATH = re.compile(r"\{id(?=[:}])")


def _reads_path_id(endpoint: Callable) -> bool:
    """Whether a route reads the view's id from its path: the path has ``{id}``,
    and the route has the view's id parameter, ``id: IDType``."""
    path = endpoint._api_route_args[0]  # type: ignore[attr-defined]
    return _ID_IN_PATH.search(path) is not None and _is_view_id_param(endpoint)


def _path_id_name(endpoint: Callable, view_cls: Any) -> str:
    """The name that ``{id}`` gets in the path of a route: the name in
    ``id_path_param`` for a route that reads the view's id, else ``id``."""
    return _view_id_path_param(view_cls) if _reads_path_id(endpoint) else "id"


def _view_route_args(endpoint: Callable, view_cls: Any) -> tuple[str, dict[str, Any]]:
    """The path and the route arguments of ``endpoint``, for this view.

    ``response_model`` can hold a marker. In a route that reads the view's id,
    ``{id}`` gets the name in ``id_path_param``. A path parameter annotated
    ``IDType`` gets the converter of the view's id type, unless the path
    gives one already. The decorator's arguments stay as written, so a
    subclass with another id type or another name gets its own path.
    """
    path, route_kwargs = endpoint._api_route_args  # type: ignore[attr-defined]
    response_model = route_kwargs.get("response_model")
    filled = _replace_schema_types(response_model, view_cls)
    if filled is not response_model:
        route_kwargs = {**route_kwargs, "response_model": filled}
    if route_kwargs.get("responses"):
        route_kwargs = {
            **route_kwargs,
            "responses": _filled_responses(route_kwargs["responses"], view_cls),
        }
    # Not a dict lookup: an id type with metadata, such as Annotated[int, {...}],
    # cannot be hashed.
    id_type = _view_id_type(view_cls)
    converter = "int" if id_type is int else "uuid" if id_type is UUID else None
    id_name = _path_id_name(endpoint, view_cls)
    path = _ID_IN_PATH.sub("{" + id_name, path)
    if converter is not None:
        for name, annotation in inspect.get_annotations(endpoint).items():
            if _is_id_type(annotation, endpoint):
                name = id_name if name == "id" else name
                path = path.replace(f"{{{name}}}", f"{{{name}:{converter}}}")
    return path, route_kwargs


def _reject_routes_that_clash(view_cls: Any, api_router: fastapi.APIRouter) -> None:
    """Refuse two routes of a CRUD view that the spec cannot tell apart.

    Two routes with the same path and the same HTTP method: the server runs only
    the first, so the second never answers. When both are in the spec, the spec
    shows the second. This happens when a method of your own,
    such as ``@fr.get("/{id}") read_tag``, sits next to ``get_one_endpoint``.

    OpenAPI also says: "Templated paths with the same hierarchy but different
    templated names MUST NOT exist as they are identical." The spec shows both
    paths, and with one HTTP method the server never reaches the second. For this
    rule, a route that the spec leaves out does not count."""
    routes = [
        route
        for route in api_router.routes
        if isinstance(route, fastapi.routing.APIRoute)
    ]
    for index, route in enumerate(routes):
        for first in routes[:index]:
            if first.path_format == route.path_format and first.methods & route.methods:
                raise RestlyConfigurationError(
                    f"{view_cls.__name__}: the routes {_route_label(first)} and "
                    f"{_route_label(route)} have the same path and HTTP method. "
                    f"The server runs only the first, so the second never "
                    f"answers, and the spec can show the wrong one. Leave one of "
                    f"them out: set its route method to None in the view."
                )
    seen: dict[str, fastapi.routing.APIRoute] = {}
    for route in routes:
        if not route.include_in_schema:
            continue
        first = seen.setdefault(re.sub(r"\{[^}]*\}", "{}", route.path_format), route)
        if first.path_format == route.path_format:
            continue
        raise RestlyConfigurationError(
            f"{view_cls.__name__}: the paths {_route_label(first)} and "
            f"{_route_label(route)} differ only in the names of their parameters, and "
            f"OpenAPI does not allow this. Use the same name in both paths."
        )


def _route_label(route: fastapi.routing.APIRoute) -> str:
    """The path of ``route``, with its methods and its name: ``/tags/{id} (PUT put)``."""
    return f"{route.path_format} ({' '.join(sorted(route.methods))} {route.name})"


def _reject_unread_path_parameter(
    view_cls: Any, name: str, path: str, endpoint: Callable, route: Any
) -> None:
    """A route with ``fr.modify_route("/{role_id}")`` and a parameter ``id: IDType``
    looks right, but ``id`` reads the query and nothing reads the path. With a
    ``Path(...)`` on ``id``, it reads a path parameter ``id`` that the path does
    not have. So OpenAPI is wrong and each request answers 422. A dependency can
    read the path."""
    if not _is_view_id_param(endpoint):
        return
    in_path = set(re.findall(r"\{(\w+)", route.path_format))
    if any(field.name == "id" for field in route.dependant.query_params):
        reads = "the query"
    elif lost := [
        field.alias
        for field in route.dependant.path_params
        if field.name == "id" and field.alias not in in_path
    ]:
        reads = f"a path parameter {lost[0]}, and the path has none"
    else:
        return
    read = {
        field.alias
        for dependant in dependants(route.dependant)
        for field in dependant.path_params
    }
    unread = [found for found in re.findall(r"\{(\w+)", path) if found not in read]
    if unread:
        raise RestlyConfigurationError(
            f"{view_cls.__name__}.{name}: nothing reads the parameter {unread[0]} of "
            f"the path {path}. The parameter id reads {reads}. Write {{id}} in the "
            f"path, or write the route method with a parameter {unread[0]}."
        )


def _with_id_path_param(
    view_cls: Any, name: str, endpoint: Callable, id_name: str
) -> Callable:
    """The endpoint that FastAPI calls, when ``id_path_param`` gives the id of a route
    the name ``id_name`` in the path.

    FastAPI sees a parameter with this name, so it reads it as any path
    parameter: what the route says about ``id`` stays, such as a ``Path`` with a
    description, a ``Field`` or a validator. The method still gets ``id``. The
    wrapper is not on the class, so a subclass with another name starts from
    what the author wrote.
    """
    signature = inspect.signature(endpoint)
    if id_name in signature.parameters:
        raise RestlyConfigurationError(
            f"{view_cls.__name__}.{name} has a parameter {id_name}, and id_path_param "
            f"gives this name to the id in the path. FastAPI would read both "
            f"parameters from the path. Give one of the two another name."
        )
    # A decorator without async around an async endpoint returns a coroutine.
    if inspect.iscoroutinefunction(endpoint) or inspect.iscoroutinefunction(
        inspect.unwrap(endpoint)
    ):

        @functools.wraps(endpoint)
        async def wrapped(**kwargs: Any) -> Any:
            kwargs["id"] = kwargs.pop(id_name)
            return await endpoint(**kwargs)

    else:

        @functools.wraps(endpoint)
        def wrapped(**kwargs: Any) -> Any:
            kwargs["id"] = kwargs.pop(id_name)
            return endpoint(**kwargs)

    _keep_annotations(wrapped, endpoint)
    # FastAPI reads string annotations in the module of the function it
    # calls; an older FastAPI does not look through the wrapper
    wrapped.__signature__ = signature.replace(  # type: ignore[attr-defined]
        parameters=[
            param.replace(
                name=id_name if param.name == "id" else param.name,
                annotation=_evaluated(param.annotation, endpoint),
                default=_own_default(param.default),
            )
            for param in signature.parameters.values()
        ],
        return_annotation=_evaluated(signature.return_annotation, endpoint),
    )
    return wrapped


def _own_default(default: Any) -> Any:
    """A copy of a ``Path(...)`` that is the default of a parameter. FastAPI
    writes the name of the parameter on this object, as its alias, and the views
    that inherit the route share the object. So a view with a name of its own
    gets a copy, without the alias ``id`` that a view with the name ``id`` left
    on it."""
    if not isinstance(default, fastapi.params.Path):
        return default
    default = copy.copy(default)
    if default.alias == "id":
        default.alias = None
    return default


def _keep_annotations(wrapped: Callable, endpoint: Callable) -> None:
    """Give a wrapper the annotations of ``endpoint``. On Python 3.14,
    ``functools.wraps`` copies ``__annotate__``. A copy of a route has none, so
    the wrapper would have no annotations, and a check that reads them would
    see no id parameter."""
    wrapped.__annotations__ = dict(inspect.get_annotations(endpoint))


def _view_response_kind(view_cls: Any, endpoint: Callable) -> tuple[str | None, Any]:
    """How a route answers with the view's response, and the response model
    that Restly sets for it, if any.

    The kind is ``"single"`` for one row, ``"many"`` for a list of rows, and
    ``"list"`` for a ``ListResult``. It comes from the response that the route
    declares: the ``response_model`` of its decorator, else its return
    annotation. A marker of the view's response, the view's own response
    schema, or the view's model in the return annotation, declares the view's
    response, also with ``| None``. Another class that the route names keeps
    FastAPI's behaviour.

    The kind is ``"undeclared"`` for a route that says nothing about the fields
    of a row, see :func:`_names_no_fields`. FastAPI would then write each
    attribute of a row, also of a ``WriteOnly`` column.
    """
    _, route_kwargs = endpoint._api_route_args  # type: ignore[attr-defined]
    in_decorator = "response_model" in route_kwargs
    if in_decorator:
        declared = route_kwargs["response_model"]
    else:
        declared = inspect.get_annotations(endpoint).get("return")
    declared = _replace_schema_types(_evaluated(declared, endpoint), view_cls)
    if declared is None or _names_no_fields(declared):
        return "undeclared", None
    declared, optional = _without_none(declared)
    kind, response_model = _declared_view_response(view_cls, declared, in_decorator)
    if optional and response_model is not None:
        response_model = Union[response_model, None]
    return kind, response_model


def _names_no_fields(annotation: Any, seen: set[Any] | None = None) -> bool:
    """Whether ``annotation`` leaves the fields of a row open: ``Any``, ``object``,
    a bare container such as ``dict``, or a type that holds one of these, such as
    ``dict[str, Any]``. A class that the route names has fields, also a class with
    a field of type ``Any``."""
    seen = set() if seen is None else seen
    annotation = _alias_value(annotation, seen)
    if get_origin(annotation) is Literal:
        return False
    args = get_args(annotation)
    if args:
        return any(_names_no_fields(arg, seen) for arg in args)
    bare = get_origin(annotation) or annotation
    return any(bare is open_type for open_type in _OPEN_TYPES)


def _declared_view_response(
    view_cls: Any, declared: Any, in_decorator: bool
) -> tuple[str | None, Any]:
    """The kind and the response model of :func:`_view_response_kind`, for a
    declared response without ``None``.

    A marker declares the view's response, and so does the view's own
    response schema or list response schema, such as the one from
    :func:`~fastapi_restly.schemas.derive_response_schema`: each call with
    the same schema returns that same class.
    """
    response = view_cls.response_schema
    list_response = _bare(view_cls.list_response_schema)
    declared = _bare(declared)
    if declared is response:
        return "single", None
    if declared is list_response:
        return "list", None
    if get_origin(declared) is list:
        (item,) = get_args(declared) or (None,)
        item = _bare(item)
        if item is response:
            return "many", None
        if not in_decorator and item is view_cls.model:
            return "many", list[response]  # type: ignore[valid-type]
    if not in_decorator and declared is view_cls.model:
        return "single", response
    return None, None


def _with_view_response(
    view_cls: Any, endpoint: Callable, route_kwargs: dict[str, Any]
) -> tuple[Callable, dict[str, Any]]:
    """The endpoint that FastAPI calls, and its route arguments.

    A route that declares the view's response answers through the view's
    response step, also when it returns the row: a row goes through
    ``to_single_response``, each row of a list, or of another
    iterable such as the result of ``session.scalars()``, too, and a
    ``ListResult`` through ``to_list_response``. Anything else, such as
    ``None`` or a response object that the route built itself, goes out as
    it is.

    A route that declares no response does the same for a row of the view's
    model and for a ``ListResult``, see :func:`_view_response_steps`.
    """
    kind, response_model = _view_response_kind(view_cls, endpoint)
    function = inspect.unwrap(endpoint)
    streams = inspect.isgeneratorfunction(function) or inspect.isasyncgenfunction(
        function
    )
    if kind is None or (kind == "undeclared" and streams):
        return endpoint, route_kwargs
    if streams:
        # FastAPI does not filter the items here, so a WriteOnly column of a
        # row would go out.
        remove = (
            ", and remove response_model" if "response_model" in route_kwargs else ""
        )
        raise RestlyConfigurationError(
            f"{view_cls.__name__}.{getattr(function, '__name__', 'route')} yields "
            "its rows, so its response is a stream. Declare the type of one item "
            "in the return annotation: 'AsyncIterable[ViewResponse]', or "
            f"'Iterable[ViewResponse]' for a plain 'def'{remove}. FastAPI "
            "filters the items of a stream only from version 0.141 on: an older "
            "FastAPI sends every attribute of the row, also a WriteOnly column. "
            "There, return a list in place of a stream."
        )
    if response_model is not None:
        route_kwargs = {**route_kwargs, "response_model": response_model}
    signature = inspect.signature(endpoint)
    self_name = next(iter(signature.parameters))

    def respond(view: Any, result: Any) -> _Steps:
        if kind == "undeclared":
            return (yield from _view_response_steps(view, result))
        if kind == "single" and _is_row(result):
            return (yield ("single", result))
        if kind == "many" and _is_rows(result):
            rows = list(result)
            if not all(_is_row(row) for row in rows):
                # the iterable is used up: send the items that it gave
                return rows
            responses = []
            for row in rows:
                responses.append((yield ("single", row)))
            return responses
        if kind == "list" and isinstance(result, ListResult):
            return (yield ("list", result))
        return result

    # A decorator without async around an async endpoint returns a coroutine.
    awaits = inspect.iscoroutinefunction(endpoint) or inspect.iscoroutinefunction(
        function
    )
    if getattr(view_cls, "_fr_async_view", False):
        # An async view awaits its response methods, so the wrapper is async.
        # A sync endpoint still runs in a thread, as FastAPI would run it.

        @functools.wraps(endpoint)
        async def wrapped(*args: Any, **kwargs: Any) -> Any:
            if awaits:
                result = await endpoint(*args, **kwargs)
            else:
                result = await run_in_threadpool(endpoint, *args, **kwargs)
            view = args[0] if args else kwargs[self_name]
            return await _run_steps_async(view, respond(view, result))

    elif awaits:

        @functools.wraps(endpoint)
        async def wrapped(*args: Any, **kwargs: Any) -> Any:
            result = await endpoint(*args, **kwargs)
            view = args[0] if args else kwargs[self_name]
            return _run_steps(view, respond(view, result))

    else:

        @functools.wraps(endpoint)
        def wrapped(*args: Any, **kwargs: Any) -> Any:
            result = endpoint(*args, **kwargs)
            view = args[0] if args else kwargs[self_name]
            return _run_steps(view, respond(view, result))

    _keep_annotations(wrapped, endpoint)
    # FastAPI reads string annotations in the module of the function it
    # calls; an older FastAPI does not look through the wrapper
    wrapped.__signature__ = signature.replace(  # type: ignore[attr-defined]
        parameters=[
            param.replace(annotation=_evaluated(param.annotation, endpoint))
            for param in signature.parameters.values()
        ],
        return_annotation=(
            response_model
            if response_model is not None
            else _evaluated(signature.return_annotation, endpoint)
        ),
    )
    return wrapped, route_kwargs


#: The steps of a response, as a generator: each step that it yields asks the
#: view for ``("single", row)`` or ``("list", list_result)``, and gets back
#: what ``to_single_response`` or ``to_list_response`` returned. The logic is
#: written once, and :func:`_run_steps` or :func:`_run_steps_async` answers the
#: steps with the sync or the async methods of the view.
_Steps = Generator[tuple[str, Any], Any, Any]


def _run_steps(view: Any, steps: _Steps) -> Any:
    """The value of ``steps``, with the response methods of a sync view."""
    answer = None
    while True:
        try:
            kind, value = steps.send(answer)
        except StopIteration as done:
            return done.value
        if kind == "single":
            answer = view._single_response(value)
        else:
            answer = view.to_list_response(value)


async def _run_steps_async(view: Any, steps: _Steps) -> Any:
    """The value of ``steps``, with the response methods of an async view."""
    answer = None
    while True:
        try:
            kind, value = steps.send(answer)
        except StopIteration as done:
            return done.value
        if kind == "single":
            answer = await view._single_response(value)
        else:
            answer = await view.to_list_response(value)


def _view_response_steps(view: Any, value: Any, in_dict: bool = False) -> _Steps:
    """``value`` with the view's response in place of a row of the view's model and
    a ``ListResult``.

    Restly looks at what a route would sensibly return, and no further: the value
    itself, a list whose first item is a row, and a dict that has one of these in
    its first values. So a large payload without rows costs nothing, and stays the
    same object.

    A response object cannot go inside a dict, so a ``ListResult`` there gives its
    items if ``to_list_response`` returns one, as on a react-admin view.
    """
    if isinstance(value, view.model):
        return (yield ("single", value))
    if isinstance(value, ListResult):
        response = yield ("list", value)
        if not (in_dict and isinstance(response, Response)):
            return response
        items = []
        for row in value.objects:
            items.append((yield ("single", row)))
        return items
    if _is_list_of_rows(view, value):
        items = []
        for item in value:
            if isinstance(item, view.model):
                item = yield ("single", item)
            items.append(item)
        return items
    if (
        not in_dict
        and isinstance(value, dict)
        and any(
            isinstance(item, (view.model, ListResult)) or _is_list_of_rows(view, item)
            for item in itertools.islice(value.values(), _DICT_VALUES_TO_CHECK)
        )
    ):
        responses = {}
        for key, item in value.items():
            responses[key] = yield from _view_response_steps(view, item, in_dict=True)
        return responses
    return value


def _is_list_of_rows(view: Any, value: Any) -> bool:
    return isinstance(value, list) and bool(value) and isinstance(value[0], view.model)


def _is_row(value: Any) -> bool:
    """Whether ``value`` is an ORM object."""
    return isinstance(sa_inspect(value, raiseerr=False), InstanceState)


def _is_rows(result: Any) -> bool:
    """Whether ``result`` can be a list of rows: an iterable that is not
    text, a mapping, a model or a response."""
    return isinstance(result, Iterable) and not isinstance(
        result, (str, bytes, Mapping, pydantic.BaseModel, Response)
    )


def _reject_schema_types_on_a_plain_view(
    view_cls: type, name: str, endpoint: Callable, route_kwargs: Mapping[str, Any]
) -> None:
    """Raise when a route of a plain View uses a marker: there is no type to
    put in its place."""
    sig = inspect.signature(endpoint)
    annotations = [p.annotation for p in sig.parameters.values()]
    annotations += [sig.return_annotation, route_kwargs.get("response_model")]
    annotations += _models_in(route_kwargs.get("responses"))
    for annotation in annotations:
        marker = _schema_type_in(_evaluated(annotation, endpoint))
        if marker is not None:
            _raise_on_a_plain_view(view_cls, f"{view_cls.__name__}.{name}", marker)


def _models_in(responses: Mapping[Any, Mapping[str, Any] | None] | None) -> list[Any]:
    return [
        response.get("model")
        for response in (responses or {}).values()
        if response is not None
    ]


def _raise_on_a_plain_view(view_cls: type, where: str, marker: SchemaType) -> NoReturn:
    raise RestlyConfigurationError(
        f"{where} uses {marker!r}, which stands for a type of a CRUD view. "
        f"{view_cls.__name__} is a plain View, so it has no such type. Write the "
        "type, or base the view on fr.AsyncRestView or fr.RestView."
    )


def _reject_schema_types_in_fields(
    view_cls: type, name: str, endpoint: Callable, route_kwargs: Mapping[str, Any]
) -> None:
    """Raise when a route names a Pydantic class with a marker in a field: the
    field would have no type in OpenAPI."""
    sig = inspect.signature(endpoint)
    annotations = [p.annotation for p in sig.parameters.values()]
    annotations += [sig.return_annotation, route_kwargs.get("response_model")]
    annotations += _models_in(route_kwargs.get("responses"))
    _reject_markers_in_fields(
        f"{view_cls.__name__}.{name}",
        [_evaluated(annotation, endpoint) for annotation in annotations],
    )


def _reject_markers_in_fields(where: str, annotations: Iterable[Any]) -> None:
    seen: set[Any] = set()
    for annotation in annotations:
        found = _schema_type_in_a_field(annotation, seen)
        if found is not None:
            model, field, marker = found
            raise RestlyConfigurationError(
                f"{where} names the class {model.__name__}, "
                f"and its field {field} uses {marker!r}. Restly fills a marker "
                "in the annotations of a route, not in a field of a class, so "
                "this field would have no type in OpenAPI. Make the class "
                "generic and write Wrapper[ViewResponse] in the route, or build "
                "the class in a fastapi_restly.views.SchemaType function."
            )


#: The arguments of ``APIRouter.add_api_route()`` for one route.
_RouteCall = tuple[str, Callable, dict[str, Any]]


def _init_api_router(
    view_cls: type[View], parent_router: fastapi.APIRouter
) -> tuple[fastapi.APIRouter, list[_RouteCall]]:
    """The router of the view, and the calls that added its routes.
    ``parent_router`` is the router that the view goes on."""
    # Also for a plain View, which _check_renamed_names does not see.
    _check_removed_settings(view_cls)
    # Each level of the class hierarchy adds to these, base first: a subclass
    # cannot drop a guard its base declares.
    levels = [c.__dict__ for c in reversed(view_cls.mro())]
    prefix = "".join(level["prefix"] for level in levels if "prefix" in level)
    dependencies: list[Any] = []
    responses: dict[int | str, dict[str, Any] | None] = {}
    for level in levels:
        # A subclass that spells out ``[own, *Base.dependencies]`` lists the
        # base's entries again, and ``own`` still runs first.
        dependencies = _added_dependencies(dependencies, level.get("dependencies"))
        responses.update(level.get("responses") or {})
    is_rest_view = issubclass(view_cls, BaseRestView)
    if is_rest_view:
        responses = _filled_responses(responses, view_cls)
    else:
        for model in _models_in(responses):
            if (marker := _schema_type_in(model)) is not None:
                _raise_on_a_plain_view(
                    view_cls, f"The responses of {view_cls.__name__}", marker
                )
    _reject_markers_in_fields(
        f"The responses of {view_cls.__name__}", _models_in(responses)
    )
    tags = _get_router_tags(view_cls, prefix, bool(parent_router.tags))
    # The responses go on each route: a router would add a response back that
    # a route removes.
    api_router = fastapi.APIRouter(prefix=prefix, tags=tags, dependencies=dependencies)
    calls: list[_RouteCall] = []

    # Find all endpoint functions in this class and add them to the router
    list_parameters: Callable[[], list[dict[str, Any]]] | None = None
    for name, attr in list(view_cls.__dict__.items()):
        if isinstance(attr, _ModifiedRoute):
            raise RestlyConfigurationError(
                f"{view_cls.__name__}.{name} got fr.modify_route after the "
                f"class was defined. Use it in the class body."
            )
        if not hasattr(attr, "_api_route_args"):
            continue
        endpoint = attr
        id_name = "id"
        if is_rest_view:
            id_name = _path_id_name(endpoint, view_cls)
            path, route_kwargs = _view_route_args(endpoint, view_cls)
        else:
            path, route_kwargs = endpoint._api_route_args
            _reject_schema_types_on_a_plain_view(view_cls, name, endpoint, route_kwargs)
        _reject_schema_types_in_fields(view_cls, name, endpoint, route_kwargs)
        defaults = {}
        # A name that the route chooses gives FastAPI the summary and the
        # operation ID, as on any other route.
        if is_rest_view and name in _CRUD_ROUTE_METADATA and "name" not in route_kwargs:
            route_name, summary = _CRUD_ROUTE_METADATA[name]
            # FastAPI carries placeholders through include_router(), so an
            # explicit generator on the route, router, or app still wins.
            # https://github.com/fastapi/fastapi/blob/0.115.0/fastapi/utils.py
            defaults = {
                "name": route_name,
                "summary": summary,
                "generate_unique_id_function": Default(
                    functools.partial(
                        _generate_crud_operation_id,
                        is_member=name not in {"get_many_endpoint", "create_endpoint"},
                    )
                ),
            }
        route_kwargs = {**defaults, **route_kwargs}
        route_responses = route_kwargs.get("responses") or {}
        own: dict[int | str, dict[str, Any]] = {}
        if is_rest_view:
            own = _without_documented(
                _own_responses(
                    view_cls,
                    name,
                    parent_router.prefix + prefix,
                    path,
                    endpoint,
                    route_kwargs,
                ),
                (*parent_router.responses, *responses, *route_responses),
            )
        route_kwargs["responses"] = _merged_responses(own, responses, route_responses)
        if is_rest_view:
            route_kwargs["openapi_extra"] = _with_response_headers(
                route_kwargs.get("openapi_extra") or {},
                route_kwargs.get("status_code") or 200,
                view_cls._response_headers(name),  # type: ignore[attr-defined]
                parent_router.responses,
                route_kwargs["responses"],
            )
            endpoint, route_kwargs = _with_view_response(
                view_cls, endpoint, route_kwargs
            )
            if id_name != "id":
                endpoint = _with_id_path_param(view_cls, name, endpoint, id_name)
        if getattr(endpoint, "_fr_list_guard", False):
            if list_parameters is None:
                list_parameters = functools.cache(
                    functools.partial(
                        _list_openapi_parameters, _list_params_schema(view_cls)
                    )
                )
            route_kwargs["openapi_extra"] = _ListRouteExtra(
                route_kwargs.get("openapi_extra") or {}, list_parameters
            )
        for call in _route_calls(view_cls, path, endpoint, route_kwargs):
            _add_api_route(api_router, call)
            calls.append(call)
        if is_rest_view:
            _reject_unread_path_parameter(
                view_cls, name, path, endpoint, api_router.routes[-1]
            )
        if getattr(endpoint, "_fr_list_guard", False):
            _check_route_query_keys(
                view_cls.__name__,
                name,
                api_router.routes[-1].dependant,  # type: ignore[attr-defined]
                (
                    key
                    for key, _, _ in _list_params_fields(_list_params_schema(view_cls))
                ),
            )
    if is_rest_view:
        _reject_routes_that_clash(view_cls, api_router)

    return api_router, calls


#: The methods of a route that writes.
_WRITE_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})
#: The routes whose handler reads the saved row back through the scope.
_SCOPE_CHECKED_ROUTES = frozenset({"create_endpoint", "update_endpoint", "put"})


def _own_responses(
    view_cls: type[BaseRestView],
    name: str,
    prefix: str,
    path: str,
    endpoint: Callable,
    route_kwargs: Mapping[str, Any],
) -> dict[int | str, dict[str, Any]]:
    """The error responses that a route of a CRUD view documents by itself:
    the ones that Restly can answer on it, or that the ``authorize`` of the
    view can.

    - ``403``: see :func:`_can_answer_forbidden`.
    - ``404``: see :func:`_can_answer_not_found`.
    - ``409``: a write can break a rule of the database, such as a unique
      value, and each write block of Restly answers that with 409. So this
      goes on each route with a write method, also a custom one.
    """
    methods = {method.upper() for method in route_kwargs.get("methods") or ()}
    writes = bool(methods & _WRITE_METHODS)
    own: dict[int | str, dict[str, Any]] = {}
    if _can_answer_forbidden(view_cls, name, writes):
        own[403] = {"description": "Forbidden"}
    if _can_answer_not_found(prefix, path, endpoint):
        own[404] = {"description": "Not found"}
    if writes:
        own[409] = {"description": "Conflict"}
    return own


def _can_answer_forbidden(
    view_cls: type[BaseRestView], name: str, writes: bool
) -> bool:
    """Whether a route of a CRUD view documents a 403 by itself.

    - The create and update handlers refuse a saved row that the scope of the
      view hides. A view without a scope refuses none.
    - An ``authorize`` of the view can refuse each action. Only a route that
      ``writes`` documents that: an ``authorize`` often lets reads through,
      and Restly cannot see whether it does.
    """
    if name in _SCOPE_CHECKED_ROUTES and resolve_scope(view_cls) is not UNSCOPED:
        return True
    # Restly's own authorize allows everything. A view directly on BaseRestView
    # has none.
    authorize = getattr(view_cls, "authorize", None)
    overridden = authorize is not None and not hasattr(authorize, "_fr_default")
    return writes and overridden


def _without_documented(
    own: Mapping[int | str, dict[str, Any]], documented: Iterable[Any]
) -> dict[int | str, dict[str, Any]]:
    """The responses ``own`` of Restly without the ones that the user
    documents: on the view, on the route or on the router that the view goes
    on, for the status itself or for all errors, as ``"4XX"`` or
    ``"default"``. Else a response without a body would take the place of the
    error model of the app. FastAPI treats its own 422 in the same way."""
    # str() of an http.HTTPStatus is its number
    statuses = {str(status) for status in documented}
    if statuses & {"4XX", "default"}:
        return {}
    return {status: own[status] for status in own if str(status) not in statuses}


_CRUD_ROUTE_METADATA = {
    "get_many_endpoint": ("get_many", "List"),
    "get_one_endpoint": ("get_one", "Get"),
    "create_endpoint": ("create", "Create"),
    "update_endpoint": ("update", "Update"),
    "delete_endpoint": ("delete", "Delete"),
    "put": ("put", "Update (PUT)"),
}


def _generate_crud_operation_id(
    route: fastapi.routing.APIRoute, *, is_member: bool
) -> str:
    """Combine the mounted resource path and action, omitting the member key."""
    path = route.path_format.rstrip("/")
    if is_member:
        path = re.sub(r"/\{[^}]+\}$", "", path)
    segments = [
        f"by_{segment[1:-1]}" if segment.startswith("{") else segment
        for segment in path.strip("/").split("/")
        if segment
    ]
    resource = re.sub(r"\W+", "_", "_".join(segments)).strip("_") or "root"
    action = {"get_many": "list", "get_one": "get"}.get(route.name, route.name)
    return re.sub(r"\W+", "_", f"{resource}_{action}").strip("_")


def _get_router_tags(
    view_cls: type[View], prefix: str, tagged: bool
) -> list[str | Enum]:
    """The tags of the view. FastAPI adds the tags of the router that the view
    goes on in front of them. Restly makes a tag only for a router without
    tags, so that a route on a tagged router is in one group, as a plain route
    on that router is."""
    if view_cls.tags is not None:
        return list(view_cls.tags)
    if tagged:
        return []
    return [_derive_tag_from_prefix(prefix) or view_cls.__name__]


def _derive_tag_from_prefix(prefix: str) -> str | None:
    segments = [segment for segment in prefix.strip("/").split("/") if segment]
    if not segments:
        return None
    return segments[-1].replace("-", " ").replace("_", " ").title()


def _route_calls(
    view_cls: type[View], path: str, endpoint: Callable, route_kwargs: dict[str, Any]
) -> list[_RouteCall]:
    """The routes of one endpoint: two for the list and the create of a CRUD
    view, with and without a slash at the end."""
    if _should_add_collection_route_alias(view_cls, path):
        hidden_alias_kwargs = {**route_kwargs, "include_in_schema": False}
        return [("", endpoint, route_kwargs), ("/", endpoint, hidden_alias_kwargs)]
    return [(path, endpoint, route_kwargs)]


def _add_api_route(api_router: fastapi.APIRouter, call: _RouteCall) -> None:
    path, endpoint, route_kwargs = call
    api_router.add_api_route(path, endpoint, **route_kwargs)


def _should_add_collection_route_alias(view_cls: type[View], path: str) -> bool:
    return issubclass(view_cls, BaseRestView) and path == "/"
