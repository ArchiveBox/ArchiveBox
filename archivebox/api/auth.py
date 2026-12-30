__package__ = "archivebox.api"

from typing import cast
from datetime import timedelta

from django.utils import timezone
from django.http import HttpRequest
from django.contrib.auth import authenticate
from django.contrib.auth.models import User

from ninja.security import HttpBearer, APIKeyQuery, APIKeyHeader
from ninja.errors import HttpError


def get_or_create_api_token(user: User | None):
    from archivebox.api.models import APIToken

    if user and user.is_active:
        # Every admin page needs the token itself. The same SELECT also
        # establishes whether one exists, without a race between two reads.
        api_token = APIToken.objects.filter(created_by_id=user.pk, restricted=False, expires__gt=timezone.now()).last()
        if api_token is None:
            api_token = APIToken.objects.create(created_by_id=user.pk, expires=timezone.now() + timedelta(days=120))

        assert api_token.is_valid(), f"API token is not valid {api_token}"

        return api_token
    return None


def auth_using_token(token: str | None, request: HttpRequest | None = None, *, allow_restricted=False, allow_nonstaff=False) -> User | None:
    """Given an API token string, check if a corresponding non-expired APIToken exists, and return its user"""
    from archivebox.api.models import APIToken  # lazy import model to avoid loading it at urls.py import time

    user: User | None = None

    submitted_empty_form = str(token).strip() in ("string", "", "None", "null")
    if not submitted_empty_form:
        try:
            api_token = APIToken.objects.get(token=token)
            # Other API, plugin and session consumers require a full key.
            if api_token.restricted and not allow_restricted:
                return None
            if (
                api_token.is_valid()
                and isinstance(api_token.created_by, User)
                and api_token.created_by.is_active
                and (api_token.created_by.is_staff or allow_nonstaff)
            ):
                user = api_token.created_by
                if request is not None:
                    setattr(request, "_api_token", api_token)
        except APIToken.DoesNotExist:
            pass

    return user


def token_from_request(request: HttpRequest, *, headers_only=False) -> str:
    token = (not headers_only and request.GET.get("api_key")) or request.headers.get("X-ArchiveBox-API-Key") or ""
    auth_header = request.headers.get("Authorization", "")
    if not token and auth_header.lower().startswith("bearer "):
        token = auth_header[7:].strip()
    return token


def browser_token_auth(request: HttpRequest):
    # Login establishes identity only. A scoped key cannot become an
    # unrestricted browser cookie, and a URL parameter must never log you in.
    return auth_using_token(token_from_request(request, headers_only=True), request, allow_nonstaff=True)


def authenticated_user_from_request(request: HttpRequest) -> User | None:
    user = request.user
    if user.is_authenticated and user.is_active:
        return cast(User, user)

    token = token_from_request(request)
    token_user = auth_using_token(token=token, request=request) if token else None
    if token_user and token_user.is_active:
        request.user = token_user
        return token_user
    return None


def auth_using_password(username: str | None, password: str | None, request: HttpRequest | None = None) -> User | None:
    """Given a username and password, check if they are valid and return the corresponding user"""
    user: User | None = None

    submitted_empty_form = (username, password) in (("string", "string"), ("", ""), (None, None))
    if not submitted_empty_form:
        authenticated_user = authenticate(
            username=username,
            password=password,
        )
        if isinstance(authenticated_user, User):
            user = authenticated_user
    return user


### Base Auth Types


def _require_superuser(user: User | None, request: HttpRequest, auth_method: str) -> User | None:
    if user and user.pk:
        if not user.is_active:
            return None
        request.user = user
        setattr(request, "_api_auth_method", auth_method)
        if not user.is_staff or not user.is_superuser:
            raise HttpError(403, "Valid credentials but User does not have permission (make sure user.is_superuser=True)")
    return user


def shared_snapshot_queryset(request, token):
    """A non-staff key can read only the records an enabled plugin explicitly shares."""
    from archivebox.plugins.discovery import get_plugin_catalog, plugin_modules
    from archivebox.config.common import get_request_config

    user = token.created_by
    if user.is_staff or user.is_superuser or not user.is_active or not token.restricted or not token.is_valid():
        return None
    if not token.permissions.filter(content_type__app_label="core", codename="view_snapshot").exists():
        return None
    config = get_request_config(request)
    for name, module in plugin_modules("api").items():
        scope = getattr(module, "snapshot_token_queryset", None)
        if scope and config.get(get_plugin_catalog()[name].enabled_key, True):
            allowed = scope(token)
            if allowed is not None:
                return allowed
    return None


def snapshot_token_auth(request: HttpRequest):
    """Only the five Snapshot operations opt into delegated access."""
    user = auth_using_token(token_from_request(request), request, allow_restricted=True, allow_nonstaff=request.method == "GET")
    if not user:
        return None
    token = getattr(request, "_api_token")
    if not token.restricted:
        return _require_superuser(user, request, "APIToken") if user.is_staff else None
    if not user.is_staff:
        # Never fall through to ordinary ownership or write permissions.
        shared = shared_snapshot_queryset(request, token)
        if shared is None:
            return None
        setattr(request, "_shared_snapshots", shared)
        request.user = user
        setattr(request, "_api_auth_method", "APIToken")
        return user
    action = {"GET": "view", "POST": "add", "PATCH": "change", "DELETE": "delete"}.get(request.method or "")
    code = f"{action}_snapshot"
    if (
        not action
        or not user.has_perm(f"core.{code}")
        or not token.permissions.filter(content_type__app_label="core", codename=code).exists()
    ):
        raise HttpError(403, "Snapshot permission required")
    request.user = user
    setattr(request, "_api_auth_method", "APIToken")
    return user


### Django-Ninja-Provided Auth Methods


class HeaderTokenAuth(APIKeyHeader):
    """Allow authenticating by passing X-API-Key=xyz as a request header"""

    param_name = "X-ArchiveBox-API-Key"

    def authenticate(self, request: HttpRequest, key: str | None) -> User | None:
        return _require_superuser(auth_using_token(token=key, request=request), request, self.__class__.__name__)


class BearerTokenAuth(HttpBearer):
    """Allow authenticating by passing Bearer=xyz as a request header"""

    def authenticate(self, request: HttpRequest, token: str) -> User | None:
        return _require_superuser(auth_using_token(token=token, request=request), request, self.__class__.__name__)


class QueryParamTokenAuth(APIKeyQuery):
    """Allow authenticating by passing api_key=xyz as a GET/POST query parameter"""

    param_name = "api_key"

    def authenticate(self, request: HttpRequest, key: str | None) -> User | None:
        return _require_superuser(auth_using_token(token=key, request=request), request, self.__class__.__name__)


### Enabled Auth Methods

API_AUTH_METHODS = [
    HeaderTokenAuth(),
    BearerTokenAuth(),
    QueryParamTokenAuth(),
    # django_auth_superuser,       # django admin cookie auth, not secure to use with csrf=False
]
