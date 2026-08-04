ARG PYTHON_IMAGE=python@sha256:cab2dbf575e971934a81e4622f5aba17aa7929719bd7e31033a3a83b97fd0464
FROM ${PYTHON_IMAGE}

ARG TARGET_COMMIT
LABEL org.opencontainers.image.title="HeatStressBench pywbgt 3.0.7 target"
LABEL org.opencontainers.image.revision="${TARGET_COMMIT}"

COPY requirements.lock /build/requirements.lock
RUN python -m venv /opt/venv \
    && /opt/venv/bin/python -m pip install \
        --require-hashes --only-binary=:all: --no-cache-dir \
        -r /build/requirements.lock \
    && /opt/venv/bin/python -c \
        "import importlib.metadata as m; assert m.version('pywbgt') == '3.0.7'; assert m.version('metpy') == '1.6.3'" \
    && /opt/venv/bin/python -c \
        "import pathlib, subprocess; paths=[path for path in pathlib.Path('/opt/venv').rglob('*.so') if path.name not in {'omppool.cpython-312-x86_64-linux-gnu.so','tbbpool.cpython-312-x86_64-linux-gnu.so'}]; assert paths; checked=[(path, subprocess.run(['ldd', str(path)], check=True, capture_output=True, text=True).stdout) for path in paths]; missing=[(str(path), output) for path, output in checked if 'not found' in output]; assert not missing, missing" \
    && rm -rf /build /root/.cache \
    && chmod -R a-w /opt/venv

COPY adapter.py /opt/adapter.py
RUN chmod 0555 /opt/adapter.py \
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
USER 65532:65532
ENTRYPOINT ["/opt/venv/bin/python", "/opt/adapter.py"]
