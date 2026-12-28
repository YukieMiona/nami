# Pinned by digest so rebuilds use the same base layers. To pick up base-image
# security fixes, pull python:3.15-slim and update the digest here.
#
# Stages: `miuix` (the bundle of the control app, web-miuix/), `ffmpeg` (ffmpeg and its libraries),
# `runtime` (the system packages and requirements.txt), `test` (the test image), and the last stage
# (the production image).
# `docker build .` builds the production image.
# The test image: docker build --target test -t nami-dev:local .  (tests/README.md, "The test image")
# The control app (web-miuix/, Kotlin/Wasm). Gradle needs about 3 GB of memory. The first build downloads
# Gradle, the Kotlin and Compose libraries, the font MiSans and Fluent UI Emoji, and makes the emoji font (about
# 11 minutes with 8 cores). The fonts have a layer of their own, so a change of the app does not make them again.
# The bundle is the same for each platform, so this stage runs on the platform of the builder.
FROM --platform=$BUILDPLATFORM eclipse-temurin:25-jdk@sha256:a3004be8af9de358fb952d3535a3c3475d16d32430b9dff29f91a6fb8f9c8677 AS miuix
RUN apt-get update \
    && apt-get install -y --no-install-recommends python3 python3-venv unzip curl \
    && rm -rf /var/lib/apt/lists/*
WORKDIR /build
COPY web-miuix/build.sh web-miuix/
COPY web-miuix/emoji web-miuix/emoji
RUN bash web-miuix/build.sh /build/cache fonts
COPY web-miuix web-miuix
RUN bash web-miuix/build.sh /build/cache \
    && mkdir /bundle \
    && cp -r web-miuix/build/dist/wasmJs/productionExecutable/. /bundle/ \
    && find /bundle -name '*.map' -delete

FROM python:3.15-slim@sha256:0f67aa500f18586fe4e9bb124c4431661e28e5254fddab76027fc8b8fc751b8a AS base

# ffmpeg, ffprobe and the libraries that they link, in /out. The package of Debian also brings the drivers of
# graphics cards and a compiler library (libLLVM, libgallium, libz3): more than half of its size, and the two
# programs do not link them.
FROM base AS ffmpeg
ARG WITH_FFMPEG=1
RUN set -eu; mkdir /out; [ "$WITH_FFMPEG" = "1" ] || exit 0; \
    find /usr | sort > /tmp/base; \
    apt-get update; \
    apt-get install -y --no-install-recommends ffmpeg; \
    for file in /usr/bin/ffmpeg /usr/bin/ffprobe $(ldd /usr/bin/ffmpeg /usr/bin/ffprobe | grep -oE '/[^ ]+\.so[^ ]*' | sort -u); do \
        path="$(readlink -f "$(dirname "$file")")/$(basename "$file")"; \
        grep -qxF "$path" /tmp/base && continue; \
        mkdir -p "/out$(dirname "$path")"; \
        cp -L "$file" "/out$path"; \
    done

FROM base AS runtime

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    TZ=UTC

WORKDIR /app

# Slices animated or video WebM stickers into contact-sheet frames for vision processing.
# It also cuts the video of a linked page (WATCH_LINKS_ENABLED) and reads voice messages. Build with
# --build-arg WITH_FFMPEG=0 to leave it out: the image is about 200 MB smaller, and
# those features log a warning and fall back (the bot starts and runs without ffmpeg).
COPY --from=ffmpeg /out/ /
# A library that is missing stops the build here.
RUN [ ! -e /usr/bin/ffmpeg ] || { ffmpeg -version && ffprobe -version; } > /dev/null

# The adb client for her phone turn (PHONE_ENABLED; about 8 MB). The phone is reached through a tunnel
# on the host (PHONE_ADB_SERIAL). Build with --build-arg WITH_ADB=0 to leave it out: the phone turn is then off.
ARG WITH_ADB=1
RUN if [ "$WITH_ADB" = "1" ]; then \
        apt-get update \
        && apt-get install -y --no-install-recommends adb \
        && rm -rf /var/lib/apt/lists/*; \
    fi

COPY requirements/requirements.txt requirements/requirements-lock.txt ./
RUN pip install --no-cache-dir -r requirements.txt -c requirements-lock.txt

# The test image: the runtime above, the tools of requirements-dev.txt (pytest, ruff) and git.
# It has no code: mount the checkout at /app (docker run -v "$PWD:/app" -w /app nami-dev:local ...).
# It runs as root, so a run can write its sandbox folders in the mounted checkout.
FROM runtime AS test
RUN apt-get update \
    && apt-get install -y --no-install-recommends git \
    && rm -rf /var/lib/apt/lists/*
COPY requirements/requirements-dev.txt ./
RUN pip install --no-cache-dir -r requirements-dev.txt -c requirements-lock.txt

FROM runtime

# The commit of the code, for the Status tab of the control app. The deploy gives it
# (--build-arg NAMI_REVISION=<sha>); an image built without it shows no commit.
ARG NAMI_REVISION=""
ENV NAMI_REVISION=$NAMI_REVISION

COPY app ./app
COPY --from=miuix /bundle ./app/web/miuix
COPY locales ./locales
COPY prompts ./prompts
COPY docker-compose.yml ./

RUN useradd --create-home --uid 10001 bot \
    && mkdir -p /data \
    && chown -R bot:bot /data /app

USER bot
VOLUME ["/data"]

# Periodically checks the heartbeat file to ensure polling health.
HEALTHCHECK --interval=60s --timeout=10s --start-period=60s --retries=2 \
    CMD python -c "import os,sys,time; p='/data/heartbeat'; sys.exit(0 if os.path.exists(p) and time.time()-os.path.getmtime(p) < 180 else 1)"

# Long polling mode: runs client loop without binding inbound network ports.
CMD ["python", "-m", "app.main"]
