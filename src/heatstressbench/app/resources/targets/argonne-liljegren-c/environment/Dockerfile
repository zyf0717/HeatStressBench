ARG BUILDER_IMAGE=gcc:16.2.0
ARG RUNTIME_IMAGE=debian:13.6-slim

FROM ${BUILDER_IMAGE} AS build

COPY target-source/wbgt.c.original /build/wbgt.c.original
COPY adapter.c runner.c runner.h /build/

RUN gcc -x c -std=gnu89 -O2 \
        -fno-fast-math -ffp-contract=off -fno-strict-aliasing \
        -Wno-implicit-int -Wno-implicit-function-declaration \
        -Dmain=wbgt_original_demo_main \
        -c /build/wbgt.c.original -o /build/wbgt-target.o \
    && gcc -std=c11 -O2 \
        -fno-fast-math -ffp-contract=off \
        -Wall -Wextra -Werror \
        -c /build/adapter.c -o /build/adapter.o \
    && gcc -std=c11 -O2 -fno-fast-math -ffp-contract=off \
        -Wall -Wextra -Werror -c /build/runner.c -o /build/runner.o \
    && gcc /build/adapter.o /build/runner.o /build/wbgt-target.o -lm -o /build/adapter \
    && strip --strip-unneeded /build/adapter

FROM ${RUNTIME_IMAGE}

ARG TARGET_COMMIT
ARG SOURCE_BLOB
LABEL org.opencontainers.image.title="HeatStressBench Argonne C v1.1 target"
LABEL org.opencontainers.image.revision="${TARGET_COMMIT}"
LABEL org.opencontainers.image.source-blob="${SOURCE_BLOB}"

COPY --from=build /build/adapter /opt/adapter
COPY adapter-dispatch.sh /opt/

RUN chmod 0555 /opt/adapter /opt/adapter-dispatch.sh \
    && chmod a-w /opt

ENV LANG=C.UTF-8
ENV TZ=UTC
ENV HSB_ADAPTER_RUNTIME=shell
USER 65532:65532
ENTRYPOINT ["/opt/adapter-dispatch.sh"]
