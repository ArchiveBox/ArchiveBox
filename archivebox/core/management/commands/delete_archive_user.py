"""Delete a user and its saved archive data from the maintenance worker."""

from django.db.models import Exists, OuterRef, QuerySet, Model, Q
from typing import cast, TYPE_CHECKING
import stat
import sys
from contextlib import suppress
from datetime import datetime, timedelta
from time import monotonic
from uuid import UUID

from django.contrib.admin import AdminSite
from django.contrib.auth import get_user_model
from django.contrib.auth.models import User
from django.core.cache import caches
from django.core.exceptions import ObjectDoesNotExist, PermissionDenied
from django.core.management.base import BaseCommand, CommandError
from django.db import DatabaseError, connections, router, transaction
from django.db.models.deletion import Collector, ProtectedError
from django.http import HttpRequest
from django.utils import timezone

from archivebox.base_models.models import ModelWithOutputDir
from archivebox.config import CONSTANTS
from archivebox.core.models import Folder, Snapshot, SnapshotQuerySet, Tag
from archivebox.core.permissions import personal_snapshots
from archivebox.crawls.locks import crawl_lifecycle_lock
from archivebox.crawls.models import Crawl, CrawlSchedule
from archivebox.importers.models import ImporterSource
from archivebox.importers.service import ACTIVE_STATUSES, delete_source, pause
from archivebox.machine.models import Process
from archivebox.misc.archive_ownership import archive_path_owner
from archivebox.misc.db import sqlite_immediate_transaction_mode
from archivebox.personas.models import Persona
from archivebox.storage.cleanup import DELETED_AT, deletion_marker, read_deletion_marker, write_deletion_marker
from archivebox.workers.filesystem_background_jobs import (
    DELETE_COMMAND,
    DELETE_WORKER_TYPE,
    TRANSFER_WORKER_TYPE,
    enqueue_crawl_owner_transfer,
    filesystem_background_jobs,
    job_queue,
    pending_account_deletion,
)
from archivebox.workers.models import RETRY_AT_MAX


if TYPE_CHECKING:
    from django.utils.datastructures import _IndexableCollection


def delete_empty_folders(user):
    # Membership is only final after transferred snapshots have moved and
    # the deletion queue has drained. Never delete someone else's folder.
    owned = Folder.objects.filter(Q(owner=user) | Q(owner=None, created_by=user))
    if not owned.exists():
        return
    # An indexed membership probe per folder avoids walking the entire
    # snapshot table. A child with another owner moves to the root unless
    # that would collide with an existing folder of the same name.
    folders = list(Folder.objects.annotate(occupied=Exists(Snapshot.objects.filter(folder_id=OuterRef("pk")))))
    parents = {folder.pk: folder.parent_id for folder in folders}
    retained = {folder.pk for folder in folders if getattr(folder, "occupied")}
    root_names = {folder.name for folder in folders if folder.parent_id is None}
    for folder in folders:
        if (folder.owner_id or folder.created_by_id) != user.pk:
            if folder.parent_id and folder.name in root_names:
                retained.add(folder.parent_id)
            root_names.add(folder.name)
            continue
        if folder.is_smart and not folder.is_container and Snapshot.objects.in_folder(folder.pk, folders=folders).exists():
            retained.add(folder.pk)
    # A parent containing a surviving subtree is not empty.
    pending = list(retained)
    while pending:
        parent = parents.get(pending.pop())
        if parent and parent not in retained:
            retained.add(parent)
            pending.append(parent)
    owned.exclude(pk__in=retained).delete()
    Folder.objects.filter(owner=user).update(owner=None)


def delete_archive_user(
    user_id: int,
    actor_id: int | None,
    admin_site: AdminSite,
    *,
    process: Process,
    resume: bool,
    deleted_at: datetime | None,
) -> datetime | None:
    """Return the next eligible time while there is still filesystem work."""
    retry_at = timezone.now() + timedelta(seconds=10)
    users = cast(type[User], get_user_model())
    using = router.db_for_write(users)
    if connections[using].in_atomic_block:
        raise CommandError("Account filesystem deletion must run outside a database transaction.")
    request = HttpRequest()
    actor = None
    if deleted_at is None:
        actor = users.objects.using(using).filter(pk=actor_id, is_staff=True).first()
        if actor is None or (not actor.is_active and not (resume and actor_id == user_id)):
            raise PermissionDenied("The user who queued deletion is no longer an active administrator.")
        request.user = actor
        request.method = "POST"
        request.path = f"/admin/auth/user/{user_id}/delete/"
    user = users.objects.using(using).filter(pk=user_id).first()
    if user is None:
        if deleted_at is not None:
            return None
        raise CommandError("The selected user no longer exists.")

    # Only the first request owns the child storage jobs. A duplicate
    # must never finalize an account while that queue is still draining.
    if pending_account_deletion(user_id, using) != process.pk:
        raise CommandError("Account deletion is already queued.")

    def collect(*, preflight=False):
        collector = Collector(using=using, origin=user)
        try:
            collector.collect(cast("_IndexableCollection[Model | None]", [user]))
        except ProtectedError as error:
            # These references are handled explicitly before the final cascade.
            # Still check staff permissions against every protected object.
            if not preflight:
                raise
            for instance in error.protected_objects:
                if not isinstance(instance, (Folder, Snapshot, ImporterSource)):
                    raise
                model = type(instance)
                if admin_site.is_registered(model) and not admin_site.get_model_admin(model).has_delete_permission(request, instance):
                    raise PermissionDenied(f"Missing permission to delete {model._meta.verbose_name}.")
        for model, instance in collector.instances_with_model():
            if actor and admin_site.is_registered(model) and not admin_site.get_model_admin(model).has_delete_permission(request, instance):
                raise PermissionDenied(f"Missing permission to delete {model._meta.verbose_name}.")
        return collector

    snapshots = cast(SnapshotQuerySet, Snapshot.objects.using(using).filter(personal_snapshots(user)))
    crawls = Crawl.objects.using(using).filter(created_by_id=user_id)
    personas = Persona.objects.using(using).filter(created_by_id=user_id)
    if resume and user.is_active:
        raise CommandError("The account has been reactivated.")
    if actor and resume and actor_id == user_id:
        # Django denies all permissions on an inactive account. The first
        # pass authorized this self-deletion before disabling login. Only
        # the request-local actor needs its permissions for the final check.
        actor.is_active = True
    if actor and not actor.is_superuser:
        # Staff can have per-object permissions. Check the whole cascade
        # before the first destructive operation, including related records.
        collect(preflight=True)
    directory = CONSTANTS.USERS_DIR / user.get_username()
    if directory.parent != CONSTANTS.USERS_DIR or archive_path_owner(CONSTANTS.USERS_DIR, directory) != user.username:
        raise CommandError("Invalid account archive directory.")

    if deleted_at is not None:
        from archivebox.core.rescan import MARKER_RETENTION
        from archivebox.storage.backends import archive_storage

        # A queued scan may outlive a mount, a rename, or the file itself.
        # Confirm the exact request before disabling login. Never publish
        # another account deletion or assign it to a local administrator.
        remote = archive_storage().remote
        try:
            if remote is None and (directory.is_symlink() or not stat.S_ISREG((directory / DELETED_AT).lstat().st_mode)):
                raise CommandError("Invalid account archive directory.")
            result = read_deletion_marker(directory, remote, limit=4096)
        except FileNotFoundError:
            result = None
        if not resume and (not result or result[0] != deleted_at or deleted_at + timedelta(seconds=MARKER_RETENTION) <= timezone.now()):
            return None
        # Once started, finish outstanding work even if another node has
        # collected the expired file. Never advance the original timestamp.
        text = result[1] if result and result[0] == deleted_at else deleted_at.isoformat() + "\n"
    else:
        text = deletion_marker(process.created_at, request)

    # Honor transfers requested before this deletion, including whole
    # crawls. Their source paths must remain available to the transfer job.
    if (
        Process.objects.filesystem_background_jobs([TRANSFER_WORKER_TYPE], statuses=("queued", "running"), all_machines=True)
        .filter(Q(cmd__3=str(user_id)) | Q(cmd__6=str(user_id)))
        .exists()
    ):
        return retry_at
    # A collection may already have owner overrides from before these
    # changes queued transfers. Use the same worker to finish those moves.
    outgoing = Snapshot.objects.filter(crawl__created_by=user, owner__isnull=False).exclude(owner=user)
    pending = list(outgoing.exclude(status=Snapshot.DELETING_STATE).select_related("crawl")[:100])
    if pending:
        # A destination conflict must preserve both copies. Do not repeat
        # the same failed move on every pass through the deletion queue.
        failed = (
            Process.objects.filesystem_background_jobs([TRANSFER_WORKER_TYPE], statuses=("exited",), all_machines=True)
            .filter(created_at__gte=process.created_at)
            .exclude(exit_code=0)
            .filter(Q(cmd__3=str(user_id)) | Q(cmd__6=str(user_id)))
            .values_list("stderr", flat=True)
            .first()
        )
        if failed is not None:
            raise CommandError(f"Ownership transfer failed: {failed}")
        for snapshot in pending:
            enqueue_crawl_owner_transfer(snapshot.crawl, snapshot.owner_id, snapshot_id=snapshot.pk)
        return retry_at
    # Leave the original username available for path resolution until the
    # normal deletion queues have removed the account's files.
    with transaction.atomic(using=using):
        users.objects.filter(pk=user_id, is_active=True).update(is_active=False)
        CrawlSchedule.objects.filter(created_by_id=user_id, is_enabled=True).update(is_enabled=False)
        crawls.filter(status__in=Crawl.RUNNABLE_STATES).update(
            status=Crawl.StatusChoices.PAUSED,
            retry_at=RETRY_AT_MAX,
            modified_at=timezone.now(),
        )
    if deleted_at is None:
        write_deletion_marker(directory, text)
    # A scheduled import can add a new crawl after the snapshots drain.
    # Its existing pause operation also cancels a running browser session.
    sources = ImporterSource.objects.filter(Q(created_by=user) | Q(persona__in=personas))
    for source in sources:
        pause(source)
    if sources.filter(runs__status__in=ACTIVE_STATUSES).exists():
        return retry_at
    for source in sources:
        if source.created_by_id == user_id:
            delete_source(source)
        else:
            # A different user's importer must not silently resume using
            # the default profile once its selected credentials disappear.
            ImporterSource.objects.filter(pk=source.pk, persona__in=personas).update(persona=None)
    # Count only the records the worker removes directly. The final user
    # counts once, after all storage jobs finish. Never count files or
    # re-count the archive on each admin poll.
    with suppress(OSError, DatabaseError):
        if not resume or not caches["progress"].get(f"filesystem-background-job:{process.pk}"):
            total = snapshots.count() + crawls.count() + personas.count() + 1
            job_queue.report(process.pk, dict(done=0, total=total), detail=user.get_username())
    if snapshots.exists():
        # The runner drains new snapshot requests before the next account
        # job. Yield until then, backing off only if work is still blocked.
        if snapshots.request_delete(bulk=True, marker_text=text):
            return timezone.now()
        return retry_at

    # The snapshot runner holds crawl claims while it removes files. Never
    # remove a crawl out from under a capture, transfer, or pending retry.
    done = 0
    report_at = monotonic() + 1
    for crawl in crawls.select_related("created_by").order_by("pk").paged_iterator(chunk_size=100):
        with crawl_lifecycle_lock(str(crawl.pk), blocking=False) as claimed:
            if not claimed or not crawls.filter(pk=crawl.pk).exists() or crawl.snapshot_set.exists():
                job_queue.advance(process.pk, done)
                return retry_at
            paths = crawl.output_paths_for_delete()
            if any(archive_path_owner(CONSTANTS.USERS_DIR, path) != user.username for path in paths):
                raise CommandError("Account archive output resolves outside the selected user's directory.")
            crawl.delete_output_paths(paths)
            crawl._output_files_deleted = True
            crawl.delete(using=using)
            done += 1
            if monotonic() >= report_at:
                job_queue.advance(process.pk, done)
                done = 0
                report_at = monotonic() + 1
    # Persona pre_delete queues the profile by UUID before the row disappears.
    for persona in personas:
        persona.delete(using=using)
        done += 1
    job_queue.advance(process.pk, done)
    if (
        process.children.filter(worker_type__in=["storage-delete", "persona-delete-local"])
        .exclude(status=Process.StatusChoices.EXITED, exit_code=0)
        .exists()
    ):
        return retry_at

    delete_empty_folders(user)
    # Collect afresh. A stale collector can repeat a completed cleanup, or
    # cascade through new files attached while the account was draining.
    with sqlite_immediate_transaction_mode(using), transaction.atomic(using=using):
        user = users.objects.select_for_update().get(pk=user_id)
        # Tags are globally unique. Keep the existing id and every surviving
        # membership, and let the normal cascade discard only unused tags.
        Tag._base_manager.filter(created_by=user, snapshottag__isnull=False).update(created_by=None)
        collector = collect()
        if user.is_active or any(isinstance(obj, (ModelWithOutputDir, Persona)) for _, obj in collector.instances_with_model()):
            return retry_at
        if actor and actor_id != user_id:
            admin_site.get_model_admin(users).log_deletions(request, cast(QuerySet, [user]))
        collector.delete()
    return None


class Command(BaseCommand):
    help = __doc__ or ""

    def add_arguments(self, parser):
        parser.add_argument("user_id", type=int)
        parser.add_argument("actor_id", type=int, nargs="?")
        parser.add_argument("--deleted-at", type=datetime.fromisoformat)
        parser.add_argument("--resume", action="store_true")
        parser.add_argument("--process-id", type=UUID, required=True)

    def handle(self, *args, **options):
        from archivebox.core.admin_site import archivebox_admin

        process = Process.objects.filesystem_background_jobs([DELETE_WORKER_TYPE]).get(pk=options["process_id"])
        deleted_at = options["deleted_at"]
        if (options["actor_id"] is None) == (deleted_at is None) or (deleted_at and not timezone.is_aware(deleted_at)):
            raise CommandError("Invalid account deletion request.")
        source = f"--deleted-at={deleted_at.isoformat()}" if deleted_at else str(options["actor_id"])
        args = [*DELETE_COMMAND, str(options["user_id"]), source]
        resume = "--resume" in process.cmd
        command = [*args, "--resume"] if resume else args
        if process.cmd not in (command, [sys.executable, "-m", "archivebox", *command, "--process-id", str(process.pk)]):
            raise CommandError("The Process does not belong to this account deletion.")

        code = 1
        retry_at = None
        next_command = [*args, "--resume"]
        try:
            retry_at = filesystem_background_jobs()[process.worker_type]["run"](
                options["user_id"],
                options["actor_id"],
                archivebox_admin,
                process=process,
                resume=resume,
                deleted_at=deleted_at,
            )
            code = 0 if retry_at is None else None
        except OSError as error:
            # A missing mount can also interrupt the single account marker
            # or the crawl directories. Keep the original deletion request.
            # A failed initial read must still validate the file on retry,
            # even for users that were already inactive before discovery.
            if deleted_at and not resume:
                next_command = args
            Process.objects.filter(pk=process.pk).update(stderr=str(error))
            retry_at = timezone.now() + timedelta(seconds=10)
            code = None
        except (CommandError, ObjectDoesNotExist, PermissionDenied, ProtectedError, ValueError) as error:
            Process.objects.filter(pk=process.pk).update(stderr=str(error))
            raise CommandError(str(error)) from error
        finally:
            if code is None:
                # Yield the worker slot while the runner drains its queues.
                # Retain the original Process and deletion timestamp on retry.
                if not resume and User.objects.filter(pk=options["user_id"], is_active=True).exists():
                    next_command = args
                if retry_at is not None and retry_at > timezone.now():
                    job_queue.advance(process.pk, 0, queued=True)
                Process.objects.filter(pk=process.pk).update(
                    cmd=next_command,
                    status=Process.StatusChoices.QUEUED,
                    pid=None,
                    started_at=None,
                    exit_code=None,
                    retry_at=retry_at,
                )
            else:
                job_queue.clear(process.pk)
                process.refresh_from_db()
                process.mark_exited(exit_code=code)
