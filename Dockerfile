# syntax=docker/dockerfile:1@sha256:4edf897a3ffa55b89f906fc8cc78afdb3f1834cc9c7083565e611a8a7d5fe99e
FROM ghcr.io/astral-sh/uv:0.13.10@sha256:a3ea1357342c1a4bf9a0c53a3deb1b55379aefa037338d8113d5771efa01774f AS uv
FROM python:3.15.2-slim-trixie@sha256:08a4c22c92b79ec821a7ad49768480039ee5b7accac3955228e75366e30abc8e AS base
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 \
    PATH="/app/.venv/bin:$PATH" \
    DJANGO_SETTINGS_MODULE=pyracast.production \
    PYRACAST_DEBUG=0 PYRACAST_STATIC_ROOT=/app/staticfiles
WORKDIR /app

FROM base AS build
COPY --from=uv /uv /usr/local/bin/uv
ENV UV_PYTHON_DOWNLOADS=never UV_LINK_MODE=copy UV_COMPILE_BYTECODE=1
# Debian's mirror can fail mid-sync; its archive keeps every day but is slow, so the archive is the fallback.
RUN install() { apt-get update --error-on=any && apt-get install --no-install-recommends -y build-essential gettext; } \
    && { install || { sed -i "s|//deb.debian.org/\([a-z-]*\)|//snapshot.debian.org/archive/\1/$(date -u +%Y%m%dT%H%M%SZ)|" /etc/apt/sources.list.d/debian.sources && install; }; } \
    && rm -rf /var/lib/apt/lists/*
COPY pyproject.toml uv.lock README.md ./
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --locked --no-dev --no-install-project --no-editable
COPY src ./src
# The project is not installed yet, so compilemessages runs without settings and walks src for catalogs.
RUN cd src && env -u DJANGO_SETTINGS_MODULE python -m django compilemessages
RUN --mount=type=cache,target=/root/.cache/uv uv sync --locked --no-dev --no-editable
RUN PYRACAST_SECRET_KEY=build-only-not-a-runtime-secret \
    PYRACAST_PUBLIC_ORIGIN=https://build.invalid pyracast collectstatic --noinput

FROM base AS runtime-python
RUN upgrade() { apt-get update --error-on=any && apt-get upgrade --no-install-recommends -y; } \
    && { upgrade || { sed -i "s|//deb.debian.org/\([a-z-]*\)|//snapshot.debian.org/archive/\1/$(date -u +%Y%m%dT%H%M%SZ)|" /etc/apt/sources.list.d/debian.sources && upgrade; }; } \
    && mkdir -p /runtime/usr/local/bin /runtime/usr/local/lib /runtime/usr/lib/x86_64-linux-gnu /runtime/var/lib/dpkg/status.d \
    && cp -a /usr/local/bin/python3.15 /runtime/usr/local/bin/ \
    && ln -s python3.15 /runtime/usr/local/bin/python3 \
    && ln -s python3.15 /runtime/usr/local/bin/python \
    && cp -a /usr/local/lib/libpython3.15.so.1.0 /usr/local/lib/python3.15 /runtime/usr/local/lib/ \
    && rm -rf /runtime/usr/local/lib/python3.15/site-packages /runtime/usr/local/lib/python3.15/ensurepip \
      /runtime/usr/local/lib/python3.15/idlelib /runtime/usr/local/lib/python3.15/sqlite3 \
      /runtime/usr/local/lib/python3.15/tkinter /runtime/usr/local/lib/python3.15/curses \
      /runtime/usr/local/lib/python3.15/dbm \
    && rm -f /runtime/usr/local/lib/python3.15/lib-dynload/_sqlite3*.so \
      /runtime/usr/local/lib/python3.15/lib-dynload/readline*.so \
      /runtime/usr/local/lib/python3.15/lib-dynload/_curses*.so \
      /runtime/usr/local/lib/python3.15/lib-dynload/_tkinter*.so \
      /runtime/usr/local/lib/python3.15/lib-dynload/_dbm*.so \
      /runtime/usr/local/lib/python3.15/lib-dynload/_gdbm*.so \
      /runtime/usr/local/lib/python3.15/lib-dynload/_uuid*.so \
    && python -m compileall -q -j 0 -s /runtime --invalidation-mode unchecked-hash /runtime/usr/local/lib/python3.15 \
    && cp -L /usr/lib/x86_64-linux-gnu/libbz2.so.1.0 /usr/lib/x86_64-linux-gnu/liblzma.so.5 \
      /usr/lib/x86_64-linux-gnu/libffi.so.8 /usr/lib/x86_64-linux-gnu/libmpdec.so.4 /runtime/usr/lib/x86_64-linux-gnu/ \
    && for package in libbz2-1.0 liblzma5 libffi8 libmpdec4; do \
      dpkg-query --status "$package" > "/runtime/var/lib/dpkg/status.d/$package"; \
      mkdir -p "/runtime/usr/share/doc/$package"; \
      cp -L "/usr/share/doc/$package/copyright" "/runtime/usr/share/doc/$package/"; \
      done

FROM gcr.io/distroless/cc-debian13:nonroot@sha256:147226966a55b5d45e282d5c504872f2b0abcc2ef2a3a7eba44f8e175f872bdd AS runtime
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 \
    PATH="/app/.venv/bin:/usr/local/bin:$PATH" LD_LIBRARY_PATH=/usr/local/lib \
    DJANGO_SETTINGS_MODULE=pyracast.production \
    PYRACAST_DEBUG=0 PYRACAST_STATIC_ROOT=/app/staticfiles
WORKDIR /app
COPY --from=runtime-python /runtime/ /
COPY --from=build /app/.venv /app/.venv
COPY --from=build /app/staticfiles /app/staticfiles
COPY deploy/gunicorn_conf.py /app/gunicorn.conf.py
USER 65532:65532
EXPOSE 8000
STOPSIGNAL SIGTERM
CMD ["gunicorn", "--config", "/app/gunicorn.conf.py", "pyracast.wsgi:application"]
