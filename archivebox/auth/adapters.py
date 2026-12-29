from typing import cast

from django.contrib.auth.models import User

from allauth.account.adapter import DefaultAccountAdapter
from allauth.socialaccount.adapter import DefaultSocialAccountAdapter
from django.conf import settings

from archivebox.auth.forms import validate_archive_username
from archivebox.core.routes_util import is_allowed_archivebox_redirect_url


class ArchiveBoxAccountAdapter(DefaultAccountAdapter):
    def is_safe_url(self, url):
        return is_allowed_archivebox_redirect_url(url, request=self.request)

    def clean_username(self, username, shallow=False):
        return validate_archive_username(super().clean_username(username, shallow=shallow))

    def new_user(self, request):
        # Registration controls activation. Only an administrator assigns
        # privileges. Linking a provider leaves the existing account alone.
        user = cast(User, super().new_user(request))
        config = settings.CONFIG
        user.is_active = config.REGISTRATION_MODE != "approval"
        user.is_staff = user.is_superuser = False
        return user


class ArchiveBoxSocialAccountAdapter(DefaultSocialAccountAdapter):
    def is_open_for_signup(self, request, sociallogin):
        return settings.CONFIG.REGISTRATION_ENABLED
