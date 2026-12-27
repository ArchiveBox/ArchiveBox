from functools import partial
from inspect import getclosurevars, isfunction
from pathlib import Path
from secrets import token_hex

from asgiref.sync import sync_to_async
from django.conf import settings
from django.core.handlers.asgi import ASGIRequest
from django.http import StreamingHttpResponse
from django.middleware.csrf import CsrfViewMiddleware
from django.template.response import TemplateResponse

from archivebox.config import CONSTANTS
from archivebox.plugins.discovery import BUILTIN_PLUGINS_DIR, get_plugin_catalog

_TEMPLATES = CONSTANTS.PACKAGE_DIR / "templates"
# Short single-line results need more rows to cover a desktop viewport.
FIRST_SNAPSHOT_ROWS = 18
_SNAPSHOT_LIST = "admin/core/snapshot/change_list.html"
_PUBLIC_INDEX = "public_index.html"
_STREAM_TEMPLATES = {
    _SNAPSHOT_LIST: _SNAPSHOT_LIST,
    _PUBLIC_INDEX: "core/public_index.html",
    "add.html": "core/add.html",
    "admin/machine/machine/change_form.html": "admin/machine/machine/change_form.html",
    "admin/personas/persona/change_form.html": "admin/personas/persona/change_form.html",
}
_SENTRY_REQUEST_MIDDLEWARE = "abx_plugins.plugins.sentry.middleware.RequestAttributesMiddleware"


def _csrf_callback(callback, request):
    if not isfunction(callback) or callback.__module__ != "django.utils.decorators":
        return False
    values = getclosurevars(callback).nonlocals
    return type(values.get("middleware")) is CsrfViewMiddleware and values.get("request") is request


def render_settings_grid(context, form):
    template = context.template.engine.get_template("plugins/plugin_config_grid.html")
    if prepare := context.get("prepare_add_plugin_groups"):
        if defer := context.get("defer_settings_grid"):
            values = context.flatten()
            values.pop("defer_settings_grid", None)
            values.pop("prepare_add_plugin_groups", None)
            render_context = context.new(values)

            def render_add_grid():
                prepare()
                with render_context.push(plugin_groups=form.plugin_groups):
                    return template.render(render_context)

            return defer(render_add_grid)
        prepare()
    # Resolve settings and binary links before sending headers. The deferred
    # callback only renders the built-in settings grid from this request's data.
    with context.push(plugin_groups=form.plugin_groups):
        if defer := context.get("defer_settings_grid"):
            values = context.flatten()
            values.pop("defer_settings_grid", None)
            return defer(partial(template.render, context.new(values)))
        return template.render(context)


def stream_ui_response(request, response):
    streamed = _stream_ui_response(request, response)
    if (context := getattr(response, "context_data", None)) and "defer_settings_grid" not in context:
        # The ordinary render must see the same populated form even when an
        # existing streaming guard rejects this response.
        if prepare := context.pop("prepare_add_plugin_groups", None):
            prepare()
    return streamed


def _stream_ui_response(request, response):
    if (
        not isinstance(request, ASGIRequest)
        or request.method != "GET"
        or request.headers.get("Range")
        or type(response) is not TemplateResponse
        or response.status_code != 200
        or response.is_rendered
        # The opt-in admin timing wraps render() to measure the complete page.
        or "render" in vars(response)
        or settings.DEBUG
        or settings.CUSTOM_TEMPLATES_ENABLED
    ):
        return response

    name = response.template_name
    # ListView appends a model template fallback. Search fragments have their
    # own first choice and must still render as complete fragments.
    if isinstance(name, (tuple, list)) and name and (len(name) == 1 or name[0] == _PUBLIC_INDEX):
        name = name[0]
    if not isinstance(name, str) or name not in _STREAM_TEMPLATES:
        return response
    context = response.context_data or {}
    form = context.get("form") if name == "add.html" else getattr(context.get("adminform"), "form", None)
    defer_key = "defer_settings_grid"
    if name == _PUBLIC_INDEX:
        # Only defer rows already hydrated by PublicIndexView before headers.
        rows = context.get("object_list")
        if request.GET.get("q") or context.get("search_fragment") or not isinstance(rows, list) or len(rows) < 2 * FIRST_SNAPSHOT_ROWS:
            return response
        defer_key = "defer_snapshot_rows"
    elif name == _SNAPSHOT_LIST:
        cl = context.get("cl")
        viewer = getattr(cl, "defer_viewer", False)
        if (
            not cl
            or (not viewer and cl.query and not (cl.snapshot_view_plugin and cl.snapshot_cached_rows is not None))
            or context.get("search_fragment")
            or cl.formset
            or context.get("embedded_changelist")
            or "tags_inline" not in cl.list_display
            or (not viewer and not 2 * FIRST_SNAPSHOT_ROWS <= len(cl.result_list) <= cl.list_max_show_all)
        ):
            return response
        defer_key = "defer_viewer_form" if viewer else "defer_snapshot_rows"
    elif form is None or form.is_bound or (name == "add.html" and not context.get("can_override_crawl_config")):
        return response

    # Admin's native csrf_protect callback only sets headers and cookies. It
    # can run on the shell, but other callbacks may need the complete HTML.
    callbacks = list(getattr(response, "_post_render_callbacks"))
    if not all(_csrf_callback(callback, request) for callback in callbacks):
        return response

    # A custom template, plugin or middleware may set cookies or transform HTML
    # during rendering. Keep those on the ordinary render-before-headers path.
    # The bundled Sentry app appends middleware that only records request
    # attributes and never reads or modifies the response body.
    middleware = tuple(settings.MIDDLEWARE)
    if middleware[-1:] == (_SENTRY_REQUEST_MIDDLEWARE,):
        middleware = middleware[:-1]
    if middleware not in settings.BUILTIN_MIDDLEWARE_CHAINS:
        return response
    if tuple(settings.INSTALLED_APPS) != settings.BUILTIN_INSTALLED_APPS:
        return response
    if len(settings.TEMPLATES) != 1 or set(settings.TEMPLATES[0].get("OPTIONS", ())) - {"context_processors"}:
        return response
    if any(
        Path(directory) not in {_TEMPLATES, _TEMPLATES / "core", _TEMPLATES / "admin"}
        for directory in settings.TEMPLATES[0].get("DIRS", ())
    ):
        return response
    if any(plugin.path.parent != BUILTIN_PLUGINS_DIR for plugin in get_plugin_catalog().values()):
        return response
    if (
        response.context_data is None
        or Path(getattr(response.resolve_template(name), "origin").name) != _TEMPLATES / _STREAM_TEMPLATES[name]
    ):
        return response

    marker = f"archivebox-render-{token_hex(16)}"
    renderers = []

    def defer(renderer):
        renderers.append(renderer)
        return marker

    # Template conditions may check whether a deferred block is available.
    # Only the corresponding template tag should invoke its renderer.
    setattr(defer, "do_not_call_in_templates", True)

    def after_render(rendered):
        rendered.context_data.pop(defer_key, None)
        if not renderers:
            return rendered
        boundary = marker.encode(rendered.charset)
        # Outer middleware can register a callback after this one. Give it a
        # complete buffered document, just as if the remaining content had rendered inline.
        if len(renderers) != 1 or rendered.content.count(boundary) != 1:
            rendered.content = rendered.rendered_content
            return rendered

        prefix, _, suffix = rendered.content.partition(boundary)
        render_remaining = renderers.pop()
        charset = rendered.charset
        if rendered._post_render_callbacks != [*callbacks, after_render]:
            # Complete the already-rendered document in place. Re-rendering its
            # prefix could discard per-request icon definitions emitted there.
            rendered.content = prefix + render_remaining().encode(charset) + suffix
            return rendered

        async def body():
            yield prefix
            remaining = (await sync_to_async(render_remaining, thread_sensitive=True)()).encode(charset)
            # Compression now runs off the event loop. Splitting this already
            # buffered HTML would add a thread handoff and gzip flush per 64 KB,
            # amplifying GIL contention under concurrent renders. ASGIHandler
            # still bounds network writes after compression (or without gzip).
            yield remaining
            yield suffix

        streamed = StreamingHttpResponse(
            body(),
            status=rendered.status_code,
            reason=rendered.reason_phrase,
            charset=rendered.charset,
            headers=rendered.headers,
        )
        streamed.headers.pop("Content-Length", None)
        if defer_key == "defer_viewer_form":
            # A reverse proxy must forward the toolbar while the query runs.
            streamed["X-Accel-Buffering"] = "no"
        streamed.cookies = rendered.cookies
        setattr(streamed, "context_data", rendered.context_data)
        getattr(streamed, "_resource_closers").extend(rendered._resource_closers)
        if defer_key == "defer_settings_grid":
            # A browser can submit once the streamed form finishes. Finish
            # cleanup first when the form occupies the only ordinary slot.
            setattr(streamed, "_archivebox_defer_stream_end", True)
        return streamed

    response.context_data[defer_key] = defer
    response.add_post_render_callback(after_render)
    return response
