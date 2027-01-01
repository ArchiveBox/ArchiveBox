"""ArchiveBox-specific computed and runtime settings."""

# Historical migrations import the base settings type from this module.
from django_abx_config.configset import BaseConfigSet as BaseConfigSet

RUNTIME_REPORTING_CONFIG_KEYS = frozenset(
    {"IS_TTY", "IN_DOCKER", "IN_QEMU", "ANSI", "ABX_RUNTIME", "DATA_DIR"},
)

COMPUTED_CONFIG_KEYS = (
    "TERM_WIDTH",
    "COMMIT_HASH",
    "BUILD_TIME",
    "USES_SUBDOMAIN_ROUTING",
    "ENABLES_FULL_JS_REPLAY",
    "CONTROL_PLANE_ENABLED",
    "BLOCK_UNSAFE_METHODS",
    "SHOULD_NEUTER_RISKY_REPLAY",
    "IS_UNSAFE_MODE",
    "IS_DANGEROUS_MODE",
    "IS_LOWER_SECURITY_MODE",
    "URL_ALLOWLIST_PTN",
    "URL_DENYLIST_PTN",
)
