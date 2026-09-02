ARG BASE_IMAGE=rocker/r-ver:4.6.1
FROM ${BASE_IMAGE}

ARG TARGET_COMMIT
LABEL org.opencontainers.image.title="HeatStressBench HeatStress target"
LABEL org.opencontainers.image.revision="${TARGET_COMMIT}"

COPY adapter.R adapter-realistic.R adapter-era5.R performance-kernel.R check-performance-kernel.R decomposition-adapter.R adapter-dispatch.sh /opt/
COPY target-source/ /build/target-source/

RUN Rscript -e \
    'install.packages(c("assertthat", "magrittr"), repos=getOption("repos"), dependencies=NA)' \
    && R CMD INSTALL /build/target-source \
    && Rscript --vanilla /opt/check-performance-kernel.R \
    && rm -rf /build/target-source \
    && useradd --no-create-home --uid 65532 --shell /usr/sbin/nologin hsb \
    && chmod 0555 /opt/adapter-dispatch.sh /opt/decomposition-adapter.R \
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
