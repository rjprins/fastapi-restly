"""Find the routes of an app and their dependencies, on every FastAPI version
that Restly supports.

FastAPI 0.137 changed how an app holds the routes of a router that it
includes. Before, ``include_router`` copied those routes into ``app.routes``.
Now ``app.routes`` holds one entry for the router, and FastAPI builds the
routes from it when it needs them.
"""

from collections.abc import Iterable, Iterator
from typing import Any

from fastapi.dependencies import models as dependency_models
from fastapi.dependencies.models import Dependant
from starlette.routing import BaseRoute
from starlette.types import Scope


def iter_routes(routes: Iterable[BaseRoute]) -> Iterator[Any]:
    """Each route in ``routes``, and each route of the routers they include.

    On FastAPI 0.137 and later, a route of an included router comes as
    FastAPI's context of the route. Its ``path`` has the prefix of the
    router, and its ``dependant`` has the dependencies of the app and the
    router. :func:`original_route` gives the route object itself.
    """
    for route in routes:
        expand = getattr(route, "effective_route_contexts", None)
        if expand is None:
            yield route
        else:
            yield from expand()


def original_route(route: Any) -> Any:
    """The route object of a route that :func:`iter_routes` yields."""
    return getattr(route, "original_route", route)


def matched_route(scope: Scope) -> Any:
    """The route that a request matched, with the dependencies of the app and
    of its routers.

    On FastAPI 0.137 and later, ``scope["route"]`` is the route object
    without those dependencies, so this reads FastAPI's context of the route.
    The context can also be of something around the route: of the mount, for a
    route of an app that a router mounts. A WebSocket route has a context
    without dependencies, and there the route object has them all.
    """
    route = scope.get("route")
    fastapi_scope = scope.get("fastapi")
    if isinstance(fastapi_scope, dict):
        context = fastapi_scope.get("effective_route_context")
        if context is not None and original_route(context) is route:
            return context
    return route


def dependants(dependant: Dependant) -> Iterator[Dependant]:
    """``dependant`` and every dependency below it."""
    pending = [dependant]
    while pending:
        current = pending.pop()
        yield current
        pending.extend(current.dependencies)


def sharing_key(dependant: Dependant) -> Any:
    """The key under which FastAPI keeps the result of a dependency. In one
    request, two dependencies with the same key get the same result.

    FastAPI has no public name for it. The last part is for a version that
    moves it again: it knows the function and the ``scope``, and not the scopes
    of ``Security``. A test fails when a new version needs that part.
    """
    get_key = getattr(dependency_models, "_get_cache_key", None)
    if get_key is not None:
        return get_key(dependant=dependant)
    return getattr(
        dependant, "cache_key", (dependant.call, getattr(dependant, "scope", None))
    )
