FROM postgres:19.0-alpine3.24@sha256:cac45fb483caee3668946088a1c0532db89d5285c28dbfeac889b4068296e06f
RUN rm /usr/local/bin/gosu
# Drop each once the pinned base image carries that version or later.
# Alpine's server can fail mid-sync, and apk tries no second server for a package it found in an index.
RUN add() { apk add --no-cache 'libxml2>=2.13.9-r3' 'libssl3>=3.5.9-r2' 'libcrypto3>=3.5.9-r2' 'busybox>=1.37.0-r32' 'busybox-binsh>=1.37.0-r32' 'ssl_client>=1.37.0-r32' 'krb5-libs>=1.22.4-r0'; } \
    && { add || { sed -i 's|//dl-cdn.alpinelinux.org/|//mirrors.edge.kernel.org/|' /etc/apk/repositories && add; }; }
COPY pg_hba.conf /etc/postgresql/pg_hba.conf
USER 70:70
