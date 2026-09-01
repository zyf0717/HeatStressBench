ARG PYTHON_IMAGE=python:3.12.14-slim
FROM ${PYTHON_IMAGE} AS build

ARG TARGET_PACKAGE
ARG TARGET_VERSION
ARG TARGET_SOURCE_SHA256
ARG TARGET_SOURCE_URL

RUN apt-get update \
    && apt-get install --yes --no-install-recommends build-essential \
    && rm -rf /var/lib/apt/lists/* \
    && python -m venv /opt/venv \
    && python -c \
        "import hashlib,pathlib,sys,urllib.request; data=urllib.request.urlopen(sys.argv[1]).read(); digest=hashlib.sha256(data).hexdigest(); sys.exit(f'source SHA-256 differs: {digest}') if digest != sys.argv[2] else pathlib.Path(sys.argv[3]).write_bytes(data)" \
        "${TARGET_SOURCE_URL}" "${TARGET_SOURCE_SHA256}" /tmp/target.tar.gz \
    && /opt/venv/bin/python -m pip install --no-cache-dir /tmp/target.tar.gz \
    && rm -rf /root/.cache /tmp/target.tar.gz

FROM ${PYTHON_IMAGE}

ARG TARGET_VERSION
LABEL org.opencontainers.image.title="HeatStressBench Kwodzicki pywbgt 3.0.7 target"
LABEL org.opencontainers.image.version="${TARGET_VERSION}"

COPY --from=build /opt/venv /opt/venv

RUN apt-get update \
    && apt-get install --yes --no-install-recommends libgomp1 \
    && rm -rf /var/lib/apt/lists/* \
    && /opt/venv/bin/python -c \
        "import importlib.metadata,sys; sys.exit(0 if importlib.metadata.version(sys.argv[1]) == sys.argv[2] else 'target version differs')" \
        pywbgt "${TARGET_VERSION}" \
    && /opt/venv/bin/python -c \
        "import pathlib,subprocess; paths=[path for path in pathlib.Path('/opt/venv').rglob('*.so') if not path.name.startswith(('omppool.','tbbpool.'))]; assert paths; checked=[(path,subprocess.run(['ldd',str(path)],check=True,capture_output=True,text=True).stdout) for path in paths]; missing=[(str(path),output) for path,output in checked if 'not found' in output]; assert not missing,missing" \
    && chmod -R a-w /opt/venv

COPY adapter.py adapter-realistic.py adapter-era5.py realistic_timestamp.py decomposition-adapter.py adapter-dispatch.sh /opt/
RUN chmod 0555 /opt/adapter.py /opt/adapter-realistic.py /opt/adapter-era5.py /opt/decomposition-adapter.py /opt/adapter-dispatch.sh \
    && chmod a-w /opt

ENV HOME=/tmp
ENV LANG=C.UTF-8
ENV TZ=UTC
ENV PYTHONDONTWRITEBYTECODE=1
ENV MPLCONFIGDIR=/tmp/matplotlib
ENV NUMBA_CACHE_DIR=/tmp/numba
ENV NUMBA_NUM_THREADS=1
ENV NUMBA_THREADING_LAYER=workqueue
ENV OPENBLAS_NUM_THREADS=1
ENV OMP_NUM_THREADS=1
ENV MKL_NUM_THREADS=1
ENV HSB_ADAPTER_RUNTIME=python
ENV HSB_ADAPTER_SUFFIX=py
USER 65532:65532
ENTRYPOINT ["/opt/adapter-dispatch.sh"]
