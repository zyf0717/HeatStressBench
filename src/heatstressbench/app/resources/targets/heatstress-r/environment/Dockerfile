ARG BASE_IMAGE=rocker/r-ver:latest
FROM ${BASE_IMAGE}

ARG TARGET_PACKAGE
ARG TARGET_VERSION
ARG TARGET_SOURCE_SHA256
ARG TARGET_SOURCE_URL
ARG TARGET_REPOSITORIES
LABEL org.opencontainers.image.title="HeatStressBench HeatStressR common-run target"
LABEL org.opencontainers.image.version="${TARGET_VERSION}"

COPY adapter-common.R /opt/adapter.R
COPY adapter-realistic.R adapter-era5.R decomposition-adapter.R adapter-dispatch.sh /opt/

RUN Rscript \
    -e "package <- '${TARGET_PACKAGE}'" \
    -e "target <- '${TARGET_VERSION}'" \
    -e "selected_url <- '${TARGET_SOURCE_URL}'" \
    -e "repositories <- strsplit('${TARGET_REPOSITORIES}', ',', fixed=TRUE)[[1]]" \
    -e 'source_path <- "/tmp/target.tar.gz"' \
    -e 'filename <- sprintf("%s_%s.tar.gz", package, target)' \
    -e 'urls <- if (nzchar(selected_url)) selected_url else c(sprintf("%s/src/contrib/%s", repositories[[1]], filename), sprintf("%s/src/contrib/Archive/%s/%s", repositories[[1]], package, filename), vapply(repositories[-1], function(repository) sprintf("%s/src/contrib/%s", repository, filename), character(1)))' \
    -e 'downloaded <- FALSE' \
    -e 'for (url in urls) { if (downloaded) break; downloaded <- isTRUE(suppressWarnings(tryCatch(utils::download.file(url, source_path, mode="wb", quiet=TRUE) == 0L, error=function(error) FALSE))) }' \
    -e 'if (!downloaded) stop(sprintf("%s %s is unavailable from configured R repositories", package, target))' \
    && if [ -n "${TARGET_SOURCE_SHA256}" ]; then echo "${TARGET_SOURCE_SHA256}  /tmp/target.tar.gz" | sha256sum --check --strict -; fi \
    && Rscript \
    -e "package <- '${TARGET_PACKAGE}'" \
    -e "target <- '${TARGET_VERSION}'" \
    -e "repositories <- strsplit('${TARGET_REPOSITORIES}', ',', fixed=TRUE)[[1]]" \
    -e 'source_path <- "/tmp/target.tar.gz"' \
    -e 'description_dir <- tempfile()' \
    -e 'dir.create(description_dir)' \
    -e 'utils::untar(source_path, files=sprintf("%s/DESCRIPTION", package), exdir=description_dir)' \
    -e 'db <- read.dcf(file.path(description_dir, package, "DESCRIPTION"))' \
    -e 'rownames(db) <- db[, "Package"]' \
    -e 'fields <- intersect(c("Depends", "Imports", "LinkingTo"), colnames(db))' \
    -e 'dependencies <- tools::package_dependencies(package, db=db, which=fields, recursive=FALSE)[[package]]' \
    -e 'dependencies <- setdiff(dependencies, c("R", rownames(installed.packages())))' \
    -e 'if (length(dependencies)) install.packages(dependencies, repos=repositories, dependencies=NA)' \
    -e 'install.packages(source_path, repos=NULL, type="source", dependencies=FALSE)' \
    -e 'stopifnot(identical(as.character(utils::packageVersion(package)), target))' \
    && rm /tmp/target.tar.gz \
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
