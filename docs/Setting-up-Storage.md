# Setting up Storage

ArchiveBox saves captures locally by default. Keep `./data` on a persistent local disk. To upload completed captures to a bucket or another server, open **Admin → Machine → Storage setup** in the Admin UI. Docker users can keep the standard `./data:/data` volume.

1. During first-time setup, click **Save and set up storage** at the bottom of the Machine review screen. You can also sign in as a superuser, open **Admin** (`/admin/`) and click **Storage setup** beside **Machines** in the **Machine** section.

   ![Storage setup beside Machines on the Admin homepage](screenshots/storage/storage-machine.png)

2. Choose a destination and click **Continue**. Choose **S3-compatible storage** for Amazon S3, Backblaze B2’s S3 API, or another S3 endpoint. Other choices include Azure Blob Storage, Google Cloud Storage, Dropbox, SFTP, and FTP or FTPS. The **Google Drive** card opens the [rclone instructions](#rclone). The Docker image includes the provider libraries. For a Python installation, use `uv tool install 'archivebox[storage]'` for the extra providers.

   ![Choosing S3-compatible storage while the saved location is Local filesystem](screenshots/storage/storage-provider.png)

3. Enter the connection details. For Amazon S3, enter the bucket name, region and keys. For another S3 service, use its **Endpoint URL** and region. Under **Advanced S3 settings**, leave **Bucket addressing** and **If-None-Match on upload** on **Automatic** unless your provider requires a different setting. **Folder** is the prefix inside the bucket. For an existing collection, point it at the contents of `data/archive/`, where the `users/` directory begins.

   The example below uses a local S3 server. For self-hosting, see [MinIO](https://www.min.io/) and [TrueNAS](https://www.truenas.com/download/). Use an address reachable from the ArchiveBox server or container. Once the required fields are filled in, ArchiveBox uploads a 25 MB test file, checks the directory listing, reads the file back and removes it. Look for **Connected** and check the list time and transfer rates before saving.

   ![S3 connection showing bucket, endpoint, masked keys, successful transfer check and upload options](screenshots/storage/storage-connection.png)

4. Leave **Automatic uploads** on to upload completed captures in the background. Keep **Local cache limit** at `0` to retain local copies. To reclaim space, choose a unit such as GB and enter a positive limit. ArchiveBox can then remove older uploaded snapshot files. Allow extra room for active captures, the database and other files.
5. Click **Save connection**. Confirm the saved location and **Automatic uploads**, then restart every ArchiveBox server for this collection. With Docker Compose, run `docker compose restart archivebox`.

   ![Storage saved with S3-compatible storage and Automatic uploads enabled](screenshots/storage/storage-saved.png)

Archive a URL, wait for the snapshot to finish, and check for its files under the configured prefix. Open a saved result in ArchiveBox. ArchiveBox uses a local copy when available and can read missing files from the configured destination.

For an existing collection, `archivebox update --storage backfill` registers local files and manifests. Use `archivebox update --storage rescan` to catalog existing remote files, `--storage upload` to publish local files, or `--storage restore` to fetch missing files. In Docker, prefix these commands with `docker compose exec archivebox`. Restore any files you need locally before switching back to **Local filesystem**.

<h4>Related Docs</h4>
<ul>
<li><a href="https://github.com/ArchiveBox/ArchiveBox#archive-layout">README: Archive Layout</a></li>
<li><a href="https://github.com/ArchiveBox/ArchiveBox/wiki/Usage#disk-layout">Wiki: Usage (Disk Layout)</a></li>
<li><a href="https://github.com/ArchiveBox/ArchiveBox/wiki/Usage#large-archives">Wiki: Usage (Large Archives)</a></li>
<li><a href="https://github.com/ArchiveBox/ArchiveBox/wiki/Security-Overview#output-folder">Wiki: Security Overview (Output Folder)</a></li>
<li><a href="https://github.com/ArchiveBox/ArchiveBox/wiki/Publishing-Your-Archive">Wiki: Publishing Your Archive</a></li>
<li><a href="https://github.com/ArchiveBox/ArchiveBox/wiki/Upgrading-or-Merging-Archives">Wiki: Upgrading or Merging Archives</a></li>
<li><a href="https://github.com/ArchiveBox/ArchiveBox/wiki/Troubleshooting#other-database-or-filesystem-issues">Wiki: Troubleshooting Filesystem Issues</a></li>
</ul>

---

## Supported Local Filesystems

<img src="https://github.com/ArchiveBox/ArchiveBox/assets/511499/45abfe78-87c4-4c87-ab11-9dae2f3b2518" alt="local filesystem icon" width="80px" align="right"/>

<a name="ext4"></a><a name="apfs"></a>

### `EXT4` (default on Linux), `APFS` (default on macOS)

> [!TIP]
> These default filesystems are fully supported by ArchiveBox on Linux and macOS (w/wo Docker).

<a name="zfs"></a>

### `ZFS` (recommended for experienced Linux/BSD operators) ⭐️

> [!TIP]
> *ZFS is a good choice when you already operate OpenZFS and want checksumming, compression, snapshots, replication, and optional encryption or disk redundancy.*
> On Ubuntu, follow the official [OpenZFS installation guide](https://openzfs.github.io/openzfs-docs/Getting%20Started/Ubuntu/index.html). macOS and BSD installation and property support differ, so use the guide for your OS.

For NVMe scheduling on TrueNAS and faster repeat reads from SQLite on compressed ZFS, see [Production Setup](https://github.com/ArchiveBox/ArchiveBox/wiki/Production-Setup#zfs).

These [ARC settings](https://openzfs.github.io/openzfs-docs/Performance%20and%20Tuning/Module%20Parameters.html) were tested on a 16 GiB Linux host running ArchiveBox and Chrome.

```text
# /etc/modprobe.d/zfs.conf
options zfs zfs_arc_max=4294967296 zfs_arc_min=134217728 zfs_arc_sys_free=1073741824
```

FreeBSD exposes ZFS tunables through `sysctl` and `/boot/loader.conf`. On macOS, see the [OpenZFS on OS X documentation](https://openzfsonosx.org/).

- [OpenZFS fork](https://github.com/pirate/zfs) · [Write benchmarks](https://github.com/pirate/zfs/tree/benchmarks)
- https://openzfs.github.io/openzfs-docs/
- https://openzfs.github.io/openzfs-docs/man/v2.2/8/zpool-create.8.html
- https://openzfs.github.io/openzfs-docs/man/v2.2/8/zfs-create.8.html
- https://docs.docker.com/storage/storagedriver/zfs-driver/
- https://www.ixsystems.com/blog/fast-dedup-is-a-valentines-gift-to-the-openzfs-and-truenas-communities/

> [!CAUTION]
> Creating a pool erases the selected disks. The two-disk example below creates a mirror; replace both `/dev/disk/by-id/...` placeholders with the persistent IDs of empty disks you intend to erase.

```bash
# Create a mirrored pool without forcing ZFS's safety checks.
sudo zpool create \
    -O mountpoint=none \
    -O compression=zstd-3 \
    -O dnodesize=auto \
    -O atime=off \
    -O xattr=sa \
    -O acltype=posixacl \
    -O aclinherit=passthrough \
    archivebox mirror \
    /dev/disk/by-id/DISK_ONE \
    /dev/disk/by-id/DISK_TWO

# Create the unencrypted ArchiveBox data dataset.
sudo zfs create \
    -o mountpoint=/mnt/archivebox/data \
    archivebox/data
```

To encrypt a new dataset, use this command **instead of** the unencrypted `zfs create` command above. ZFS encryption must be selected when the dataset is created.

```bash
sudo zfs create \
    -o mountpoint=/mnt/archivebox/data \
    -o encryption=on \
    -o keyformat=passphrase \
    -o keylocation=prompt \
    archivebox/data
```

For an existing ArchiveBox dataset, use its dataset name in `sudo zfs set compression=zstd-3 archivebox/data`. Verify the setting with `zfs get compression archivebox/data`. ZFS applies it as blocks are written or rewritten.

<a name="ntfs"></a><a name="hfs"></a><a name="btrfs"></a>

### `NTFS`, `HFS+`, `BTRFS`

> [!WARNING]
> These filesystems are likely supported, but are not officially tested.

<a name="ext2"></a><a name="ext3"></a><a name="fat32"></a><a name="exfat"></a>

### `EXT2`, `EXT3`, `FAT32`, `exFAT`

> [!CAUTION]
> Not recommended. Cannot store files >4GB or more than 31k ~ 65k Snapshot entries due to directory entry limits.

<br/>

---

<br/>
<a name="remote-filesystems"></a>

## Supported Remote Filesystems

<img src="https://github.com/ArchiveBox/ArchiveBox/assets/511499/6124b92a-df5a-47c4-b3c2-006ebd28785b" alt="local filesystem icon" width="80px" align="right"/>

For a bucket or remote server, use [Storage setup](#setting-up-storage). If your archive already lives on a network filesystem, you can mount just the capture directory at `/data/archive`. Keep `index.sqlite3`, browser profiles and temporary files on local storage. Avoid pointing both a mount and the upload worker at the same destination.

<a name="nfs"></a>

### `NFS` (Docker Driver)

`docker-compose.yml`:
```yaml
services:
    archivebox:
        volumes:
            - ./data:/data
            - archivebox-archive:/data/archive

volumes:
    archivebox-archive:
        driver: local
        driver_opts:
            type: "nfs"
            o: "addr=some-remote-server.example.com,rw,nfsvers=4"
            device: ":/archivebox-archive"
```

<a name="smb"></a><a name="ceph"></a>

### `SMB` / `Ceph` (Docker CIFS Driver)

`docker-compose.yml`:
```yaml
services:
    archivebox:
        volumes:
            - ./data:/data
            - archivebox-archive:/data/archive

volumes:
    archivebox-archive:
        driver: local
        driver_opts:
            type: cifs
            device: "//some-remote-server.example.com/archivebox-archive"
            o: "username=XXX,password=YYY,uid=911,gid=911"
```

<br/>

<img src="https://github.com/ArchiveBox/ArchiveBox/assets/511499/0a159c27-5d54-46b9-814b-480f239ed27e" alt="local filesystem icon" height="80px" align="right"/><img src="https://github.com/ArchiveBox/ArchiveBox/assets/511499/5ca561b4-4597-401f-84b6-d53042fd7359" alt="local filesystem icon" height="80px" align="right"/>

<a name="rclone"></a>

### Existing rclone mounts

Choose **Local filesystem** in ArchiveBox. Use [archivebox-rclone](https://github.com/ArchiveBox/rclone#install) to mount [Google Drive](https://rclone.org/drive/), [iCloud Drive](https://rclone.org/iclouddrive/) or [another remote](https://rclone.org/overview/) at `data/archive/`. Keep `index.sqlite3` on local disk.

1. Run `archivebox-rclone config`. Choose **New remote**, name it `gdrive`, select **Google Drive** (`drive`) and follow the authorization prompts. Save the remote and quit with `q`.
2. Create an empty mount point with `mkdir -p ~/archivebox/data/archive`. For Docker, use the host directory that maps to `/data/archive`.
3. [Mount](https://rclone.org/commands/rclone_mount/) the `ArchiveBox` folder from Google Drive before starting ArchiveBox. Leave this command running while you use the archive.

```bash
archivebox-rclone mount gdrive:ArchiveBox ~/archivebox/data/archive \
  --vfs-links --vfs-cache-mode=full \
  --dir-cache-time=10m --vfs-write-back=0s
```

![archivebox-rclone showing the Google Drive remote and the command to mount it at ~/archivebox/data/archive](screenshots/storage/rclone-google-drive.png)

Use a separate local cache on each host. Other hosts may see stale directory listings for up to ten minutes. `--vfs-write-back=0s` starts uploads when files close.

For S3, the [ArchiveBox/rclone fork](https://github.com/ArchiveBox/rclone#mount) can look up a file by name without listing the entire directory.

### More Docker Storage Plugins

- [IPFS](https://github.com/djdv/go-filesystem-utils/pull/40) / [Peergos](https://github.com/peergos/peergos) / [GlusterFS](https://github.com/calavera/docker-volume-glusterfs)
- [DigitalOcean Block Storage Volumes](https://github.com/djmaze/dobs-volume-plugin) / [Linode Block Storage Volumes](https://github.com/linode/docker-volume-linode)
- [More volume plugins...](https://docs.docker.com/engine/extend/legacy_plugins/#volume-plugins)
