ARG PYTHON_IMAGE=python:3.12.14-slim
FROM ${PYTHON_IMAGE}

ARG TARGET_PACKAGE
ARG TARGET_VERSION
ARG TARGET_SOURCE_SHA256
ARG TARGET_SOURCE_URL
LABEL org.opencontainers.image.title="HeatStressBench thermofeel 2.3.0 target"
LABEL org.opencontainers.image.version="${TARGET_VERSION}"

COPY check-composition.py /opt/check-composition.py
RUN python -m venv /opt/venv \
    && python -c \
        "import hashlib,pathlib,sys,urllib.request; data=urllib.request.urlopen(sys.argv[1]).read(); digest=hashlib.sha256(data).hexdigest(); sys.exit(f'source SHA-256 differs: {digest}') if digest != sys.argv[2] else pathlib.Path(sys.argv[3]).write_bytes(data)" \
        "${TARGET_SOURCE_URL}" "${TARGET_SOURCE_SHA256}" /tmp/target.tar.gz \
    && /opt/venv/bin/python -m pip install --no-cache-dir /tmp/target.tar.gz earthkit-meteo==1.0.0 \
    && /opt/venv/bin/python -c \
        "import importlib.metadata,sys; sys.exit(0 if importlib.metadata.version(sys.argv[1]) == sys.argv[2] else 'target version differs')" \
        "${TARGET_PACKAGE}" "${TARGET_VERSION}" \
    && /opt/venv/bin/python /opt/check-composition.py \
    && rm -rf /root/.cache /tmp/target.tar.gz \
    && chmod -R a-w /opt/venv

COPY adapter.py adapter-realistic.py adapter-era5.py decomposition-adapter.py adapter-dispatch.sh /opt/
RUN chmod 0555 /opt/adapter.py /opt/adapter-realistic.py /opt/adapter-era5.py /opt/decomposition-adapter.py /opt/adapter-dispatch.sh /opt/check-composition.py \
    && chmod a-w /opt

ENV HOME=/tmp
ENV LANG=C.UTF-8
ENV TZ=UTC
ENV PYTHONDONTWRITEBYTECODE=1
ENV OPENBLAS_NUM_THREADS=1
ENV OMP_NUM_THREADS=1
ENV MKL_NUM_THREADS=1
ENV HSB_ADAPTER_RUNTIME=python
ENV HSB_ADAPTER_SUFFIX=py
USER 65532:65532
ENTRYPOINT ["/opt/adapter-dispatch.sh"]
