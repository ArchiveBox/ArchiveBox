"""Delete a user and its saved archive data from the maintenance worker."""

import sys
from uuid import UUID

from django.contrib.admin import AdminSite
from django.contrib.auth import get_user_model
from django.core.exceptions import ObjectDoesNotExist, PermissionDenied
from django.core.management.base import BaseCommand, CommandError
from django.db import connections, router, transaction
from django.db.models.deletion import Collector, ProtectedError
from django.http import HttpRequest
from django.utils import timezone

from archivebox.base_models.models import ModelWithOutputDir
from archivebox.config import CONSTANTS
from archivebox.core.models import Snapshot
from archivebox.crawls.models import Crawl
from archivebox.machine.models import Process
from archivebox.misc.archive_ownership import archive_path_owner
from archivebox.misc.db import sqlite_immediate_transaction_mode
from archivebox.workers.archive_jobs import DELETE_COMMAND, DELETE_WORKER_TYPE
from archivebox.workers.models import RETRY_AT_MAX


def delete_archive_user(user_id: int, actor_id: int, admin_site: AdminSite) -> None:
    users = get_user_model()
    using = router.db_for_write(users)
    if connections[using].in_atomic_block:
        raise CommandError("Account filesystem deletion must run outside a database transaction.")
    request = HttpRequest()
    request.user = users.objects.using(using).filter(pk=actor_id, is_active=True, is_staff=True).first()
    if request.user is None:
        raise PermissionDenied("The user who queued deletion is no longer an active administrator.")
    user = users.objects.using(using).filter(pk=user_id).first()
    if user is None:
        raise CommandError("The selected user no longer exists.")
    # Transferred captures still live under their creator’s storage prefix.
    # Refuse account cleanup before the worker unlinks any archived bytes.
    if Snapshot.objects.using(using).filter(crawl__created_by=user).exclude(organization=None, owner=None).exists():
        raise CommandError("Transfer the saved Snapshots back before deleting this account.")
    collector = Collector(using=using, origin=user)
    collector.collect([user])

    for model, instance in collector.instances_with_model():
        # Memberships can be removed. Data retained by the organization
        # still references its creator, including the archive storage prefix.
        if getattr(instance, "organization_id", None) and hasattr(model, "created_by_id"):
            raise CommandError(f"Transfer the organization's {model._meta.verbose_name_plural} before deleting this account.")
        if admin_site.is_registered(model) and not admin_site.get_model_admin(model).has_delete_permission(request, instance):
            raise PermissionDenied(f"Missing permission to delete {model._meta.verbose_name}.")

    paths = tuple(
        dict.fromkeys(
            path
            for _, instance in collector.instances_with_model()
            if isinstance(instance, ModelWithOutputDir)
            for path in instance.output_paths_for_delete()
        ),
    )
    for path in paths:
        owner = archive_path_owner(CONSTANTS.USERS_DIR, path)
        resolved_owner = archive_path_owner(CONSTANTS.USERS_DIR, path.parent.resolve() / path.name)
        if owner != resolved_owner or (owner is not None and owner != user.username):
            raise CommandError("Account archive output resolves outside the selected user's directory.")

    # Stop capture admission without enqueuing a second cleanup for these
    # Snapshots. The account Process already owns their physical deletion.
    now = timezone.now()
    with transaction.atomic(using=using):
        Crawl._base_manager.using(using).filter(created_by_id=user.pk, status__in=Crawl.RUNNABLE_STATES).update(
            status=Crawl.StatusChoices.PAUSED,
            retry_at=RETRY_AT_MAX,
            modified_at=now,
        )
        Snapshot._base_manager.using(using).filter(crawl__created_by_id=user.pk, retry_at__isnull=False).exclude(
            status=Snapshot.DELETING_STATE,
        ).update(retry_at=RETRY_AT_MAX, modified_at=now)
    writers = Process.objects.using(using).filter(
        archiveresult__snapshot__crawl__created_by_id=user.pk,
        status=Process.StatusChoices.RUNNING,
    )
    for writer in writers.paged_iterator(chunk_size=100):
        writer.kill_tree()
        if writer.is_running:
            raise OSError(f"Archive output writer is still running: {writer.pk}")
    ModelWithOutputDir.delete_output_paths(paths)
    user._output_files_deleted = True
    # The collector's signals read before its first SQL write. Reserve the
    # SQLite writer after filesystem work, never while waiting for storage.
    with sqlite_immediate_transaction_mode(using), transaction.atomic(using=using):
        # A new LogEntry for self-deletion would reference the very user
        # whose existing audit rows the collector has already collected.
        if actor_id != user_id:
            admin_site.get_model_admin(users).log_deletions(request, [user])
        collector.delete()


class Command(BaseCommand):
    help = __doc__

    def add_arguments(self, parser):
        parser.add_argument("user_id", type=int)
        parser.add_argument("actor_id", type=int)
        parser.add_argument("--process-id", type=UUID, required=True)

    def handle(self, *args, **options):
        from archivebox.core.admin_site import archivebox_admin

        process = Process.objects.get(pk=options["process_id"], worker_type=DELETE_WORKER_TYPE)
        args = [*DELETE_COMMAND, str(options["user_id"]), str(options["actor_id"])]
        if process.cmd not in (args, [sys.executable, "-m", "archivebox", *args, "--process-id", str(process.pk)]):
            raise CommandError("The Process does not belong to this account deletion.")
        code = 1
        try:
            delete_archive_user(options["user_id"], options["actor_id"], archivebox_admin)
            code = 0
        except (CommandError, ObjectDoesNotExist, PermissionDenied, ProtectedError, OSError, ValueError) as error:
            Process.objects.filter(pk=process.pk).update(stderr=str(error))
            raise CommandError(str(error)) from error
        finally:
            process.refresh_from_db()
            process.mark_exited(exit_code=code)
