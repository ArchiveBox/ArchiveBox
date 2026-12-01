ARG ARCHIVEBOX_IMAGE=archivebox/archivebox:dev

FROM debian:trixie-slim AS erofs
RUN apt-get update && apt-get install -y --no-install-recommends erofs-utils
COPY --from=distro debian-18e863fd85a63b26f.erofs /debian.erofs
RUN fsck.erofs --extract=/debian /debian.erofs

FROM ${ARCHIVEBOX_IMAGE} AS guest
ARG ARCHIVEBOX_VERSION
# Keep the tested ArchiveBox filesystem and its native dependencies. Unkernel
# supplies the boot tools and mounts the browser's existing home for UID 1000.
USER root
COPY --from=erofs /debian/usr/local/sbin/ /usr/local/sbin/
COPY --from=erofs /debian/usr/local/libexec/ /usr/local/libexec/
COPY --from=erofs /debian/usr/local/bin/docker /usr/local/bin/docker
COPY --from=erofs /debian/usr/lib/kw-distro /usr/lib/kw-distro
COPY --from=erofs /debian/etc/sudoers.d/kw-user /etc/sudoers.d/kw-user
COPY --from=erofs --chown=1000:1000 /debian/home/user/ /home/user/
COPY image-env.sh /opt/archivebox/env.sh
COPY provision-image.sh /tmp/provision-image.sh
RUN ["/bin/bash", "/tmp/provision-image.sh"]
RUN --network=none ["/bin/bash", "-ec", "sudo -Hu user bash /tmp/provision-image.sh check; rm /tmp/provision-image.sh"]

FROM guest AS collection
COPY provision-index.sh /tmp/provision-index.sh
RUN ["/bin/bash", "/tmp/provision-index.sh"]

FROM scratch AS index
COPY --from=collection /tmp/archivebox-index.sqlite3.gz /

FROM erofs AS image
COPY --from=guest / /archivebox
# Container builds supply their own hostname and hosts mounts. Use the
# Debian guest's matching files so sudo can resolve the hostname at boot.
COPY --from=erofs /debian/etc/hostname /debian/etc/hosts /archivebox/etc/
# Pack the installed tools and skip the package archives and store used to install them.
# The guest loads Node, pnpm packages, and unpacked extensions from their install paths.
RUN mkfs.erofs --quiet -L kwroot -C 65536 -zzstd,level=6 \
    --exclude-path=opt/archivebox/lib/cache/node \
    --exclude-path=opt/archivebox/lib/cache/pnpm \
    --exclude-path=opt/archivebox/lib/cache/chromewebstore \
    /archivebox.erofs /archivebox

FROM scratch
COPY --from=image /archivebox.erofs /
COPY --from=index /archivebox-index.sqlite3.gz /
