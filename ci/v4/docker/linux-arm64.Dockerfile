# The toolchain the Mac's linux-aarch64 platform runs yuki-core's cards with, in Docker: Python 3.12 and
# Rust 1.96.0 on Debian trixie slim, whose glibc 2.41 meets the 2.39 ci/compat-lock.json requires, and the
# system packages the cards call. It holds no secret and no host path: a run bind-mounts its source and its
# env root (ci/windows.py --linux-arm64). ci/v4/docker/image.py makes it as
# yuki-v41/linux-arm64:<the first 12 hex of this file's SHA-256>.
FROM python:3.12-slim-trixie@sha256:d85015f061f0c189e6cc615135bf107d344b9eedcfaaf9d13c45aca0377c6a35
ENV RUSTUP_HOME=/usr/local/rustup CARGO_HOME=/usr/local/cargo PATH=/usr/local/cargo/bin:$PATH
RUN set -eux; \
    apt-get update; \
    apt-get install -y --no-install-recommends ca-certificates curl gcc g++ libc6-dev pkg-config git procps lsof \
        openssh-client; \
    rm -rf /var/lib/apt/lists/*; \
    curl --proto '=https' --tlsv1.2 -fsSo /tmp/rustup-init \
        https://static.rust-lang.org/rustup/archive/1.29.3/aarch64-unknown-linux-gnu/rustup-init; \
    echo '9f608c142e0e38a78957d0661ba1dfaf0b6fb37184cfaa4b9a0aa57af6184282  /tmp/rustup-init' | sha256sum -c -; \
    chmod +x /tmp/rustup-init; \
    /tmp/rustup-init -y --no-modify-path --profile minimal --default-toolchain 1.96.0 -c rustfmt -c clippy; \
    rm -rf /tmp/rustup-init "$RUSTUP_HOME/downloads" "$RUSTUP_HOME/tmp" "$CARGO_HOME/registry"; \
    useradd --uid 1000 --create-home --shell /bin/bash ci; \
    python3 --version; rustc --version; cargo clippy --version; rustfmt --version
# The cards' permission checks hold only for a user without root's override.
USER ci
