ARG BUILDER_IMAGE=gcc:16.2.0
ARG RUNTIME_IMAGE=debian:13.6-slim

FROM ${BUILDER_IMAGE} AS build

COPY target-source/wbgt.c.original /build/wbgt.c.original
COPY adapter.c /build/adapter.c
COPY adapter-realistic.c /build/adapter-realistic.c
COPY decomposition-adapter.c /build/decomposition-adapter.c
COPY native-controls.h /build/native-controls.h

RUN gcc -x c -std=gnu89 -O2 \
        -fno-fast-math -ffp-contract=off -fno-strict-aliasing \
        -Wno-implicit-int -Wno-implicit-function-declaration \
        -Dmain=wbgt_original_demo_main \
        -c /build/wbgt.c.original -o /build/wbgt-target.o \
    && gcc -std=c11 -O2 \
        -fno-fast-math -ffp-contract=off \
        -Wall -Wextra -Werror \
        -c /build/adapter.c -o /build/adapter.o \
    && gcc /build/adapter.o /build/wbgt-target.o -lm \
        -o /build/argonne-liljegren-c-adapter \
    && gcc -std=c11 -O2 \
        -fno-fast-math -ffp-contract=off \
        -Wall -Wextra -Werror \
        -c /build/adapter-realistic.c -o /build/adapter-realistic.o \
    && gcc /build/adapter-realistic.o /build/wbgt-target.o -lm \
        -o /build/argonne-liljegren-c-realistic \
    && gcc -std=c11 -O2 \
        -fno-fast-math -ffp-contract=off \
        -Wall -Wextra -Werror \
        -c /build/decomposition-adapter.c -o /build/decomposition-adapter.o \
    && gcc /build/decomposition-adapter.o /build/wbgt-target.o -lm \
        -o /build/argonne-liljegren-c-decomposition \
    && strip --strip-unneeded /build/argonne-liljegren-c-adapter \
    && strip --strip-unneeded /build/argonne-liljegren-c-realistic \
    && strip --strip-unneeded /build/argonne-liljegren-c-decomposition

FROM ${RUNTIME_IMAGE}

ARG TARGET_COMMIT
ARG SOURCE_BLOB
LABEL org.opencontainers.image.title="HeatStressBench Argonne C v1.1 target"
LABEL org.opencontainers.image.revision="${TARGET_COMMIT}"
LABEL org.opencontainers.image.source-blob="${SOURCE_BLOB}"

COPY --from=build /build/argonne-liljegren-c-adapter /opt/argonne-liljegren-c-adapter
COPY --from=build /build/argonne-liljegren-c-realistic /opt/argonne-liljegren-c-realistic
COPY --from=build /build/argonne-liljegren-c-decomposition /opt/argonne-liljegren-c-decomposition
COPY adapter.sh adapter-realistic.sh adapter-era5.sh adapter-dispatch.sh /opt/

RUN chmod 0555 /opt/argonne-liljegren-c-adapter /opt/argonne-liljegren-c-realistic /opt/argonne-liljegren-c-decomposition /opt/adapter*.sh \
    && chmod a-w /opt

ENV LANG=C.UTF-8
ENV TZ=UTC
ENV HSB_ADAPTER_RUNTIME=shell
ENV HSB_ADAPTER_SUFFIX=sh
USER 65532:65532
ENTRYPOINT ["/opt/adapter-dispatch.sh"]
