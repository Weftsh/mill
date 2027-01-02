# SPDX-License-Identifier: FSL-1.1-ALv2
# Worker GitHub broker image (ADR-0041). Build from the repository root:
#   docker build -f broker/github.Dockerfile .
# Holds no secrets; the admin token and the dev-only GitHub credential are supplied at run
# time in the broker process environment only. As with broker/Dockerfile, environment values
# passed with `docker run --env` are visible to `docker inspect`; they must never be baked into
# an image or passed in argv. The Blood installer is checked against the same digest CI pins.
# Debian packages are not version pinned.
FROM debian:trixie-slim@sha256:faa19aad47c2bab02ff384beff2e98af8a452d6a089015a639b502e123d48979 AS build
RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates curl git xz-utils clang lld libc6-dev \
    && rm -rf /var/lib/apt/lists/*
WORKDIR /build
COPY .blood-version ./
RUN set -eu; \
    curl -fsSL --proto '=https' --tlsv1.2 https://blood-lang.org/install.sh -o /tmp/blood-install.sh; \
    echo "cdd8253594d966f67b63d1557c0444bbd19b5d3fd66b6fb05ff68571ceb50c7c  /tmp/blood-install.sh" | sha256sum -c -; \
    sh /tmp/blood-install.sh --version "$(tr -d '[:space:]' < .blood-version)"
COPY package.blood package.lock ./
COPY src ./src
RUN /root/.blood/bin/blood pkg fetch \
    && /root/.blood/bin/blood build mill.github_broker_service.main -o /out/weft-github-broker

FROM debian:trixie-slim@sha256:faa19aad47c2bab02ff384beff2e98af8a452d6a089015a639b502e123d48979
RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates curl \
    && rm -rf /var/lib/apt/lists/* \
    && useradd --uid 10003 --user-group --no-create-home ghbroker
COPY --from=build /out/weft-github-broker /usr/local/bin/weft-github-broker
USER 10003:10003
ENTRYPOINT ["/usr/local/bin/weft-github-broker"]
