ARG PYTHON_IMAGE=python:3.12-slim
FROM ${PYTHON_IMAGE}

ARG TARGET_PACKAGE
ARG TARGET_VERSION
LABEL org.opencontainers.image.title="HeatStressBench pywbgt 3.0.7 target"
LABEL org.opencontainers.image.version="${TARGET_VERSION}"

RUN python -m venv /opt/venv \
    && /opt/venv/bin/python -m pip install --no-cache-dir "${TARGET_PACKAGE}==${TARGET_VERSION}" \
    && /opt/venv/bin/python -c \
        "import importlib.metadata,sys; sys.exit(0 if importlib.metadata.version(sys.argv[1]) == sys.argv[2] else 'target version differs')" \
        "${TARGET_PACKAGE}" "${TARGET_VERSION}" \
    && /opt/venv/bin/python -c \
        "import pathlib, subprocess; paths=[path for path in pathlib.Path('/opt/venv').rglob('*.so') if path.name not in {'omppool.cpython-312-x86_64-linux-gnu.so','tbbpool.cpython-312-x86_64-linux-gnu.so'}]; assert paths; checked=[(path, subprocess.run(['ldd', str(path)], check=True, capture_output=True, text=True).stdout) for path in paths]; missing=[(str(path), output) for path, output in checked if 'not found' in output]; assert not missing, missing" \
    && rm -rf /root/.cache \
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
