ARG PYTHON_IMAGE=python@sha256:cab2dbf575e971934a81e4622f5aba17aa7929719bd7e31033a3a83b97fd0464
FROM ${PYTHON_IMAGE}

ARG TARGET_COMMIT
LABEL org.opencontainers.image.title="HeatStressBench thermofeel 2.3.0 target"
LABEL org.opencontainers.image.revision="${TARGET_COMMIT}"

COPY requirements.lock /build/requirements.lock
RUN python -m venv /opt/venv \
    && /opt/venv/bin/python -m pip install \
        --require-hashes --only-binary=:all: --no-cache-dir \
        -r /build/requirements.lock \
    && /opt/venv/bin/python -c \
        "import importlib.metadata as m; assert m.version('thermofeel') == '2.3.0'; assert m.version('earthkit-meteo') == '1.0.0'" \
    && rm -rf /build /root/.cache \
    && chmod -R a-w /opt/venv

COPY adapter.py /opt/adapter.py
RUN chmod 0555 /opt/adapter.py \
    && chmod a-w /opt

ENV HOME=/tmp
ENV LANG=C.UTF-8
ENV TZ=UTC
ENV PYTHONDONTWRITEBYTECODE=1
ENV OPENBLAS_NUM_THREADS=1
ENV OMP_NUM_THREADS=1
ENV MKL_NUM_THREADS=1
USER 65532:65532
ENTRYPOINT ["/opt/venv/bin/python", "/opt/adapter.py"]
