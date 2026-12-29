from django.contrib.auth.forms import UserCreationForm
from django.contrib.auth.models import User
from django.core.exceptions import ValidationError
from django.db import transaction
from django.utils.translation import gettext_lazy as _


def validate_archive_username(username):
    from archivebox.config import CONSTANTS
    from archivebox.core.rescan import _marked_deleted
    from archivebox.storage.backends import archive_storage, valid_name

    username = User.normalize_username(username)
    if not valid_name(username) or "/" in username:
        raise ValidationError(_("Invalid username."))
    # Peers delete by directory name, regardless of the new account's ID.
    # The scanner alone removes expired files. Even an unfinished write
    # must reserve the name, so use the same existence check as imports.
    if not transaction.get_autocommit():
        raise ValidationError(_("Could not check this username in archive storage."))
    try:
        deleted = _marked_deleted(CONSTANTS.USERS_DIR / username, None, archive_storage().remote, leftovers=False)
    except Exception as exc:
        raise ValidationError(_("Could not check this username in archive storage.")) from exc
    if deleted:
        raise ValidationError(
            _("This username is reserved while archive/users/%(username)s/DELETED_AT.txt exists."),
            params={"username": username},
        )
    return username


class ArchiveBoxUserCreationForm(UserCreationForm):
    def clean_username(self):
        username = super().clean_username()
        return validate_archive_username(username) if username else username


def check_new_user(instance, using, raw, **kwargs):
    # Setup, invitations, admin and rescan check before their atomic writes.
    # Standalone create_user/createsuperuser calls have no form validation.
    if not raw and instance._state.adding and transaction.get_autocommit(using):
        validate_archive_username(instance.username)
