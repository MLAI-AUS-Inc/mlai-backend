ARG GO_IMAGE=golang:1.27-alpine3.23@sha256:d9e2f2f07b10cc922da3e80e035c3058810b328d5aef82d2c63680967c5e2ec9
ARG RUNTIME_IMAGE=alpine:3.23@sha256:fd791d74b68913cbb027c6546007b3f0d3bc45125f797758156952bc2d6daf40

FROM ${GO_IMAGE} AS builder
ENV CGO_ENABLED=1 GOTOOLCHAIN=local
RUN apk add --no-cache git ca-certificates build-base
WORKDIR /build
COPY --from=dots-source /go.mod /go.sum ./
RUN go mod download
COPY --from=dots-source /build.sh ./
COPY --from=dots-source /cmd ./cmd
COPY --from=dots-source /pkg ./pkg
COPY presentation.patch ./
RUN git apply --check presentation.patch && git apply presentation.patch
COPY mlai_presentation*.go ./pkg/connector/
RUN go test -tags goolm ./pkg/connector -run TestMLAIPresentation
ARG CI_COMMIT_SHA=da9c02a59766-presentation1
ARG CI_COMMIT_TAG=unknown
ARG CI_BUILD_TIME
# Retain the complete pinned source and build inputs for this modified distribution.
COPY --from=dots-source / /source/upstream/
COPY . /source/mlai/
RUN tar -czf /tmp/chatgpt-dots-source.tar.gz -C /source upstream mlai
RUN sh ./build.sh && ./chatgpt-dots --version

FROM ${RUNTIME_IMAGE} AS runtime
LABEL org.opencontainers.image.source="https://github.com/beeper/chatgpt-dots" \
      org.opencontainers.image.revision="da9c02a59766a916130a96b79bfe76dbc5b344d4-presentation1" \
      org.opencontainers.image.licenses="AGPL-3.0-only" \
      au.mlai.corresponding-source="/usr/share/licenses/chatgpt-dots/chatgpt-dots-source.tar.gz"
ENV UID=1337 GID=1337
RUN apk add --no-cache su-exec ca-certificates libheif-tools
COPY --from=builder --chmod=0755 /build/chatgpt-dots /usr/bin/chatgpt-dots
COPY --from=dots-source --chmod=0755 /docker-run.sh /docker-run.sh
COPY --from=dots-source /LICENSE /THIRD_PARTY_NOTICES.md /THIRD_PARTY_LICENSES.txt /usr/share/licenses/chatgpt-dots/
COPY --from=builder /tmp/chatgpt-dots-source.tar.gz /usr/share/licenses/chatgpt-dots/
WORKDIR /data
VOLUME /data
ENTRYPOINT ["/docker-run.sh"]
