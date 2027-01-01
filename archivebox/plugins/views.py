from urllib.parse import quote

from django_abx_plugins.admin import PluginAdmin

from archivebox.config.common import get_live_config_url
from archivebox.plugins.discovery import BUILTIN_PLUGINS_DIR, USER_PLUGINS_DIR, plugins
from archivebox.plugins.documentation import get_plugin_docs_url

ABX_PLUGINS_GITHUB_BASE_URL = "https://github.com/ArchiveBox/abx-plugins/tree/main/abx_plugins/plugins/"
LIVE_PLUGIN_BASE_URL = "/admin/environment/plugins/"


def get_plugin_hook_source_url(source: str, plugin_name: str, hook_name: str) -> str | None:
    if source == "builtin":
        return f"{ABX_PLUGINS_GITHUB_BASE_URL}{quote(plugin_name)}/{quote(hook_name)}"
    return None


def get_machine_admin_url() -> str | None:
    from archivebox.machine.models import Machine

    return Machine.current().admin_change_url


def get_binary_url(name: str) -> str:
    # Reading the admin configuration happens before Django loads the models.
    from archivebox.config.views import get_environment_binary_url

    return get_environment_binary_url(name)


plugin_admin = PluginAdmin(
    directories={"builtin": BUILTIN_PLUGINS_DIR, "user": USER_PLUGINS_DIR},
    files_label="Hooks",
    file_patterns=("on_*__*.sh", "on_*__*.py", "on_*__*.js"),
    docs_url=get_plugin_docs_url,
    source_url=get_plugin_hook_source_url,
    binary_url=get_binary_url,
    config_url=get_live_config_url,
    override_url=get_machine_admin_url,
    override_label="Machine Config Editor",
    header_links={"Dependencies": "/admin/environment/binaries/", "Installed Binaries": "/admin/machine/binary/"},
)


def get_plugin_admin_url(plugin_name: str) -> str:
    directory = plugins.paths.get(plugin_name)
    source = "user" if directory and directory.resolve().is_relative_to(USER_PLUGINS_DIR.resolve()) else "builtin"
    return f"{LIVE_PLUGIN_BASE_URL}{source}.{quote(plugin_name)}/"


def find_plugin_for_config_key(key: str) -> str | None:
    for plugin_name, schema in plugins.schemas.items():
        if key in (schema.get("properties") or {}):
            return plugin_name
    return None


def get_config_definition_link(key: str) -> tuple[str, str]:
    plugin_name = find_plugin_for_config_key(key)
    if not plugin_name:
        return (
            f"https://github.com/search?q=repo%3AArchiveBox%2FArchiveBox+path%3Aconfig+{quote(key)}&type=code",
            "archivebox/config",
        )

    directory = plugins.paths[plugin_name].resolve()
    if directory.is_relative_to(BUILTIN_PLUGINS_DIR):
        return (
            f"{ABX_PLUGINS_GITHUB_BASE_URL}{quote(plugin_name)}/config.json",
            f"abx_plugins/plugins/{plugin_name}/config.json",
        )
    root = "data/custom_plugins" if directory.is_relative_to(USER_PLUGINS_DIR.resolve()) else "abx_plugins/plugins"
    return get_plugin_admin_url(plugin_name), f"{root}/{plugin_name}/config.json"
