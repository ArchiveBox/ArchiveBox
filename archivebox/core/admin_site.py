__package__ = "archivebox.core"

from django.contrib.auth.models import User
from typing import TYPE_CHECKING, Any, cast
from urllib.parse import urlsplit

from admin_data_views.admin import (
    admin_data_index_view as adv_admin_data_index_view,
)
from admin_data_views.admin import (
    get_admin_data_urls as adv_get_admin_data_urls,
)
from admin_data_views.admin import (
    get_app_list as adv_get_app_list,
)
from django.conf import settings
from django.contrib import admin
from django.contrib.auth import REDIRECT_FIELD_NAME, get_user_model, login as auth_login
from django.contrib.auth.decorators import login_not_required
from archivebox.auth.forms import ArchiveBoxUserCreationForm
from django.contrib.auth.views import LoginView
from django.db import connection, transaction
from django.http import HttpResponseRedirect
from django.template.response import TemplateResponse
from django.urls import URLPattern, reverse
from django.utils.decorators import method_decorator
from django.utils.functional import SimpleLazyObject
from django.utils.translation import gettext as _
from django.views.decorators.cache import never_cache

from archivebox.config import CONSTANTS, VERSION
from archivebox.core.context_processors import get_static_cache_key
from archivebox.core.permissions import superuser_required
from archivebox.core.routes_util import get_api_base_url, is_allowed_archivebox_redirect_url
from archivebox.misc.db import sqlite_immediate_transaction_mode

if TYPE_CHECKING:
    from collections.abc import Callable
    from admin_data_views.typing import AppDict
    from django.http import HttpRequest, HttpResponse
    from django.template.response import TemplateResponse
    from django.urls import URLResolver


class FirstAdminForm(ArchiveBoxUserCreationForm):
    class Meta(ArchiveBoxUserCreationForm.Meta):
        fields = ("username", "email")
        labels = {"email": _("Recovery email (optional)")}
        help_texts = {
            "email": _("Required for password reset emails. Without it, contact an admin or use the terminal to reset your password."),
        }


class ArchiveBoxLoginView(LoginView):
    def get_success_url(self):
        # Keep snapshot handoffs intact, but never send a member back into
        # the staff login loop after following an admin bookmark.
        target = super().get_success_url()
        path = urlsplit(target).path
        if not cast(User, self.request.user).is_staff and path.startswith("/admin/") and not path.startswith("/admin/core/snapshot/auth/"):
            return "/public/"
        return target

    def get_redirect_url(self, request: "HttpRequest | None" = None) -> str:
        request = request or self.request
        redirect_to = request.POST.get(
            self.redirect_field_name,
            request.GET.get(self.redirect_field_name),
        )
        if redirect_to and is_allowed_archivebox_redirect_url(redirect_to, request=request):
            return redirect_to
        return ""


class ArchiveBoxAdmin(admin.AdminSite):
    site_header = "ArchiveBox"
    index_title = "Admin Views"
    site_title = "Admin"
    namespace = "admin"

    def register(self, model_or_iterable, admin_class=None, **options):
        from archivebox.search.admin import ModelSearchAdminMixin, SearchResultsAdminMixin
        from archivebox.core.admin_permissions import ScopedAdminMixin, SuperuserAdminMixin

        # Django model permissions alone allow every row. New registrations,
        # including third-party admins, must opt into delegated collection access.
        admin_class = admin_class or admin.ModelAdmin
        # Snapshot search already compiles the full operator language and
        # streams provider results. Other lists use the shared ORM compiler.
        mixins = []
        if not issubclass(admin_class, (ModelSearchAdminMixin, SearchResultsAdminMixin)):
            mixins.append(ModelSearchAdminMixin)
        if not options.pop("scoped", False) and not issubclass(admin_class, (ScopedAdminMixin, SuperuserAdminMixin)):
            mixins.append(SuperuserAdminMixin)
        if mixins:
            admin_class = type(admin_class.__name__, (*mixins, admin_class), {"__module__": admin_class.__module__})
        return super().register(model_or_iterable, admin_class, **options)

    def each_context(self, request: "HttpRequest") -> dict[str, Any]:
        context = super().each_context(request)
        context["VERSION"] = VERSION
        context["STATIC_CACHE_KEY"] = get_static_cache_key()
        return context

    @staticmethod
    def _format_object_count(count: int) -> tuple[int, str, str]:
        if count >= 1_000_000_000:
            count_label = f"{count / 1_000_000_000:.1f}B"
        elif count >= 1_000_000:
            count_label = f"{count / 1_000_000:.1f}M"
        elif count >= 1_000:
            count_label = f"{count / 1_000:.1f}K"
        else:
            count_label = f"{count:,}"
        count_label = count_label.replace(".0", "")
        return count, count_label, f"Object count: {count:,}"

    def _set_model_object_count(
        self,
        models_by_table: dict[str, list[dict[str, Any]]],
        table: str,
        count: int,
        title: str | None = None,
    ) -> None:
        models = models_by_table.get(table)
        if not models:
            return
        count, count_label, count_title = self._format_object_count(count)
        if title:
            count_title = title
        for model in models:
            model["object_count"] = count
            model["object_count_label"] = count_label
            model["object_count_title"] = count_title

    def get_app_list(self, request: "HttpRequest", app_label: str | None = None) -> list["AppDict"]:
        # admin-data-views adds Environment to every staff menu regardless of
        # model permissions. Keep Django's normal model list for library staff.
        if not cast(User, request.user).is_superuser:
            return super().get_app_list(request, app_label)
        if app_label is None:
            return adv_get_app_list(self, request)
        return adv_get_app_list(self, request, app_label)

    def admin_data_index_view(self, request: "HttpRequest", **kwargs: Any) -> "TemplateResponse":
        return adv_admin_data_index_view(self, request, **kwargs)

    @method_decorator(never_cache)
    @login_not_required
    def login(self, request: "HttpRequest", extra_context: dict[str, Any] | None = None) -> "HttpResponse":
        if request.method == "GET" and self.has_permission(request):
            return HttpResponseRedirect(reverse("admin:index", current_app=self.name))

        from django.contrib.auth.forms import AuthenticationForm

        User = get_user_model()
        first_admin_setup = not User.objects.filter(is_superuser=True).exclude(username="system").exists()
        if settings.ALLAUTH_ENABLED and not first_admin_setup:
            from allauth.account.decorators import secure_admin_login

            # Keep bootstrap available, then use allauth's login policy for
            # password and provider login alike (verification, rate limits).
            login_view = cast("Callable[..., HttpResponse]", secure_admin_login(super().login))
            return login_view(request, extra_context=extra_context)
        context = {
            **self.each_context(request),
            "title": _("Set up ArchiveBox") if first_admin_setup else _("Log in"),
            "subtitle": None,
            "app_path": request.get_full_path(),
            "username": request.user.get_username(),
            "first_admin_setup": first_admin_setup,
        }
        if REDIRECT_FIELD_NAME not in request.GET and REDIRECT_FIELD_NAME not in request.POST:
            context[REDIRECT_FIELD_NAME] = reverse("admin:index", current_app=self.name)
        context.update(extra_context or {})

        index_path = reverse("admin:index", current_app=self.name)
        request.current_app = self.name
        if first_admin_setup:
            # Initial account creation shares the login URL but changes the collection.
            if request.method == "POST" and getattr(request, "migration_warning", ""):
                from archivebox.core.middleware import MigrationMiddleware

                return MigrationMiddleware.unavailable(request)
            form = FirstAdminForm(request.POST or None)
            if request.method == "POST" and form.is_valid():
                # Hash the password before taking the write lock. SQLite ignores
                # select_for_update(), so reserve its writer before the recheck
                # to prevent a concurrent startup write invalidating our read.
                user = form.save(commit=False)
                with sqlite_immediate_transaction_mode("default"), transaction.atomic():
                    # Fresh collections contain the system superuser, which also
                    # provides a row lock while the first real admin is created.
                    list(User.objects.select_for_update().filter(is_superuser=True).values_list("pk", flat=True))
                    if User.objects.filter(is_superuser=True).exclude(username="system").exists():
                        form.add_error(None, _("An admin account was already created. Log in instead."))
                    else:
                        user.is_staff = True
                        user.is_superuser = True
                        user.save()
                        backend = (
                            "allauth.account.auth_backends.AuthenticationBackend"
                            if settings.ALLAUTH_ENABLED
                            else "django.contrib.auth.backends.ModelBackend"
                        )
                        auth_login(request, user, backend=backend)
                        return HttpResponseRedirect(index_path)

            context["form"] = form
            return TemplateResponse(
                request,
                self.login_template or "admin/login.html",
                context,
            )

        return cast(
            "HttpResponse",
            ArchiveBoxLoginView.as_view(
                extra_context=context,
                authentication_form=self.login_form or AuthenticationForm,
                template_name=self.login_template or "admin/login.html",
                next_page=index_path,
            )(request),
        )

    def index(self, request: "HttpRequest", extra_context: dict[str, Any] | None = None) -> "TemplateResponse":
        response = super().index(request, extra_context)
        assert response.context_data is not None
        # Planner statistics count every owner's records. Avoid per-model
        # COUNT scans just to display badges on a member's dashboard.
        if not cast(User, request.user).is_superuser:
            return response

        # The API may use a separate origin. Use the versioned entry point
        # without loading the full Ninja schema just to render the dashboard.
        response.context_data["api_url"] = f"{get_api_base_url(request=request)}/api/v1/"

        models_by_table: dict[str, list[dict[str, Any]]] = {}
        for app in response.context_data.get("app_list", []):
            for model in app.get("models", []):
                if model.get("name") == "Logs":
                    count, label, _ = self._format_object_count(sum(path.is_file() for path in CONSTANTS.LOGS_DIR.glob("*.log")))
                    model.update(object_count=count, object_count_label=label, object_count_title=f"Log files: {count:,}")
                model_class = model.get("model")
                if not model_class or not model.get("perms", {}).get("view"):
                    continue
                models_by_table.setdefault(model_class._meta.db_table, []).append(model)

        if not models_by_table:
            return response

        from django_migration_live_progress.progress import approximate_row_counts

        for table, count in approximate_row_counts(connection).items():
            if table not in models_by_table:
                continue
            self._set_model_object_count(
                models_by_table,
                table,
                count,
                title=f"Approximate count from database stats: {count:,}",
            )
        # A missing planner estimate is normal on fresh collections. Never
        # synchronously count every un-analyzed table for dashboard badges.
        return response

    def get_admin_data_urls(self) -> list["URLResolver | URLPattern"]:
        # Environment views show machine-wide state. Protect the whole group,
        # including the index and downloads, before any view builds its data.
        urls = adv_get_admin_data_urls(self)
        for pattern in urls:
            if isinstance(pattern, URLPattern):
                pattern.callback = superuser_required(pattern.callback)
        return urls

    def get_urls(self) -> list["URLResolver | URLPattern"]:
        return self.get_admin_data_urls() + super().get_urls()


archivebox_admin = ArchiveBoxAdmin()
# Instantiate before system checks iterate Django's weak set of admin sites.
# Decorator imports still need a default site separate from our registrations.
_default_admin_site = admin.AdminSite()
# Note: delete_selected is enabled per-model via actions = ['delete_selected'] in each ModelAdmin
# TODO: https://stackoverflow.com/questions/40760880/add-custom-button-to-django-admin-panel


############### Admin Data View sections are defined in settings.ADMIN_DATA_VIEWS #########


def register_admin_site():
    """Register admin models when the registry is first used."""
    from django.contrib.admin import sites
    from archivebox.plugins.discovery import plugin_modules

    admin_site = archivebox_admin
    registry = admin_site._registry
    admin_site._registry = {}
    # Built-in and allauth admin modules use registration decorators at import
    # time. Give them the same disposable default site that autodiscovery used
    # before; otherwise they recursively evaluate this lazy site or preempt
    # ArchiveBox's custom UserAdmin. Always restore the shared site.
    try:
        admin.site = sites.site = _default_admin_site
        try:
            _register_admin_models(admin_site)
        finally:
            admin.site = sites.site = archivebox_admin
        # SimpleAdminConfig leaves discovery to us. Import plugin admin.py
        # only after @admin.register will target the collection's real site.
        plugin_modules("admin")
    except Exception:
        admin_site._registry = registry
        raise
    return admin_site


def _register_admin_models(admin_site):

    # Register admin views for each app
    # (Previously handled by ABX plugin system, now called directly)
    from archivebox.api.admin import register_admin as register_api_admin
    from archivebox.core.admin import register_admin as register_core_admin
    from archivebox.crawls.admin import register_admin as register_crawls_admin
    from archivebox.machine.admin import register_admin as register_machine_admin
    from archivebox.personas.admin import register_admin as register_personas_admin
    from archivebox.workers.admin import register_admin as register_workers_admin

    register_core_admin(admin_site)
    register_crawls_admin(admin_site)
    register_api_admin(admin_site)
    register_machine_admin(admin_site)
    register_personas_admin(admin_site)
    register_workers_admin(admin_site)

    if settings.ALLAUTH_ENABLED:
        from allauth.account.admin import EmailAddressAdmin
        from allauth.account.models import EmailAddress
        from allauth.socialaccount.admin import SocialAccountAdmin, SocialAppAdmin, SocialTokenAdmin
        from allauth.socialaccount.models import SocialAccount, SocialApp, SocialToken

        # Django autodiscovery registered these on the site we just replaced.
        for model, model_admin in (
            (EmailAddress, EmailAddressAdmin),
            (SocialAccount, SocialAccountAdmin),
            (SocialApp, SocialAppAdmin),
            (SocialToken, SocialTokenAdmin),
        ):
            if not admin_site.is_registered(model):
                admin_site.register(model, model_admin)


# Keep the concrete site in Django's all_sites set from startup. Its normal
# system check touches _registry and loads every model admin before validation,
# while non-HTTP processes never pay for those UI imports.
setattr(archivebox_admin, "_registry", SimpleLazyObject(lambda: register_admin_site()._registry))
