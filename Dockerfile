FROM python:3.12-slim

ARG SOURCE_COMMIT=unknown
ARG BUILD_ID=unknown
ARG BUILD_TIMESTAMP=unknown

LABEL org.opencontainers.image.revision="${SOURCE_COMMIT}" \
      org.opencontainers.image.source="https://github.com/affan-csg/Multi_Agents" \
      org.opencontainers.image.created="${BUILD_TIMESTAMP}" \
      com.csg.cloudbuild.id="${BUILD_ID}"

# Playwright drives the headless Chromium the Research Agent uses to read careers pages that are drawn by
# script (Research_Agent/src/csg/js_render.py). The version is pinned so the Python package and the browser
# build it downloads always match; change both together by changing this one value.
ARG PLAYWRIGHT_VERSION=1.66.0

# PLAYWRIGHT_BROWSERS_PATH is where the image keeps its browser: a fixed path outside any home directory,
# so the non-root user finds it whatever HOME a platform sets. It is part of the image, not a deploy setting.
ENV PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    CSG_RUNTIME_DIR=/tmp/csg \
    PLAYWRIGHT_BROWSERS_PATH=/ms-playwright

WORKDIR /app

# Chromium and the system libraries it needs, in their own layer so code changes do not download them again.
# libatomic1 comes first: Playwright's bundled Node, which runs the installer, will not start without it on
# python:3.12-slim. --only-shell installs the headless build only (no full desktop browser).
RUN apt-get update \
    && apt-get install -y --no-install-recommends libatomic1 \
    && pip install --no-cache-dir "playwright==${PLAYWRIGHT_VERSION}" \
    && python -m playwright install --with-deps --only-shell chromium \
    && apt-get clean \
    && rm -rf /var/lib/apt/lists/* \
    && chmod -R a+rX /ms-playwright

COPY Research_Agent ./Research_Agent
COPY Outreach_Agent ./Outreach_Agent
COPY Server ./Server

RUN pip install --no-cache-dir "./Research_Agent[render]" ./Outreach_Agent ./Server "playwright==${PLAYWRIGHT_VERSION}" \
    && groupadd --gid 1000 appuser \
    && useradd --uid 1000 --gid 1000 --create-home --shell /usr/sbin/nologin appuser \
    && mkdir -p /tmp/csg /tmp/csg/cache /tmp/csg/exports \
    && chown -R 1000:1000 /app /tmp/csg

USER appuser

# Fails the build unless the user the services run as can start Chromium and run a page script. The check
# makes no network request: the page is handed to the browser as text and every request it makes is refused.
RUN python -m csg.js_render

EXPOSE 8000

# Railway injects PORT. CSG_API_BASE is derived from it so the internal
# Research/Outreach hand-off URLs target the port this server listens on.
# Cloud Run's dedicated Research worker uses this same image with command
# override `python -m csg.worker` and its own instance-based service settings.
CMD ["sh", "-c", "export CSG_API_BASE=\"http://127.0.0.1:${PORT:-8000}\" && exec python -m uvicorn app:app --app-dir Server --host 0.0.0.0 --port ${PORT:-8000}"]
