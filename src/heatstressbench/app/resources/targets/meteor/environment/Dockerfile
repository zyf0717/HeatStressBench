ARG BASE_IMAGE=rocker/r-ver:4.6.1
FROM ${BASE_IMAGE}

ARG TARGET_PACKAGE
ARG TARGET_VERSION
ARG TARGET_SOURCE_SHA256
ARG TARGET_SOURCE_URL
LABEL org.opencontainers.image.title="HeatStressBench meteor target"
LABEL org.opencontainers.image.version="${TARGET_VERSION}"

COPY adapter.R decomposition-adapter.R adapter-dispatch.sh check-composition.R /opt/
RUN cp /opt/adapter.R /opt/adapter-realistic.R \
    && cp /opt/adapter.R /opt/adapter-era5.R \
    && Rscript \
      -e "package <- '${TARGET_PACKAGE}'" \
      -e "target <- '${TARGET_VERSION}'" \
      -e "selected_url <- '${TARGET_SOURCE_URL}'" \
      -e 'source_path <- "/tmp/target.tar.gz"' \
      -e 'filename <- sprintf("%s_%s.tar.gz", package, target)' \
      -e 'urls <- if (nzchar(selected_url)) selected_url else c(sprintf("https://cloud.r-project.org/src/contrib/%s", filename), sprintf("https://cloud.r-project.org/src/contrib/Archive/%s/%s", package, filename))' \
      -e 'downloaded <- FALSE' \
      -e 'for (url in urls) { if (downloaded) break; downloaded <- isTRUE(suppressWarnings(tryCatch(utils::download.file(url, source_path, mode="wb", quiet=TRUE) == 0L, error=function(error) FALSE))) }' \
      -e 'if (!downloaded) stop(sprintf("%s %s is unavailable from CRAN current and archive sources", package, target))' \
    && if [ -n "${TARGET_SOURCE_SHA256}" ]; then echo "${TARGET_SOURCE_SHA256}  /tmp/target.tar.gz" | sha256sum --check --strict -; fi \
    && Rscript \
      -e "package <- '${TARGET_PACKAGE}'" \
      -e "target <- '${TARGET_VERSION}'" \
      -e 'source_path <- "/tmp/target.tar.gz"' \
      -e 'description_dir <- tempfile(); dir.create(description_dir)' \
      -e 'utils::untar(source_path, files=sprintf("%s/DESCRIPTION", package), exdir=description_dir)' \
      -e 'db <- read.dcf(file.path(description_dir, package, "DESCRIPTION")); rownames(db) <- db[, "Package"]' \
      -e 'fields <- intersect(c("Depends", "Imports", "LinkingTo"), colnames(db))' \
      -e 'dependencies <- tools::package_dependencies(package, db=db, which=fields, recursive=FALSE)[[package]]' \
      -e 'dependencies <- setdiff(dependencies, c("R", rownames(installed.packages())))' \
      -e 'if (length(dependencies)) install.packages(dependencies, repos="https://cloud.r-project.org", dependencies=NA)' \
      -e 'install.packages(source_path, repos=NULL, type="source", dependencies=FALSE)' \
      -e 'stopifnot(identical(as.character(utils::packageVersion(package)), gsub("-", ".", target, fixed=TRUE)))' \
    && Rscript --vanilla /opt/check-composition.R \
    && rm /tmp/target.tar.gz \
    && useradd --no-create-home --uid 65532 --shell /usr/sbin/nologin hsb \
    && chmod 0555 /opt/adapter*.R /opt/decomposition-adapter.R /opt/adapter-dispatch.sh \
    && chmod -R a-w /opt /usr/local/lib/R/site-library \
    && chmod -R a+rX /opt /usr/local/lib/R/site-library

ENV LANG=C.UTF-8
ENV TZ=UTC
ENV HSB_ADAPTER_RUNTIME=r
ENV HSB_ADAPTER_SUFFIX=R
USER 65532:65532
ENTRYPOINT ["/opt/adapter-dispatch.sh"]
