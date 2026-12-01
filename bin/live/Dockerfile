FROM debian:trixie-slim AS erofs
RUN apt-get update && apt-get install -y --no-install-recommends erofs-utils
COPY --from=distro debian-18e863fd85a63b26f.erofs /debian.erofs
RUN fsck.erofs --extract=/debian /debian.erofs

FROM scratch AS guest
ARG ARCHIVEBOX_VERSION
COPY --from=erofs /debian /
COPY image-env.sh /opt/archivebox/env.sh
COPY default-plugins /opt/archivebox/default-plugins
COPY provision-image.sh /tmp/provision-image.sh
RUN ["/bin/bash", "-ec", "bash /tmp/provision-image.sh; rm /tmp/provision-image.sh"]

FROM guest AS collection
COPY provision-index.sh /tmp/provision-index.sh
RUN ["/bin/bash", "/tmp/provision-index.sh"]

FROM scratch AS index
COPY --from=collection /tmp/archivebox-index.sqlite3.gz /

FROM erofs AS image
COPY --from=guest / /archivebox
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
