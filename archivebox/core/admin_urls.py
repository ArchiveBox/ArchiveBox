"""Namespaced URLconf for the existing ArchiveBox admin site."""

from archivebox.core.admin_site import archivebox_admin

urlpatterns, app_name, _namespace = archivebox_admin.urls
