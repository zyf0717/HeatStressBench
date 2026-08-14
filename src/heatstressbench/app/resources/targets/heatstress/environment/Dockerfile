ARG BASE_IMAGE=rocker/r-ver:latest
FROM ${BASE_IMAGE}

ARG TARGET_COMMIT
ARG TARGET_REPOSITORY
LABEL org.opencontainers.image.title="HeatStressBench HeatStress target"
LABEL org.opencontainers.image.revision="${TARGET_COMMIT}"

COPY adapter.R adapter-realistic.R adapter-era5.R decomposition-adapter.R adapter-dispatch.sh /opt/

RUN Rscript -e \
    'install.packages(c("assertthat", "remotes"), repos=getOption("repos"))' \
    && Rscript -e \
    "remotes::install_github('${TARGET_REPOSITORY}@${TARGET_COMMIT}', dependencies=NA, upgrade='never')" \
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
