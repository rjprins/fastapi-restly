"""A method of a view must have the kind of the method of Restly that it
replaces: ``async def`` where Restly awaits it, and ``def`` where it does not.

A method of the other kind would not run. An ``async def authorize`` on a sync
view, for example, refuses nothing. So the view class fails when Python
creates it. Endpoint methods and other routes may have either kind.
"""

import functools
import inspect
from typing import Any

import pytest

import fastapi_restly as fr
from fastapi_restly.exc import RestlyConfigurationError
from fastapi_restly.views._guards import _FINAL_HANDLERS, _FINAL_LOADS, _method_kinds

VIEWS = [fr.AsyncRestView, fr.RestView, fr.AsyncReactAdminView, fr.ReactAdminView]


def _view(base: type, **attributes: Any) -> type:
    return type("NoteView", (base,), attributes)


def _plain(self: Any, *args: Any, **kwargs: Any) -> None:
    return None


async def _coroutine(self: Any, *args: Any, **kwargs: Any) -> None:
    return None


def _cases() -> list[Any]:
    return [
        pytest.param(base, name, awaited, id=f"{base.__name__}.{name}")
        for base in VIEWS
        for name, awaited in _method_kinds(base).items()
        # an override of these fails for another reason
        if name not in (*_FINAL_HANDLERS, *_FINAL_LOADS)
        and not (name == "not_found" and getattr(base, "_fr_async_view", False))
    ]


@pytest.mark.parametrize(("base", "name", "awaited"), _cases())
def test_a_method_of_the_other_kind_fails(base, name, awaited):
    """For each method that Restly calls, also one that a later version adds."""
    with pytest.raises(RestlyConfigurationError) as caught:
        _view(base, **{name: _plain if awaited else _coroutine})

    message = str(caught.value)
    assert message.startswith(f"NoteView.{name} ")
    assert f"Write '{'async def' if awaited else 'def'} {name}'" in message


def test_the_check_covers_the_methods_that_a_view_overrides():
    """The check finds the methods itself, so this names the main ones."""
    for base in VIEWS:
        assert {
            "authorize",
            "create",
            "update",
            "delete",
            "count",
            "before_action_commit",
            "after_action_commit",
            "apply_list_params",
            "apply_filters",
            "get_loader_options",
            "where_id",
            "not_found",
            "snapshot",
            "to_single_response",
            "to_list_response",
            "write_action",
        } <= _method_kinds(base).keys()


def test_the_message_for_an_async_method_on_a_sync_view():
    with pytest.raises(RestlyConfigurationError) as caught:
        _view(fr.RestView, authorize=_coroutine)

    assert str(caught.value) == (
        "NoteView.authorize is 'async def', but a sync view calls it without "
        "await. Write 'def authorize', or use fr.AsyncRestView."
    )


@pytest.mark.parametrize("base", [fr.RestView, fr.AsyncRestView])
def test_the_message_for_a_method_that_no_view_awaits(base):
    """An async view would not help, so the message does not name it."""
    with pytest.raises(RestlyConfigurationError) as caught:
        _view(base, snapshot=_coroutine)

    assert str(caught.value) == (
        "NoteView.snapshot is 'async def', but Restly calls it without await, "
        "also on an async view. Write 'def snapshot'."
    )


def test_the_message_names_the_mixin():
    class SoftDeleteMixin:
        async def delete(self, obj):
            obj.deleted = True

    with pytest.raises(
        RestlyConfigurationError,
        match=r"NoteView\.delete \(from SoftDeleteMixin\) is 'async def'",
    ):

        class NoteView(SoftDeleteMixin, fr.RestView):
            pass


def test_not_found_may_have_either_kind_on_an_async_view():
    _view(fr.AsyncRestView, not_found=_plain)
    _view(fr.AsyncRestView, not_found=_coroutine)


def test_a_decorator_has_the_kind_of_the_method_that_it_wraps():
    """A plain wrapper returns the coroutine, and the async view awaits it."""

    def logged(method):
        @functools.wraps(method)
        def wrapper(*args: Any, **kwargs: Any) -> Any:
            return method(*args, **kwargs)

        return wrapper

    _view(fr.AsyncRestView, authorize=logged(_coroutine))
    _view(fr.RestView, authorize=logged(_plain))
    with pytest.raises(RestlyConfigurationError):
        _view(fr.RestView, authorize=logged(_coroutine))


def test_an_object_with_an_async_call_is_async():
    class Policy:
        async def __call__(self, *args: Any, **kwargs: Any) -> None:
            return None

    _view(fr.AsyncRestView, authorize=Policy())
    with pytest.raises(RestlyConfigurationError):
        _view(fr.RestView, authorize=Policy())


def test_a_partialmethod_has_the_kind_of_its_function():
    """Also on Python 3.11, where ``inspect`` does not look through one."""
    _view(fr.AsyncRestView, authorize=functools.partialmethod(_coroutine, "admin"))
    _view(fr.RestView, authorize=functools.partialmethod(_plain, "admin"))
    with pytest.raises(RestlyConfigurationError, match="Write 'async def authorize'"):
        _view(fr.AsyncRestView, authorize=functools.partialmethod(_plain, "admin"))
    with pytest.raises(RestlyConfigurationError, match="Write 'def authorize'"):
        _view(fr.RestView, authorize=functools.partialmethod(_coroutine, "admin"))


def test_routes_may_have_either_kind():
    class AsyncView(fr.AsyncRestView):
        def get_one_endpoint(self, id: int) -> Any:  # type: ignore[override]
            return None

    class SyncView(fr.RestView):
        async def get_one_endpoint(self, id: int) -> Any:  # type: ignore[override]
            return None

        @fr.get("/report")
        async def report(self) -> Any:
            return None

    assert inspect.iscoroutinefunction(SyncView.report)


# A mixin that comes after the view class in the bases


class EnvelopeMixin(fr.views.BaseRestView):
    def to_single_response(self, obj: Any) -> Any:
        return {"data": super().to_single_response(obj)}


def test_a_method_of_a_mixin_after_the_view_class_fails():
    """``RestView.to_single_response`` comes first, so Python never calls the
    method of the mixin. Up to 0.14 this method was only on ``BaseRestView``,
    and the mixin won."""
    with pytest.raises(RestlyConfigurationError) as caught:

        class NoteView(fr.RestView, EnvelopeMixin):
            pass

    assert str(caught.value) == (
        "NoteView.to_single_response: the method of EnvelopeMixin is never "
        "called, because EnvelopeMixin comes after RestView, which defines "
        "to_single_response too. Put EnvelopeMixin before the view class in "
        "the bases of NoteView."
    )


def test_a_method_of_a_mixin_before_the_view_class_is_used():
    class NoteView(EnvelopeMixin, fr.RestView):
        pass

    assert NoteView.to_single_response is EnvelopeMixin.to_single_response


@pytest.mark.parametrize("base", VIEWS)
def test_a_plain_mixin_after_the_view_class_fails(base):
    class SoftDeleteMixin:
        def delete(self, obj: Any) -> None:
            obj.deleted = True

    with pytest.raises(
        RestlyConfigurationError,
        match=r"NoteView\.delete: the method of SoftDeleteMixin is never called",
    ):
        _view_of(base, SoftDeleteMixin)


def test_a_route_of_a_mixin_after_the_view_class_fails():
    class ExportMixin:
        @fr.get("/")
        def get_many_endpoint(self) -> Any:
            return []

    with pytest.raises(
        RestlyConfigurationError,
        match=r"NoteView\.get_many_endpoint: the method of ExportMixin is never",
    ):
        _view_of(fr.RestView, ExportMixin)


def test_the_check_names_the_mixin_of_a_base_view():
    class AppView(fr.RestView):
        pass

    with pytest.raises(
        RestlyConfigurationError,
        match="EnvelopeMixin comes after RestView.*in the bases of NoteView",
    ):

        class NoteView(AppView, EnvelopeMixin):
            pass


@pytest.mark.parametrize("base", VIEWS)
def test_other_names_of_a_mixin_after_the_view_class_are_allowed(base):
    """A method that Restly does not have, a setting, and a private name."""

    class AuditMixin:
        audit_table = "audit"

        def audit(self) -> None:
            return None

        def _log(self) -> None:
            return None

    view = _view_of(base, AuditMixin)

    assert view.audit is AuditMixin.audit


def _view_of(*bases: type) -> type:
    return type("NoteView", bases, {})
