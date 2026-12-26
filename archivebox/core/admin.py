__package__ = "archivebox.core"

from django.contrib.auth import get_user_model


from archivebox.core.models import Snapshot, ArchiveResult, Tag, Folder
from archivebox.core.admin_folders import FolderAdmin
from archivebox.core.admin_tags import TagAdmin
from archivebox.core.admin_snapshots import SnapshotAdmin
from archivebox.core.admin_archiveresults import ArchiveResultAdmin
from archivebox.core.admin_users import CustomUserAdmin


def register_admin(admin_site):
    # User and tag admins scope their related snapshots and bulk actions
    # separately because these records are shared across the collection.
    admin_site.register(get_user_model(), CustomUserAdmin, scoped=True)
    admin_site.register(ArchiveResult, ArchiveResultAdmin)
    admin_site.register(Snapshot, SnapshotAdmin)
    admin_site.register(Tag, TagAdmin, scoped=True)
    admin_site.register(Folder, FolderAdmin)
