ARG BASE_IMAGE=rocker/r-ver:latest
FROM ${BASE_IMAGE}

ARG TARGET_PACKAGE
ARG TARGET_VERSION
LABEL org.opencontainers.image.title="HeatStressBench HeatStressR common-run target"
LABEL org.opencontainers.image.version="${TARGET_VERSION}"

COPY adapter-common.R /opt/adapter.R

RUN Rscript \
    -e "package <- '${TARGET_PACKAGE}'" \
    -e "target <- '${TARGET_VERSION}'" \
    -e 'cran <- "https://cloud.r-project.org"' \
    -e 'universe <- "https://zyf0717.r-universe.dev"' \
    -e 'cran_index <- available.packages(repos=cran)' \
    -e 'universe_index <- available.packages(repos=universe)' \
    -e 'has_target <- function(index) package %in% rownames(index) && identical(index[package, "Version"], target)' \
    -e 'repository <- if (has_target(cran_index)) cran else if (has_target(universe_index)) universe else stop(sprintf("%s %s is unavailable from CRAN and r-universe", package, target))' \
    -e 'index <- if (identical(repository, cran)) cran_index else universe_index' \
    -e 'dependencies <- tools::package_dependencies(package, db=index, recursive=FALSE)[[package]]' \
    -e 'dependencies <- setdiff(dependencies, rownames(installed.packages()))' \
    -e 'if (length(dependencies)) install.packages(dependencies, repos=cran, dependencies=NA)' \
    -e 'install.packages(package, repos=repository, dependencies=FALSE)' \
    -e 'stopifnot(identical(as.character(utils::packageVersion(package)), target))' \
    && useradd --no-create-home --uid 65532 --shell /usr/sbin/nologin hsb \
    && chmod -R a-w /opt /usr/local/lib/R/site-library \
    && chmod -R a+rX /opt /usr/local/lib/R/site-library

ENV LANG=C.UTF-8
ENV TZ=UTC
ENV OMP_NUM_THREADS=1
ENV OPENBLAS_NUM_THREADS=1
USER 65532:65532
ENTRYPOINT ["Rscript", "--vanilla", "/opt/adapter.R"]
