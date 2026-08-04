ARG BASE_IMAGE
FROM ${BASE_IMAGE}

ARG TARGET_COMMIT
LABEL org.opencontainers.image.title="HeatStressBench HeatStress.jl v0.3.2 target"
LABEL org.opencontainers.image.revision="${TARGET_COMMIT}"

COPY target-source/ /opt/target/
COPY Project.toml Manifest.toml /opt/environment/
COPY adapter.jl /opt/adapter.jl

ENV JULIA_DEPOT_PATH=/opt/julia-depot
RUN mkdir -p "${JULIA_DEPOT_PATH}" \
    && julia --project=/opt/environment -e \
    'using Pkg; Pkg.instantiate(); Pkg.precompile()' \
    && useradd --no-create-home --uid 65532 --shell /usr/sbin/nologin hsb \
    && chmod -R a-w /opt \
    && chmod -R a+rX /opt

ENV JULIA_NUM_THREADS=1
ENV LANG=C.UTF-8
ENV TZ=UTC
USER 65532:65532
ENTRYPOINT ["julia", "--startup-file=no", "--project=/opt/environment", "/opt/adapter.jl"]
