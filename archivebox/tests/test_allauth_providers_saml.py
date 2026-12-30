# ci-runner: hosted
# ci-workers: 1
"""Signed SAML SSO through the same real Keycloak and Chromium login flow."""

import pytest

from . import test_allauth_providers as providers


keycloak = providers.keycloak


@pytest.mark.parametrize("protocol", ["saml"])
@providers.LOGIN_MODES
def test_real_provider_login(keycloak, initialized_archive, browser_runtime, protocol, mode, security_mode):
    providers.check_real_provider_login(keycloak, initialized_archive, browser_runtime, protocol, mode, security_mode)
