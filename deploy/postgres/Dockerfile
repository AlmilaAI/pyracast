FROM postgres:19.0-alpine3.24@sha256:aa5f1dbf672ed8bedc75f350272ce9614808adb0891aeed17ddcc7178b210cb4
RUN rm /usr/local/bin/gosu
# Drop each once the pinned base image carries that version or later.
# Alpine's server can fail mid-sync, and apk tries no second server for a package it found in an index.
RUN add() { apk add --no-cache 'busybox>=1.37.0-r32' 'busybox-binsh>=1.37.0-r32' 'ssl_client>=1.37.0-r32'; } \
    && { add || { sed -i 's|//dl-cdn.alpinelinux.org/|//mirrors.edge.kernel.org/|' /etc/apk/repositories && add; }; }
COPY pg_hba.conf /etc/postgresql/pg_hba.conf
USER 70:70
