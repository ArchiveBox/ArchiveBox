import os
from functools import partial
from pathlib import Path
from django_machine_process import detect
from archivebox.config.paths import get_abxpkg_env_root

get_vm_info = partial(detect.get_vm_info, env_root=get_abxpkg_env_root)
get_host_network = partial(detect.get_host_network, env_root=get_abxpkg_env_root)


def get_host_stats(*, tmp_dir: str | None = None) -> dict:
    from archivebox.config.version import VERSION

    stats = detect.get_host_stats(package_dir=Path(__file__).parent, tmp_dir=tmp_dir)
    if stats:
        stats.update(node=os.environ.get("ARCHIVEBOX_MACHINE_ID", "").strip(), archivebox_version=VERSION)
    return stats


def get_host_guid() -> str:
    from archivebox.config.paths import get_machine_id

    return get_machine_id(length=64)


# Example usage
if __name__ == "__main__":
    host_info = {
        "guid": get_host_guid(),
        "os": detect.get_os_info(),
        "vm": get_vm_info(),
        "net": get_host_network(),
        "stats": get_host_stats(),
    }
    print(host_info)
