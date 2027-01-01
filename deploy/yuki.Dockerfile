# The image upstream 4.2.1's deployment bundle runs, as its bot and as its manager: the Rust Host,
# yuki-setup, and Python 3.12 with the `yuki` package. deploy/core.Dockerfile stays the Host alone.
#
# The extension sources come in as a named build context. From the root of this repository:
#   docker build -f deploy/yuki.Dockerfile --build-context extensions=<yuki-extensions checkout> \
#     --build-arg YUKI_VERSION=4.2.1 --build-arg VCS_REF=$(git rev-parse HEAD) \
#     -t ghcr.io/yuanyeyoutao/yuki:4.2.1 .
# That tag is upstream's name, for a local install.sh to find. Under which name an image is published
# is the owner's decision; do not push this one.
FROM docker:29.5.2-cli@sha256:9ba8e32bfc35a2c7ae2feb1e3241b2778ae21dee80f4dcd31d04e1cfdea86ea2 AS docker-cli

FROM rust:1.96.0-slim-bookworm@sha256:4732ca96fd086cb9be682050c3f0176288eebaac2b80aa2bcefccfaf198e1950 AS core
RUN apt-get update && apt-get install -y --no-install-recommends g++ && rm -rf /var/lib/apt/lists/*
WORKDIR /src
COPY Cargo.toml Cargo.lock rust-toolchain.toml build.rs ./
COPY sdk/rust/ sdk/rust/
COPY protocol/plugin/ protocol/plugin/
COPY protocol/admin/ protocol/admin/
COPY protocol/baseline-v4/ protocol/baseline-v4/
COPY src/ src/
COPY build/ build/
COPY native/opencc/ native/opencc/
COPY native/vec1/ native/vec1/
COPY migrations/ migrations/
COPY character/SOUL.md character/SOUL.md
COPY config/qq_face_map.json config/qq_face_map.json
RUN cargo fetch --locked
# What the Host reports as its version. Without it the Host says 0.1.0-dev, and `yuki setup verify` refuses it.
ARG YUKI_VERSION=""
ARG VCS_REF=""
RUN YUKI_RELEASE_VERSION="$YUKI_VERSION" YUKI_SERVER_REVISION="$VCS_REF" cargo build --release --locked --offline

FROM rust:1.96.0-slim-bookworm@sha256:4732ca96fd086cb9be682050c3f0176288eebaac2b80aa2bcefccfaf198e1950 AS setup
WORKDIR /src
COPY --from=extensions tools/yuki-setup/ ./
RUN cargo fetch --locked
RUN cargo build --release --locked --offline

FROM python:3.12-slim-trixie@sha256:df5f432ededef71dda688441d1e57f631b2427541ac6cce5cf65da41745d3f76
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
# The Manager writes the environment's firewall and copies its snapshots.
RUN apt-get update \
    && apt-get install -y --no-install-recommends iptables rsync \
    && rm -rf /var/lib/apt/lists/* \
    && groupadd --gid 10001 bot \
    && useradd --uid 10001 --gid bot --home-dir /app --no-create-home bot
COPY --from=docker-cli /usr/local/bin/docker /usr/local/bin/docker
COPY deploy/yuki.requirements.txt /usr/local/share/yuki/requirements.txt
RUN pip install --no-cache-dir --no-deps --only-binary=:all: --require-hashes -r /usr/local/share/yuki/requirements.txt
# What `yuki plugin validate` and `yuki plugin test` load a plugin with.
COPY sdk/plugin-api-10/yuki_plugin_sdk/ /usr/local/lib/python3.12/site-packages/yuki_plugin_sdk/
# One `yuki` package from three sources. The client's __init__ goes last: it carries the version.
COPY sdk/plugin-api-10/yuki/ /usr/local/lib/python3.12/site-packages/yuki/
COPY --from=extensions plugins/env/python/src/yuki/ /usr/local/lib/python3.12/site-packages/yuki/
COPY --from=extensions plugins/client/python/yuki/ /usr/local/lib/python3.12/site-packages/yuki/
# The environment's tools: a plugin of the Host, on the plugin SDK this same source builds the Host with.
COPY sdk/python/yuki_plugin_sdk/ /usr/local/lib/python3.12/site-packages/yuki_plugin_sdk/
COPY --from=extensions plugins/env/python/deploy/yuki-plugins.toml /usr/local/share/yuki/plugins.toml
ENV YUKI_BUNDLED_PLUGINS=/usr/local/share/yuki/plugins.toml
# The memory's own upkeep, the second plugin of that file. start.sh makes its private directory.
COPY --from=extensions plugins/memory-maintenance/python/ /usr/local/share/yuki/memory-maintenance/
ENV YUKI_MEMORY_WORKFLOW_JOBS=/app/data/memory-upkeep
# Files the Manager mounts into the environment, at their repository paths
# (yuki.sandbox.persistent.ENVIRONMENT_FILES).
ENV YUKI_ENVIRONMENT_SOURCE=/app/environment-source
COPY --from=extensions plugins/env/python/src/ /app/environment-source/src/
COPY --from=extensions plugins/env/python/packages/ /app/environment-source/packages/
COPY --from=extensions plugins/env/python/deploy/ /app/environment-source/deploy/
COPY --from=core /src/target/release/yuki-core /usr/local/bin/yuki-core
COPY --from=setup /src/target/release/yuki-setup /usr/local/bin/yuki-setup
COPY character/SOUL.md /usr/local/share/yuki/SOUL.md
COPY deploy/start.sh /app/scripts/start.sh
RUN printf '%s\n' '#!/bin/sh' 'exec yuki-core --data ./data run' > /usr/local/bin/yuki-bot && chmod 755 /usr/local/bin/yuki-bot
COPY LICENSE NOTICE /usr/share/licenses/yuki-core/
COPY native/opencc/LICENSES.txt /usr/share/licenses/yuki-core/OpenCC-LICENSES.txt
WORKDIR /app
RUN printf '#!/bin/sh\nexec python -P -m yuki "$@"\n' > /usr/local/bin/yuki \
    && chmod 755 /usr/local/bin/yuki /app/scripts/start.sh \
    && mkdir -p /app/data /app/character /app/snowluma-data/config
# What Compose, install.sh and deploy/pair.sh import or run by name. An image without one of them does not build.
RUN python -P -c 'from yuki.config import Settings; from yuki.services.client_link import pairing_link; \
import yuki.http_environment, yuki.sandbox.manager, yuki.sandbox.persistent; \
import yuki.plugin_host.loader, yuki_plugin_sdk.testing.contract; \
assert Settings().client_public_url == ""; pairing_link("https://yuki.example", "code")' \
    && python -P -c 'import importlib.util, os, tomllib, yuki.sandbox.host_bridge, yuki.emoji.host_bridge, yuki_plugin_sdk.connection, yuki_plugin_sdk.host; \
bundled = {p["id"]: p for p in tomllib.load(open(os.environ["YUKI_BUNDLED_PLUGINS"], "rb"))["plugins"]}; \
assert set(bundled) == {"env", "memory-upkeep", "stickers"}; \
assert all(os.access(p["program"], os.X_OK) for p in bundled.values()); \
assert all(importlib.util.find_spec(bundled[name]["args"][-1]) for name in ("env", "stickers")); \
assert os.access(bundled["memory-upkeep"]["args"][-1], os.R_OK)' \
    && yuki --help > /dev/null && yuki setup provider-presets > /dev/null && yuki-core --version
ARG YUKI_VERSION=dev
ARG VCS_REF=unknown
LABEL org.opencontainers.image.title="Yuki" \
      org.opencontainers.image.licenses="AGPL-3.0-only" \
      org.opencontainers.image.version="${YUKI_VERSION}" \
      org.opencontainers.image.revision="${VCS_REF}"
EXPOSE 8080
ENTRYPOINT ["/app/scripts/start.sh"]
