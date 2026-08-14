ARG PYTHON_IMAGE=python:3.12-slim
FROM ${PYTHON_IMAGE}

ARG TARGET_PACKAGE
ARG TARGET_VERSION
LABEL org.opencontainers.image.title="HeatStressBench thermofeel 2.3.0 target"
LABEL org.opencontainers.image.version="${TARGET_VERSION}"

RUN python -m venv /opt/venv \
    && /opt/venv/bin/python -m pip install --no-cache-dir "${TARGET_PACKAGE}==${TARGET_VERSION}" earthkit-meteo \
    && /opt/venv/bin/python -c \
        "import importlib.metadata,sys; sys.exit(0 if importlib.metadata.version(sys.argv[1]) == sys.argv[2] else 'target version differs')" \
        "${TARGET_PACKAGE}" "${TARGET_VERSION}" \
    && rm -rf /root/.cache \
    && chmod -R a-w /opt/venv

COPY adapter.py adapter-realistic.py adapter-era5.py decomposition-adapter.py adapter-dispatch.sh /opt/
RUN chmod 0555 /opt/adapter.py /opt/adapter-realistic.py /opt/adapter-era5.py /opt/decomposition-adapter.py /opt/adapter-dispatch.sh \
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
