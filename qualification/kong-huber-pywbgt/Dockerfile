ARG BASE_IMAGE=python:3.12.14-slim@sha256:e5c9fa26ffb76e11e0f054f30dc2523a2f9693f0c36c0cf1e39b27e152d899fc
FROM ${BASE_IMAGE} AS prepared

ARG NUMPY_VERSION=2.5.2
ARG SCIPY_VERSION=1.18.1
ARG CYTHON_VERSION=3.3.0
ARG SETUPTOOLS_VERSION=84.0.0
ARG WHEEL_VERSION=0.48.0
ARG UPSTREAM_COMMIT=b40942b66184e20efbcdc267d672aed009390956
ARG UPSTREAM_ARCHIVE_SHA256=c039b6a140bbb808bbc1e01b9a84ca8b1b62ebc530ea39d7afd300c87a151478

ENV LANG=C.UTF-8
ENV TZ=UTC
ENV PYTHONDONTWRITEBYTECODE=1
ENV PIP_DISABLE_PIP_VERSION_CHECK=1
ENV PIP_NO_CACHE_DIR=1
ENV OMP_NUM_THREADS=1
ENV OPENBLAS_NUM_THREADS=1
ENV MKL_NUM_THREADS=1

RUN apt-get update \
    && apt-get install --yes --no-install-recommends gcc g++ libgomp1 \
    && rm -rf /var/lib/apt/lists/* \
    && python -m pip install \
        "numpy==${NUMPY_VERSION}" \
        "scipy==${SCIPY_VERSION}" \
        "Cython==${CYTHON_VERSION}" \
        "setuptools==${SETUPTOOLS_VERSION}" \
        "wheel==${WHEEL_VERSION}" \
    && python -c \
        "import hashlib,pathlib,sys,urllib.request; data=urllib.request.urlopen(sys.argv[1]).read(); actual=hashlib.sha256(data).hexdigest(); actual == sys.argv[2] or sys.exit(f'archive SHA-256 differs: {actual}'); pathlib.Path('/tmp/upstream.tar.gz').write_bytes(data)" \
        "https://github.com/QINQINKONG/PyWBGT/archive/${UPSTREAM_COMMIT}.tar.gz" \
        "${UPSTREAM_ARCHIVE_SHA256}" \
    && mkdir -p /opt/upstream-src /opt/upstream-license \
    && tar -xzf /tmp/upstream.tar.gz -C /tmp \
    && cp "/tmp/PyWBGT-${UPSTREAM_COMMIT}/src/WBGT.pyx" /opt/upstream-src/ \
    && cp "/tmp/PyWBGT-${UPSTREAM_COMMIT}/src/coszenith.pyx" /opt/upstream-src/ \
    && cp "/tmp/PyWBGT-${UPSTREAM_COMMIT}/src/setupWBGT.py" /opt/upstream-src/ \
    && cp "/tmp/PyWBGT-${UPSTREAM_COMMIT}/src/setupcoszenith.py" /opt/upstream-src/ \
    && cp "/tmp/PyWBGT-${UPSTREAM_COMMIT}/LICENSE" /opt/upstream-license/LICENSE \
    && rm -rf /tmp/upstream.tar.gz "/tmp/PyWBGT-${UPSTREAM_COMMIT}" \
    && test "$(sha256sum /opt/upstream-src/WBGT.pyx | cut -d' ' -f1)" = e9f29001b83a0973f6b6a303fd5c0b71fcaab5c829fdf2584a2dc764eb853dff \
    && test "$(sha256sum /opt/upstream-src/coszenith.pyx | cut -d' ' -f1)" = 838714ae3a7a0a84bc7d1bbac1ae16bfdc4ba8b871b6018af749b2fc53892a51 \
    && test "$(sha256sum /opt/upstream-src/setupWBGT.py | cut -d' ' -f1)" = 3f28b852911025337fdb3313f47fe9dd9c41934c5ae63025f042f31523d7c74e \
    && test "$(sha256sum /opt/upstream-src/setupcoszenith.py | cut -d' ' -f1)" = 1c5c61583bd8cedf1c772fdadcc3e0d53525792d30e817b9676fa9a932145ff0

FROM prepared AS unmodified-wbgt
WORKDIR /opt/upstream-src
RUN python setupWBGT.py build_ext --inplace

FROM prepared AS unmodified-coszenith
WORKDIR /opt/upstream-src
RUN python setupcoszenith.py build_ext --inplace

FROM prepared AS wrapper-build
ARG REBUILD_ID=qualification
COPY build_ext.py /opt/qualification/build_ext.py
WORKDIR /opt/upstream-src
RUN test -n "${REBUILD_ID}" \
    && python /opt/qualification/build_ext.py build_ext --inplace \
    && test "$(sha256sum WBGT.pyx | cut -d' ' -f1)" = e9f29001b83a0973f6b6a303fd5c0b71fcaab5c829fdf2584a2dc764eb853dff \
    && test "$(sha256sum coszenith.pyx | cut -d' ' -f1)" = 838714ae3a7a0a84bc7d1bbac1ae16bfdc4ba8b871b6018af749b2fc53892a51 \
    && test -f WBGT$(python-config --extension-suffix) \
    && test -f coszenith$(python-config --extension-suffix)

FROM wrapper-build AS runtime
ARG XARRAY_VERSION=2026.7.0
ARG CFTIME_VERSION=1.6.5
ARG UPSTREAM_COMMIT
ARG UPSTREAM_ARCHIVE_SHA256
RUN python -m pip install \
        "xarray==${XARRAY_VERSION}" \
        "cftime==${CFTIME_VERSION}" \
        "pandas==2.0.3" \
        "packaging==26.2" \
        "python-dateutil==2.9.0.post0" \
        "pytz==2026.3.post1" \
        "six==1.17.0" \
        "tzdata==2026.3"
COPY adapter.py probe.py raw_failure_probe.py failure_supervisor.py /opt/qualification/
ENV PYTHONPATH=/opt/upstream-src
LABEL org.opencontainers.image.title="HeatStressBench Kong and Huber PyWBGT qualification"
LABEL org.opencontainers.image.revision="${UPSTREAM_COMMIT}"
LABEL org.opencontainers.image.source-archive-sha256="${UPSTREAM_ARCHIVE_SHA256}"
WORKDIR /work
ENTRYPOINT ["python"]
