# SPDX-License-Identifier: FSL-1.1-ALv2
# Per-job sandbox image (ADR-0030). Holds no secrets. OpenCode is MIT (anomalyco/opencode); the
# release archive is verified against the checksum pinned in src/opencode_adapter.blood.
# `gh` is a thin fail-closed Python wrapper over the per-attempt GitHub broker (ADR-0041): it
# carries no credential and needs only the injected broker URL/opaque token at runtime.
# The Debian packages (including python3 for running repository tests) come from the live
# trixie archive and are not version pinned.
FROM debian:trixie-slim@sha256:faa19aad47c2bab02ff384beff2e98af8a452d6a089015a639b502e123d48979 AS base
RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates curl git python3 \
    && rm -rf /var/lib/apt/lists/*

FROM base AS opencode
ARG TARGETARCH
RUN set -eu; \
    case "$TARGETARCH" in \
      arm64) name=opencode-linux-arm64; sum=15ed34ebf68256a86b808ccbd99d32e9ab654186487c06d8199acb662edb498a ;; \
      amd64) name=opencode-linux-x64-baseline; sum=da3079ad0a80fa2c4c751ac5a14e1d6f7877f2529cbc417a039fe563e7171c60 ;; \
      *) echo "unsupported architecture: $TARGETARCH" >&2; exit 1 ;; \
    esac; \
    curl -fsSL --proto '=https' --tlsv1.2 -o /tmp/opencode.tar.gz \
      "https://github.com/anomalyco/opencode/releases/download/v2.7.0/$name.tar.gz"; \
    echo "$sum  /tmp/opencode.tar.gz" | sha256sum -c -; \
    tar -xzf /tmp/opencode.tar.gz -C /usr/local/bin opencode; \
    chmod 0755 /usr/local/bin/opencode; \
    test "$(/usr/local/bin/opencode --version)" = "opencode v2.7.0"

FROM base
COPY --from=opencode /usr/local/bin/opencode /usr/local/bin/opencode
COPY sandbox/gh_wrapper.py /usr/local/bin/gh
RUN chmod 0755 /usr/local/bin/gh \
    && ln -s /usr/local/bin/gh /usr/local/bin/weft-gh \
    && useradd --uid 10001 --user-group --create-home --home-dir /home/weft weft \
    && install -d -o weft -g weft /workspace
USER 10001:10001
WORKDIR /workspace
