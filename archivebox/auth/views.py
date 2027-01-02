from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.auth.decorators import login_required
from archivebox.auth.forms import ArchiveBoxUserCreationForm
from django.contrib.auth.views import redirect_to_login
from django.core import signing
from django.db import transaction
from django.http import Http404, HttpResponseForbidden
from django.shortcuts import redirect, render
from django.urls import reverse
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods

from django.contrib.auth.tokens import PasswordResetTokenGenerator
from django.contrib.auth.views import PasswordResetConfirmView


class InvitationView(PasswordResetConfirmView):
    # Bind the link to the current account credentials. Django clears the
    # token from the address bar and invalidates it when the password changes.
    token_generator = PasswordResetTokenGenerator()
    token_generator.key_salt = "archivebox.invitation"
    template_name = "registration/invitation.html"
    success_url = "/accounts/login/"

    @staticmethod
    def can_invite(user):
        return user.is_active and not user.is_staff and not user.is_superuser

    @classmethod
    def eligible(cls, user):
        return cls.can_invite(user) and not user.has_usable_password()

    def get_user(self, uidb64):
        user = super().get_user(uidb64)
        return user if user and self.eligible(user) else None


@login_required
def shared_folder(request, pk):
    from archivebox.core.permissions import can_view_snapshots

    # A copied link selects a folder after login. The destination checks the
    # current grant on every visit, including after the owner removes access.
    view = "admin:core_snapshot_changelist" if can_view_snapshots(request) else "public-index"
    return redirect(reverse(view, query={"folder": pk}))


@never_cache
@require_http_methods(["GET", "POST"])
def accept_share(request, token):
    from archivebox.core.models import ShareInvitation, Snapshot
    from archivebox.core.permissions import can_manage_sharing, can_read_private_snapshot
    from archivebox.core.routes_util import build_snapshot_detail_url

    try:
        pk = signing.loads(token, salt="archivebox.share", max_age=settings.PASSWORD_RESET_TIMEOUT)
    except signing.BadSignature:
        raise Http404 from None

    def preview_url(user):
        # The requested ID only selects a landing page. Recheck current access
        # since a snapshot may have moved since the email was sent.
        preview = request.GET.get("snapshot", "")
        if user.is_authenticated and len(preview) == 32 and all(c in "0123456789abcdef" for c in preview):
            snapshot = Snapshot.objects.filter(pk=preview).first()
            if snapshot and (snapshot.permissions == "public" or can_read_private_snapshot(user, snapshot)):
                return build_snapshot_detail_url(snapshot, request=request)
        return None

    invite = ShareInvitation.objects.select_related("created_by", "snapshot__crawl", "folder").filter(pk=pk).first()
    if invite is None:
        # Accepting one preview consumes the invitation. Other previews can
        # still open for a signed-in reader, without reissuing the grant.
        if request.method == "GET" and (target := preview_url(request.user)):
            return redirect(target)
        raise Http404
    record = invite.snapshot or invite.folder
    if record.permissions != "private" or not can_manage_sharing(record, invite.created_by):
        raise Http404

    # Email addresses are not unique in Django. Receiving the email alone
    # never grants an existing account access, and a GET cannot consume a link.
    user = request.user
    form = None
    if not user.is_authenticated:
        if get_user_model().objects.filter(email__iexact=invite.email).exists():
            return redirect_to_login(request.get_full_path())
        if settings.ALLAUTH_ENABLED:
            return redirect_to_login(
                request.get_full_path(),
                "/accounts/signup/" if settings.ACCOUNT_SIGNUP_ENABLED else settings.LOGIN_URL,
            )
        form = ArchiveBoxUserCreationForm(request.POST if request.method == "POST" else None)
    elif not user.is_active or user.email.casefold() != invite.email.casefold():
        return HttpResponseForbidden("Sign in with the invited email address.")

    if request.method == "POST" and (form is None or form.is_valid()):
        with transaction.atomic():
            # Consume exactly once, including when two browsers accept at once.
            if not ShareInvitation.objects.filter(pk=pk).delete()[0]:
                raise Http404
            if form is not None:
                user = form.save(commit=False)
                user.email = invite.email
                user.save()
            if not record.editors.filter(pk=user.pk).exists():
                record.shared_with.add(user)
        # The guest session lives on the admin host. The web host is
        # anonymous, so keep private folder browsing on this origin.
        if invite.snapshot_id:
            target = build_snapshot_detail_url(record, request=request)
        else:
            target = preview_url(user) or reverse("shared-folder", args=[record.pk])
        if form is not None:
            return redirect_to_login(target)
        return redirect(target)
    return render(request, "registration/invitation.html", {"share": invite, "form": form})
