ARG BASE_IMAGE=rocker/r-ver:4.6.1
FROM ${BASE_IMAGE} AS build

COPY target-source/ /build/target-source/
COPY diagnostic.c /build/diagnostic.c

RUN gcc -std=c11 -O2 -fno-fast-math -ffp-contract=off \
        -I/build/target-source/src /build/diagnostic.c /build/target-source/src/wbgt.c \
        -lm -o /build/mdljts-wbgt-diagnostics \
    && R CMD INSTALL --preclean /build/target-source \
    && Rscript -e 'stopifnot(identical(as.character(utils::packageVersion("wbgt")), "1.2")); x <- wbgt::wbgt(rep.int(2024L, 2L), rep.int(6L, 2L), rep.int(21L, 2L), rep.int(12L, 2L), rep.int(0L, 2L), rep.int(0L, 2L), rep.int(0L, 2L), rep(23.44, 2L), rep(0, 2L), rep(800, 2L), rep(1010, 2L), rep(35, 2L), rep(60, 2L), rep(1, 2L), rep(2, 2L), rep(0, 2L), rep.int(0L, 2L)); stopifnot(length(x$Twbg) == 2L, length(x$Tg) == 2L, length(x$Tnwb) == 2L, length(x$status) == 2L)' \
    && strip --strip-unneeded /build/mdljts-wbgt-diagnostics

FROM ${BASE_IMAGE}

ARG TARGET_COMMIT
LABEL org.opencontainers.image.title="HeatStressBench mdljts wbgt target"
LABEL org.opencontainers.image.revision="${TARGET_COMMIT}"

COPY adapter-common.R adapter.R adapter-realistic.R adapter-era5.R decomposition-adapter.R adapter-dispatch.sh /opt/
COPY adapter-common.R /opt/mdljts-adapter-common.R
COPY --from=build /build/mdljts-wbgt-diagnostics /opt/mdljts-wbgt-diagnostics
COPY --from=build /usr/local/lib/R/site-library /usr/local/lib/R/site-library

RUN useradd --no-create-home --uid 65532 --shell /usr/sbin/nologin hsb \
    && chmod 0555 /opt/adapter-dispatch.sh /opt/decomposition-adapter.R /opt/mdljts-wbgt-diagnostics \
    && chmod -R a-w /opt /usr/local/lib/R/site-library \
    && chmod -R a+rX /opt /usr/local/lib/R/site-library

ENV LANG=C.UTF-8
ENV TZ=UTC
ENV OMP_NUM_THREADS=1
ENV OPENBLAS_NUM_THREADS=1
ENV HSB_ADAPTER_RUNTIME=r
ENV HSB_ADAPTER_SUFFIX=R
USER 65532:65532
ENTRYPOINT ["/opt/adapter-dispatch.sh"]
