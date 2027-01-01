# SPDX-License-Identifier: FSL-1.1-ALv2
# Worker model-credential broker image (ADR-0032). Build from the repository root:
#   docker build -f broker/Dockerfile .
# Holds no secrets; upstream keys and the admin token are supplied at run time. The Blood
# installer is checked against the same digest CI pins. Debian packages are not version pinned.
FROM debian:trixie-slim@sha256:faa19aad47c2bab02ff384beff2e98af8a452d6a089015a639b502e123d48979 AS build
RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates curl git xz-utils clang lld libc6-dev \
    && rm -rf /var/lib/apt/lists/*
WORKDIR /build
COPY .blood-version ./
RUN set -eu; \
    curl -fsSL --proto '=https' --tlsv1.2 https://blood-lang.org/install.sh -o /tmp/blood-install.sh; \
    echo "aa370ee4ec5204e7c76273840e27af55ca55a72f8171f29de323aae0ad6a2a6e  /tmp/blood-install.sh" | sha256sum -c -; \
    sh /tmp/blood-install.sh --version "$(tr -d '[:space:]' < .blood-version)"
COPY package.blood package.lock ./
COPY src ./src
RUN /root/.blood/bin/blood pkg fetch \
    && /root/.blood/bin/blood build mill.model_broker_service.main -o /out/weft-model-broker

FROM debian:trixie-slim@sha256:faa19aad47c2bab02ff384beff2e98af8a452d6a089015a639b502e123d48979
RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates curl \
    && rm -rf /var/lib/apt/lists/* \
    && useradd --uid 10002 --user-group --no-create-home broker \
    && install -d /workspace \
    && install -d -o broker -g broker /var/lib/weft-broker
COPY --from=build /out/weft-model-broker /usr/local/bin/weft-model-broker
USER 10002:10002
ENTRYPOINT ["/usr/local/bin/weft-model-broker"]
