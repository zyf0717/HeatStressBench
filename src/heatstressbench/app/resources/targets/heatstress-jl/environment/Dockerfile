ARG BASE_IMAGE=julia:1.12.6
FROM ${BASE_IMAGE}

ARG TARGET_PACKAGE
ARG TARGET_VERSION
ARG TARGET_GIT_TREE_SHA1
LABEL org.opencontainers.image.title="HeatStressBench HeatStress.jl target"
LABEL org.opencontainers.image.version="${TARGET_VERSION}"

COPY Project.toml /opt/environment/
COPY adapter.jl adapter-realistic.jl adapter-era5.jl realistic_status.jl decomposition-adapter.jl adapter-dispatch.sh /opt/

ENV JULIA_DEPOT_PATH=/opt/julia-depot
RUN mkdir -p "${JULIA_DEPOT_PATH}" \
    && julia --project=/opt/environment -e \
    'using Pkg; Pkg.add(PackageSpec(name="'"${TARGET_PACKAGE}"'", version="'"${TARGET_VERSION}"'")); dependency = only(info for info in values(Pkg.dependencies()) if info.name == "'"${TARGET_PACKAGE}"'"); expected_tree = "'"${TARGET_GIT_TREE_SHA1}"'"; @assert string(dependency.version) == "'"${TARGET_VERSION}"'"; @assert isempty(expected_tree) || string(dependency.tree_hash) == expected_tree; Pkg.precompile()' \
    && useradd --no-create-home --uid 65532 --shell /usr/sbin/nologin hsb \
    && chmod 0555 /opt/adapter-dispatch.sh /opt/decomposition-adapter.jl \
    && chmod -R a-w /opt \
    && chmod -R a+rX /opt

ENV JULIA_NUM_THREADS=1
ENV LANG=C.UTF-8
ENV TZ=UTC
ENV HSB_ADAPTER_RUNTIME=julia
ENV HSB_ADAPTER_SUFFIX=jl
USER 65532:65532
ENTRYPOINT ["/opt/adapter-dispatch.sh"]
