FROM rabbitmq:4.4.1@sha256:081a2fa04e33290157429b45fd6ec58ac4ed4007d7851fdc33d9d18f626699d7
# The base ships a service manager the broker never runs; the image scan counts every binary in the image.
RUN rm /usr/bin/pebble
# Takes Ubuntu's glibc fix for CVE-2026-136270; drop once the pinned base image carries 2.43-2ubuntu2.8 or later.
# The security host is fast but can fail mid-sync; the dated snapshot never changes but is slow, so it is the fallback.
RUN upgrade_glibc_from() { \
        echo "deb [signed-by=/usr/share/keyrings/ubuntu-archive-keyring.gpg] $1 resolute-security main" >/tmp/glibc.list \
        && apt="apt-get -o Dir::Etc::SourceList=/tmp/glibc.list -o Dir::Etc::SourceParts=/dev/null -o Acquire::Retries=$2" \
        && $apt update --error-on=any \
        && $apt install --only-upgrade --no-install-recommends -y libc6 libc-bin libc-gconv-modules-extra; \
    } \
    && { upgrade_glibc_from https://security.ubuntu.com/ubuntu 3 \
        || upgrade_glibc_from https://snapshot.ubuntu.com/ubuntu/20261209T000000Z 8; } \
    && rm -rf /var/lib/apt/lists/* /tmp/glibc.list
USER 999:999
