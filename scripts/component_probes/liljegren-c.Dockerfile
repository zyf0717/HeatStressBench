ARG BUILDER_IMAGE=gcc:latest
ARG RUNTIME_IMAGE=hsb/liljegren-c:decomposition
FROM ${BUILDER_IMAGE} AS build

COPY .hsb/sources/liljegren-c/src/wbgt.c.original /build/wbgt.c.original
COPY src/heatstressbench/app/resources/targets/liljegren-c/adapters/adapter.c /build/adapter.c
COPY scripts/component_probes/liljegren_c.c /build/liljegren_c.c

RUN gcc -x c -std=gnu89 -O2 -march=x86-64 -mtune=generic \
        -fno-fast-math -ffp-contract=off -fno-strict-aliasing \
        -Wno-implicit-int -Wno-implicit-function-declaration \
        -Dmain=wbgt_original_demo_main \
        -c /build/wbgt.c.original -o /build/wbgt-target.o \
    && gcc -std=c11 -O2 -march=x86-64 -mtune=generic \
        -fno-fast-math -ffp-contract=off \
        -Wall -Wextra -Werror \
        -c /build/liljegren_c.c -o /build/probe.o \
    && gcc /build/probe.o /build/wbgt-target.o -lm -o /build/component-probe \
    && strip --strip-unneeded /build/component-probe

FROM ${RUNTIME_IMAGE}
USER root
COPY --from=build /build/component-probe /opt/component-probe
RUN chmod 0555 /opt/component-probe
USER 65532:65532
ENTRYPOINT ["/opt/component-probe"]
