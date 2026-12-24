"""Organization membership and transfers within a collection."""

from django import forms
from django.contrib.auth import get_user_model
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.db.models import Q
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods

from archivebox.core.models import Folder, Organization, OrganizationMembership, Snapshot
from archivebox.core.permissions import organization_ids


class OrganizationForm(forms.ModelForm):
    class Meta:
        model = Organization
        fields = ("name",)
        widgets = {"name": forms.TextInput(attrs={"class": "form-control"})}

    def clean_name(self):
        name = self.cleaned_data["name"].lower()
        # TODO: reserve historical names in the same namespace when adding
        # renames. URLs and permissions already use stable database IDs.
        if get_user_model().objects.filter(username__iexact=name).exists():
            raise forms.ValidationError("That name belongs to a user.")
        return name


class MembershipForm(forms.ModelForm):
    username = forms.ModelChoiceField(
        queryset=get_user_model().objects.all(),
        to_field_name="username",
        widget=forms.TextInput(attrs={"class": "form-control"}),
    )

    class Meta:
        model = OrganizationMembership
        fields = ("username", "permissions")
        widgets = {"permissions": forms.CheckboxSelectMultiple()}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["permissions"].label_from_instance = lambda permission: permission.name

    def clean_permissions(self):
        grants = self.cleaned_data["permissions"]
        codes = {grant.codename for grant in grants}
        for model in ("snapshot", "folder"):
            if codes.intersection({f"change_{model}", f"delete_{model}"}) and f"view_{model}" not in codes:
                raise forms.ValidationError(f"Include View for {model}s.")
        return grants


@never_cache
@login_required
@require_http_methods(["GET", "POST"])
def organizations(request):
    user = request.user
    can_create = user.has_perm("core.add_organization")
    orgs = Organization.objects.order_by("name")
    if not user.is_superuser:
        orgs = orgs.filter(Q(owner=user) | Q(pk__in=user.organizations.values("pk")))
    form = OrganizationForm(request.POST if request.method == "POST" else None)
    if request.method == "POST":
        if not can_create:
            raise PermissionDenied
        if form.is_valid():
            form.instance.owner = user
            org = form.save()
            return redirect("organization", org.pk)
    return render(request, "core/organizations.html", {"organizations": orgs, "form": form if can_create else None})


@never_cache
@login_required
@require_http_methods(["GET", "POST"])
def organization(request, pk):
    user = request.user
    orgs = Organization.objects.select_related("owner")
    if not user.is_superuser:
        orgs = orgs.filter(Q(owner=user) | Q(pk__in=user.organizations.values("pk")))
    org = get_object_or_404(orgs, pk=pk)
    manage = user.is_superuser or org.owner_id == user.pk
    members = org.memberships.select_related("user").prefetch_related("permissions").order_by("user__username")
    if not manage:
        members = members.filter(user=user)
    initial = {}
    if manage and request.method == "GET" and request.GET.get("member"):
        selected = get_object_or_404(members, user__username=request.GET["member"])
        initial = {"username": selected.user.username, "permissions": [p.pk for p in selected.permissions.all()]}
    form = MembershipForm(request.POST if request.method == "POST" else None, initial=initial)
    if request.method == "POST":
        if not manage:
            raise PermissionDenied
        if request.POST.get("action") == "remove":
            get_object_or_404(org.memberships, user__username=request.POST.get("username")).delete()
            return redirect("organization", pk)
        if form.is_valid():
            account = form.cleaned_data["username"]
            if account.pk == org.owner_id:
                form.add_error("username", "The owner already has all permissions.")
            else:
                with transaction.atomic():
                    membership, _ = org.memberships.get_or_create(user=account)
                    membership.permissions.set(form.cleaned_data["permissions"])
                return redirect("organization", pk)
    return render(request, "core/organization.html", {"organization": org, "members": members, "form": form if manage else None})


class TransferForm(forms.Form):
    username = forms.ModelChoiceField(
        queryset=get_user_model().objects.filter(is_active=True),
        to_field_name="username",
        required=False,
        widget=forms.TextInput(attrs={"class": "form-control"}),
    )
    organization = forms.ModelChoiceField(
        queryset=Organization.objects.none(),
        required=False,
        widget=forms.Select(attrs={"class": "form-select"}),
    )

    def __init__(self, *args, user, record, **kwargs):
        super().__init__(*args, **kwargs)
        self.record = record
        organizations = Organization.objects.order_by("name")
        if not user.is_superuser:
            organizations = organizations.filter(owner=user)
        self.fields["organization"].queryset = organizations

    def clean(self):
        data = super().clean()
        if bool(data.get("username")) == bool(data.get("organization")):
            raise forms.ValidationError("Choose one user or organization.")
        return data

    def transfer(self):
        record = self.record
        owner = self.cleaned_data["username"]
        organization = self.cleaned_data["organization"]
        # Returning to the creator restores the inherited default. Keep the
        # original Crawl, archive key, explicit shares and visibility intact.
        if owner and owner.pk == (record.crawl.created_by_id if isinstance(record, Snapshot) else record.created_by_id):
            owner = None
        current = type(record).objects.filter(pk=record.pk, owner_id=record.owner_id, organization_id=record.organization_id)
        if isinstance(record, Snapshot):
            from django.utils import timezone

            updated = current.filter(crawl__created_by_id=record.crawl.created_by_id, modified_at=record.modified_at).update(
                owner=owner,
                organization=organization,
                modified_at=timezone.now(),
            )
        else:
            updated = current.filter(created_by_id=record.created_by_id).update(owner=owner, organization=organization)
        if not updated:
            raise Http404


class FolderPermissionsForm(forms.Form):
    # Editing visibility does not change or need to validate the saved search.
    permissions = forms.ChoiceField(
        choices=Folder._meta.get_field("permissions").choices,
        widget=forms.Select(attrs={"class": "form-select"}),
    )


@never_cache
@login_required
@require_http_methods(["GET", "POST"])
def edit_folder(request, folder_id):
    user = request.user
    folder = next((f for f in Folder.tree(public=True, request=request) if str(f.pk) == folder_id), None)
    if not folder:
        raise Http404
    if not folder.can_change(user):
        raise PermissionDenied
    transferring = request.POST.get("action") == "transfer"
    can_transfer = user.is_superuser or not folder.organization_id or folder.organization.owner_id == user.pk
    transfer = TransferForm(request.POST if transferring else None, user=user, record=folder) if can_transfer else None
    form = FolderPermissionsForm(
        request.POST if request.method == "POST" and not transferring else None,
        initial={"permissions": folder.permissions},
    )
    if transferring:
        if not transfer:
            raise PermissionDenied
        if transfer.is_valid():
            transfer.transfer()
            return redirect("public-index")
    elif request.method == "POST" and form.is_valid():
        current = Folder.objects.filter(
            pk=folder.pk,
            created_by_id=folder.created_by_id,
            owner_id=folder.owner_id,
            organization_id=folder.organization_id,
        )
        if folder.organization_id and not user.is_superuser:
            current = current.filter(organization_id__in=organization_ids(user, "change_folder"))
        if not current.update(permissions=form.cleaned_data["permissions"]):
            raise Http404
        return redirect("public-index")
    return render(request, "core/edit_snapshot.html", {"folder": folder, "form": form, "change": True, "transfer": transfer})
