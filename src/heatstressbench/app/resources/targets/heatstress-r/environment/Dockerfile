ARG BASE_IMAGE=rocker/r-ver:latest
FROM ${BASE_IMAGE}

ARG TARGET_COMMIT
ARG TARGET_REPOSITORY
LABEL org.opencontainers.image.title="HeatStressBench HeatStressR common-run target"
LABEL org.opencontainers.image.revision="${TARGET_COMMIT}"

COPY adapter-common.R /opt/adapter.R

RUN Rscript -e \
    'install.packages("remotes", repos=getOption("repos"))' \
    && Rscript -e \
    "remotes::install_github('${TARGET_REPOSITORY}@${TARGET_COMMIT}', dependencies=NA, upgrade='never')" \
    && useradd --no-create-home --uid 65532 --shell /usr/sbin/nologin hsb \
    && chmod -R a-w /opt /usr/local/lib/R/site-library \
    && chmod -R a+rX /opt /usr/local/lib/R/site-library

ENV LANG=C.UTF-8
ENV TZ=UTC
ENV OMP_NUM_THREADS=1
ENV OPENBLAS_NUM_THREADS=1
USER 65532:65532
ENTRYPOINT ["Rscript", "--vanilla", "/opt/adapter.R"]
