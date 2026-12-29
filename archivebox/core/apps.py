__package__ = "archivebox.core"

from django.apps import AppConfig
import os


class CoreConfig(AppConfig):
    name = "archivebox.core"
    label = "core"

    def ready(self):
        """Register the archivebox.core.admin_site as the main django admin site"""
        from django.utils.autoreload import DJANGO_AUTORELOAD_ENV
        from abx_plugins.plugins.base.django import register_webhooks
        from archivebox.api.webhook_events import EVENTS

        from django.contrib import admin
        from django.contrib.admin import sites
        from django.contrib.auth.models import update_last_login
        from django.contrib.auth.signals import user_logged_in
        from archivebox.core.admin_site import archivebox_admin

        # Register once at startup. Disconnecting around an individual login
        # would suppress last_login for other requests sharing this process.
        def record_login(sender, user, request=None, **kwargs):
            if not getattr(request, "migration_warning", ""):
                update_last_login(sender, user, request=request, **kwargs)

        user_logged_in.disconnect(dispatch_uid="update_last_login")
        user_logged_in.connect(record_login, dispatch_uid="update_last_login", weak=False)

        register_webhooks(
            self.get_model("Snapshot"),
            events={
                key: EVENTS[key]
                for key in (
                    "BEFORE_QUEUE",
                    "BEFORE_CAPTURE",
                    "CAPTURE_COMPLETED",
                    "TAGGED",
                    "UNTAGGED",
                    "FOLDER_ENTERED",
                    "FOLDER_LEFT",
                    "PERIODIC",
                )
            }
            | {key: {"legacy": True} for key in ("M2M_ADD", "M2M_REMOVE", "M2M_CLEAR")},
        )
        register_webhooks(
            self.get_model("ArchiveResult"),
            events={"CAPTURE_COMPLETED": EVENTS["CAPTURE_COMPLETED"]},
            status_events=dict.fromkeys(("succeeded", "failed", "skipped", "noresults"), "CAPTURE_COMPLETED"),
        )
        for model in ("Tag", "Folder"):
            register_webhooks(self.get_model(model))

        admin.site = sites.site = archivebox_admin
        from archivebox.base_models.models import ModelWithOutputDir

        ModelWithOutputDir.register_delete_signal()

        # SQLite ignores VARCHAR(n) limits but PostgreSQL enforces them; clamp
        # CharField values on save so writes behave the same on both backends.
        from django.db.models.signals import pre_save

        from archivebox.auth.forms import check_new_user
        from archivebox.misc.db import truncate_overlong_charfields

        pre_save.connect(check_new_user, sender="auth.User")
        pre_save.connect(truncate_overlong_charfields, dispatch_uid="archivebox_truncate_overlong_charfields")

        def _should_prepare_runtime() -> bool:
            if os.environ.get("ARCHIVEBOX_RUNSERVER") == "1":
                if os.environ.get("ARCHIVEBOX_AUTORELOAD") == "1":
                    return os.environ.get(DJANGO_AUTORELOAD_ENV) == "true"
                return True
            return False

        if _should_prepare_runtime():
            from archivebox.config import CONSTANTS
            from archivebox.machine.models import Process

            Process.current().mark_running(
                process_type=Process.TypeChoices.WORKER,
                worker_type="worker_runserver",
                pwd=str(CONSTANTS.DATA_DIR),
                url=os.environ.get("ARCHIVEBOX_RUNSERVER_BIND_URL") or "",
                timeout=CONSTANTS.MAX_HOOK_RUNTIME_SECONDS,
            )
