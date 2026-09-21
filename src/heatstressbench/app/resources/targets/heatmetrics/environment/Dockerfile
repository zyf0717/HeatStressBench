ARG BASE_IMAGE=rocker/r-ver:4.6.1
FROM ${BASE_IMAGE}

ARG TARGET_PACKAGE
ARG TARGET_VERSION
ARG TARGET_SOURCE_SHA256
ARG TARGET_SOURCE_URL
LABEL org.opencontainers.image.title="HeatStressBench heatmetrics target"
LABEL org.opencontainers.image.version="${TARGET_VERSION}"

COPY check-composition.R /opt/check-composition.R
RUN Rscript \
      -e "url <- '${TARGET_SOURCE_URL}'" \
      -e 'download.file(url, "/tmp/target.tar.gz", mode="wb", quiet=TRUE)' \
    && echo "${TARGET_SOURCE_SHA256}  /tmp/target.tar.gz" | sha256sum --check --strict - \
    && Rscript \
      -e "package <- '${TARGET_PACKAGE}'" \
      -e "target <- '${TARGET_VERSION}'" \
      -e 'install.packages("/tmp/target.tar.gz", repos=NULL, type="source", dependencies=FALSE)' \
      -e 'stopifnot(identical(as.character(utils::packageVersion(package)), target))' \
    && Rscript --vanilla /opt/check-composition.R \
    && rm /tmp/target.tar.gz \
    && useradd --no-create-home --uid 65532 --shell /usr/sbin/nologin hsb \
    && chmod -R a-w /usr/local/lib/R/site-library

COPY adapter.R runner.R adapter-dispatch.sh /opt/
RUN chmod 0555 /opt/adapter.R /opt/runner.R /opt/adapter-dispatch.sh /opt/check-composition.R \
    && chmod a-w /opt

ENV LANG=C.UTF-8
ENV TZ=UTC
ENV HSB_ADAPTER_RUNTIME=r
USER 65532:65532
ENTRYPOINT ["/opt/adapter-dispatch.sh"]
