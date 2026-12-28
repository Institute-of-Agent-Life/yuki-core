# Toolchain and pinned public fixtures. The project is streamed to a fresh non-root container.
FROM rust:1.96.0-slim-trixie@sha256:c37af730be4fd8104cbf9aedbd6ab259e51ca2d5437817a0f8680edf66ac6c28 AS rust
FROM python:3.12-slim-trixie@sha256:df5f432ededef71dda688441d1e57f631b2427541ac6cce5cf65da41745d3f76
ENV RUSTUP_HOME=/usr/local/rustup CARGO_HOME=/usr/local/cargo PATH=/usr/local/cargo/bin:$PATH
# CORE-045 replays the original published ARM64 binaries using Docker Desktop's emulation.
RUN set -eux; \
    dpkg --add-architecture arm64; \
    sed -i 's|http://deb.debian.org/|https://mirrors.tuna.tsinghua.edu.cn/|g' /etc/apt/sources.list.d/debian.sources; \
    apt-get -o Acquire::Retries=3 update --error-on=any; \
    apt-get install -y --no-install-recommends ca-certificates curl gcc g++ libc6-dev pkg-config git procps \
        lsof openssh-client libc6:arm64 libgcc-s1:arm64 libstdc++6:arm64; \
    rm -rf /var/lib/apt/lists/*; \
    useradd --uid 1000 --create-home --shell /bin/bash ci
COPY --from=rust /usr/local/cargo /usr/local/cargo
COPY --from=rust /usr/local/rustup /usr/local/rustup
# rustup verifies downloaded components against the manifest in the pinned Rust image.
RUN RUSTUP_DIST_SERVER=https://rsproxy.cn rustup component add rustfmt clippy
USER ci
RUN set -eux; \
    test "$(uname -m)" = x86_64; \
    python3 -c 'import sys; assert sys.version_info[:2] == (3, 12)'; \
    rustc --version | grep '^rustc 1\.96\.0 '; \
    cargo --version | grep '^cargo 1\.96\.0 '; \
    cargo clippy --version; rustfmt --version; \
    /lib/ld-linux-aarch64.so.1 --version
COPY --chown=ci:ci compat/ /opt/yuki-compat/
