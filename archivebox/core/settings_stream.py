from functools import partial
from pathlib import Path
import django_template_streaming

from django.conf import settings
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
    if type(response) is not TemplateResponse or settings.CUSTOM_TEMPLATES_ENABLED:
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

    def on_stream(streamed):
        if defer_key == "defer_viewer_form":
            # A reverse proxy must forward the toolbar while the query runs.
            streamed["X-Accel-Buffering"] = "no"
        if defer_key == "defer_settings_grid":
            # A browser can submit once the streamed form finishes. Finish
            # cleanup first when the form occupies the only ordinary slot.
            setattr(streamed, "_archivebox_defer_stream_end", True)

    return django_template_streaming.stream_ui_response(request, response, defer_key=defer_key, on_stream=on_stream)
