# Builds PJSIP's Python bindings (pjsua2) and the agent.
# Run with host networking so SIP and RTP reach the PBX without NAT: see docker-compose.yml.

FROM python:3.13-slim AS pjsip
ARG PJSIP_VERSION=2.15.1
RUN apt-get update && apt-get install -y --no-install-recommends build-essential swig git ca-certificates \
    && rm -rf /var/lib/apt/lists/* \
    && pip install --no-cache-dir setuptools wheel  # Python 3.12+ dropped distutils; pjsua2 setup.py needs setuptools
WORKDIR /build
RUN git clone --depth 1 --branch ${PJSIP_VERSION} https://github.com/pjsip/pjproject.git
WORKDIR /build/pjproject
RUN ./configure CFLAGS="-fPIC -O2" --disable-video --disable-sound --disable-libwebrtc --disable-opencore-amr \
    && make dep && make -j"$(nproc)" \
    && cd pjsip-apps/src/swig/python && make && pip wheel --no-deps -w /wheels .

FROM python:3.13-slim
COPY --from=pjsip /wheels /wheels
RUN pip install --no-cache-dir /wheels/*.whl
WORKDIR /app
COPY pyproject.toml ./
COPY src ./src
RUN pip install --no-cache-dir ".[web]"  # web extra: starlette/jinja2/uvicorn for the `web` portal
COPY config ./config
# settings.yaml, script.yaml and .env are mounted at runtime (see docker-compose.yml).
ENTRYPOINT ["python", "-m", "vetagent", "--settings", "config/settings.yaml"]
CMD ["run"]
