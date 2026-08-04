ARG BASE_IMAGE
FROM ${BASE_IMAGE}

ARG TARGET_COMMIT
LABEL org.opencontainers.image.title="HeatStressBench HeatStressR common-run target"
LABEL org.opencontainers.image.revision="${TARGET_COMMIT}"

COPY target-source/ /opt/target/
COPY adapter-common.R /opt/adapter.R

RUN Rscript -e \
    'install.packages(c("assertthat","foreach","doParallel"), repos=getOption("repos"))' \
    && R CMD INSTALL /opt/target \
    && useradd --no-create-home --uid 65532 --shell /usr/sbin/nologin hsb \
    && chmod -R a-w /opt /usr/local/lib/R/site-library \
    && chmod -R a+rX /opt /usr/local/lib/R/site-library

ENV LANG=C.UTF-8
ENV TZ=UTC
ENV OMP_NUM_THREADS=1
ENV OPENBLAS_NUM_THREADS=1
USER 65532:65532
ENTRYPOINT ["Rscript", "--vanilla", "/opt/adapter.R"]
