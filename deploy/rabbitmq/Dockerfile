FROM rabbitmq:4.4.1@sha256:081a2fa04e33290157429b45fd6ec58ac4ed4007d7851fdc33d9d18f626699d7
# The base ships a service manager the broker never runs; the image scan counts every binary in the image.
RUN rm /usr/bin/pebble
# Takes Ubuntu's glibc fix for CVE-2026-136270; drop once the pinned base image carries 2.43-2ubuntu2.8 or later.
RUN apt-get update && apt-get install --only-upgrade --no-install-recommends -y libc6 libc-bin libc-gconv-modules-extra \
    && rm -rf /var/lib/apt/lists/*
USER 999:999
