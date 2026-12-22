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
    def eligible(user):
        return user.is_active and not user.is_staff and not user.is_superuser and not user.has_usable_password()

    def get_user(self, uidb64):
        user = super().get_user(uidb64)
        return user if user and self.eligible(user) else None
