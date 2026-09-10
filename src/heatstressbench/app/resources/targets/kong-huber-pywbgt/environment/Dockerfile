ARG PYTHON_IMAGE=python:3.8.12-slim-bullseye@sha256:a2d8844be9a3d5df8cd64c11bba476156cbfe5991db643c83e88ae383c15b5d0
FROM ${PYTHON_IMAGE} AS build

ARG TARGET_COMMIT
ARG TARGET_VERSION

RUN sed -i \
        -e 's/^# deb /deb [check-valid-until=no] /' \
        -e '/^deb http:/d' \
        /etc/apt/sources.list \
    && test "${TARGET_COMMIT}" = b40942b66184e20efbcdc267d672aed009390956 \
    && test "${TARGET_VERSION}" = 1.0.0 \
    && apt-get update \
    && apt-get install --yes --no-install-recommends build-essential \
    && rm -rf /var/lib/apt/lists/* \
    && python -m venv /opt/venv \
    && /opt/venv/bin/python -m pip install --no-cache-dir \
        "numpy==1.22.2" \
        "scipy==1.8.0" \
        "Cython==0.29.28" \
        "setuptools==60.9.3" \
        "wheel==0.37.1" \
        "xarray==2022.3.0" \
        "cftime==1.6.0" \
        "pandas==2.0.3" \
        "packaging==26.2" \
        "python-dateutil==2.9.0.post0" \
        "pytz==2026.3.post1" \
        "six==1.17.0" \
        "tzdata==2026.3"

WORKDIR /build/source
COPY target-source/src/WBGT.pyx target-source/src/coszenith.pyx ./
COPY target-source/src/setupWBGT.py target-source/src/setupcoszenith.py ./
COPY target-source/LICENSE /build/LICENSE
COPY build_ext.py /build/build_ext.py
RUN test "$(sha256sum WBGT.pyx | cut -d' ' -f1)" = e9f29001b83a0973f6b6a303fd5c0b71fcaab5c829fdf2584a2dc764eb853dff \
    && test "$(sha256sum coszenith.pyx | cut -d' ' -f1)" = 838714ae3a7a0a84bc7d1bbac1ae16bfdc4ba8b871b6018af749b2fc53892a51 \
    && test "$(sha256sum setupWBGT.py | cut -d' ' -f1)" = 3f28b852911025337fdb3313f47fe9dd9c41934c5ae63025f042f31523d7c74e \
    && test "$(sha256sum setupcoszenith.py | cut -d' ' -f1)" = 1c5c61583bd8cedf1c772fdadcc3e0d53525792d30e817b9676fa9a932145ff0 \
    && test "$(sha256sum /build/LICENSE | cut -d' ' -f1)" = 1349a4b6148492b44f629e64eed676612e234fe9a839e4f3b277c1482c8849f1 \
    && /opt/venv/bin/python /build/build_ext.py build_ext --inplace \
    && test "$(sha256sum WBGT.pyx | cut -d' ' -f1)" = e9f29001b83a0973f6b6a303fd5c0b71fcaab5c829fdf2584a2dc764eb853dff \
    && test "$(sha256sum coszenith.pyx | cut -d' ' -f1)" = 838714ae3a7a0a84bc7d1bbac1ae16bfdc4ba8b871b6018af749b2fc53892a51 \
    && mkdir -p /opt/target \
    && cp WBGT*.so coszenith*.so /opt/target/ \
    && rm -rf /root/.cache

FROM ${PYTHON_IMAGE}

ARG TARGET_COMMIT
ARG TARGET_VERSION
LABEL org.opencontainers.image.title="HeatStressBench Kong-Huber PyWBGT target"
LABEL org.opencontainers.image.version="${TARGET_VERSION}"
LABEL org.opencontainers.image.revision="${TARGET_COMMIT}"

RUN sed -i \
        -e 's/^# deb /deb [check-valid-until=no] /' \
        -e '/^deb http:/d' \
        /etc/apt/sources.list \
    && apt-get update \
    && apt-get install --yes --no-install-recommends libgomp1=10.2.1-6 \
    && rm -rf /var/lib/apt/lists/*

COPY --from=build /opt/venv /opt/venv
COPY --from=build /opt/target /opt/target
COPY --from=build /build/LICENSE /usr/share/licenses/kong-huber-pywbgt/LICENSE
COPY adapter.py adapter-realistic.py adapter-era5.py decomposition-adapter.py adapter-dispatch.sh /opt/
RUN PYTHONPATH=/opt/target /opt/venv/bin/python -c \
        "import WBGT,coszenith,numpy,scipy,xarray,cftime; assert numpy.__version__=='1.22.2'; assert scipy.__version__=='1.8.0'; assert xarray.__version__=='2022.3.0'; assert cftime.__version__=='1.6.0'" \
    && for extension in /opt/target/*.so; do ldd "$extension" | tee /tmp/ldd; ! grep -F 'not found' /tmp/ldd; done \
    && chmod 0555 /opt/adapter.py /opt/adapter-realistic.py /opt/adapter-era5.py /opt/decomposition-adapter.py /opt/adapter-dispatch.sh \
    && chmod -R a-w /opt/venv /opt/target /usr/share/licenses/kong-huber-pywbgt \
    && chmod a-w /opt

ENV HOME=/tmp
ENV LANG=C.UTF-8
ENV TZ=UTC
ENV PYTHONDONTWRITEBYTECODE=1
ENV OPENBLAS_NUM_THREADS=1
ENV OMP_NUM_THREADS=1
ENV MKL_NUM_THREADS=1
ENV PYTHONPATH=/opt/target
ENV HSB_ADAPTER_RUNTIME=python
ENV HSB_ADAPTER_SUFFIX=py
USER 65532:65532
ENTRYPOINT ["/opt/adapter-dispatch.sh"]
