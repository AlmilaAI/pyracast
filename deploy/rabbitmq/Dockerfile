FROM rabbitmq:4.4.1@sha256:081a2fa04e33290157429b45fd6ec58ac4ed4007d7851fdc33d9d18f626699d7
# The base ships a service manager the broker never runs; the image scan counts every binary in the image.
RUN rm /usr/bin/pebble
# Takes Ubuntu's glibc fix (CVE-2026-136270) and shadow fix (CVE-2026-150246); drop each once the pinned base image
# carries glibc 2.43-2ubuntu2.8, respectively shadow 1:4.17.4-2ubuntu3.2, or later.
# The security host is fast but can fail mid-sync; the dated snapshot never changes but is slow, so it is the fallback.
RUN upgrade_from() { \
        echo "deb [signed-by=/usr/share/keyrings/ubuntu-archive-keyring.gpg] $1 resolute-security main" >/tmp/security.list \
        && apt="apt-get -o Dir::Etc::SourceList=/tmp/security.list -o Dir::Etc::SourceParts=/dev/null -o Acquire::Retries=$2" \
        && $apt update --error-on=any \
        && $apt install --only-upgrade --no-install-recommends -y libc6 libc-bin libc-gconv-modules-extra passwd login.defs; \
    } \
    && { upgrade_from https://security.ubuntu.com/ubuntu 3 \
        || upgrade_from https://snapshot.ubuntu.com/ubuntu/20261217T033500Z 8; } \
    && rm -rf /var/lib/apt/lists/* /tmp/security.list
USER 999:999
