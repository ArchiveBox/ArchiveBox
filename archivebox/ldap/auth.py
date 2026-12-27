"""
LDAP authentication backend for ArchiveBox.

This module extends django-auth-ldap to support the LDAP_CREATE_SUPERUSER flag.
"""

__package__ = "archivebox.ldap"

from django.utils.module_loading import import_string

# The LDAP extra is optional. Keep this module importable without the
# backend, in which case authenticate_ldap_user always declines the login.
try:
    BaseLDAPBackend = import_string("django_auth_ldap.backend.LDAPBackend")
except ImportError:

    class BaseLDAPBackend:
        """Decline LDAP authentication when the optional backend is unavailable."""

        def authenticate_ldap_user(self, ldap_user, password):
            return None


class ArchiveBoxLDAPBackend(BaseLDAPBackend):
    """
    Custom LDAP authentication backend for ArchiveBox.

    Extends django-auth-ldap's LDAPBackend to support:
    - LDAP_CREATE_SUPERUSER: Automatically grant superuser privileges to LDAP users
    """

    def authenticate_ldap_user(self, ldap_user, password):
        """
        Authenticate using LDAP and optionally grant superuser privileges.

        This method is called by django-auth-ldap after successful LDAP authentication.
        """
        from archivebox.config.common import get_config

        user = super().authenticate_ldap_user(ldap_user, password)

        if user and get_config().LDAP_CREATE_SUPERUSER:
            # Grant superuser privileges to all LDAP-authenticated users
            if not user.is_superuser:
                user.is_superuser = True
                user.is_staff = True
                user.save()

        return user
