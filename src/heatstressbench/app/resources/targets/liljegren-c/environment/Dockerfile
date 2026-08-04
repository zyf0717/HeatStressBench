ARG BUILDER_IMAGE=gcc:latest
ARG RUNTIME_IMAGE=debian:stable-slim

FROM ${BUILDER_IMAGE} AS build

COPY target-source/wbgt.c.original /build/wbgt.c.original
COPY adapter.c /build/adapter.c

RUN gcc -x c -std=gnu89 -O2 -march=x86-64 -mtune=generic \
        -fno-fast-math -ffp-contract=off -fno-strict-aliasing \
        -Wno-implicit-int -Wno-implicit-function-declaration \
        -Dmain=wbgt_original_demo_main \
        -c /build/wbgt.c.original -o /build/wbgt-target.o \
    && gcc -std=c11 -O2 -march=x86-64 -mtune=generic \
        -fno-fast-math -ffp-contract=off \
        -Wall -Wextra -Werror \
        -c /build/adapter.c -o /build/adapter.o \
    && gcc /build/adapter.o /build/wbgt-target.o -lm \
        -o /build/liljegren-c-adapter \
    && strip --strip-unneeded /build/liljegren-c-adapter

FROM ${RUNTIME_IMAGE}

ARG TARGET_COMMIT
ARG SOURCE_BLOB
LABEL org.opencontainers.image.title="HeatStressBench Liljegren C v1.1 target"
LABEL org.opencontainers.image.revision="${TARGET_COMMIT}"
LABEL org.opencontainers.image.source-blob="${SOURCE_BLOB}"

COPY --from=build /build/liljegren-c-adapter /opt/liljegren-c-adapter
COPY adapter.sh /opt/adapter.sh

RUN chmod 0555 /opt/liljegren-c-adapter /opt/adapter.sh \
    && chmod a-w /opt

ENV LANG=C.UTF-8
ENV TZ=UTC
USER 65532:65532
ENTRYPOINT ["/opt/adapter.sh"]
