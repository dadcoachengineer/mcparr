# syntax=docker/dockerfile:1
# MCParr's container image. Base images are pinned by digest; update a tag and its digest together.

# The web interface, built into the package's static directory. Its files are the same on every
# platform, so it is built on the build machine's own, also when the image is for another.
FROM --platform=$BUILDPLATFORM docker.io/library/node:24-slim@sha256:115c0283a4266dd3efe6c0cd3841738842d8fd66fb8b4fd2eebbaee2ff7d27b8 AS ui
WORKDIR /src/ui
COPY ui/package.json ui/package-lock.json ./
RUN npm ci --no-audit --no-fund
COPY ui/ ./
RUN npm run build

# The wheel, and a virtual environment holding it and the locked dependencies, checked by hash.
FROM docker.io/library/python:3.13-slim@sha256:168d3a5d10f2152f8e8d77b6843ac82c22a846cfefeef7afdf9aa630404e82a7 AS build
COPY --from=ghcr.io/astral-sh/uv:0.10.4@sha256:4cac394b6b72846f8a85a7a0e577c6d61d4e17fe2ccee65d9451a8b3c9efb4ac /uv /usr/local/bin/uv
ENV UV_NO_CACHE=1 UV_PYTHON_DOWNLOADS=never
WORKDIR /src
COPY pyproject.toml uv.lock README.md LICENSE THIRD_PARTY_NOTICES ./
COPY src/ ./src/
COPY --from=ui /src/src/mcparr/web/static/ ./src/mcparr/web/static/
RUN uv build --wheel --out-dir /dist \
    && uv export --locked --no-dev --no-emit-project --format requirements-txt -o /dist/requirements.txt \
    && uv venv --python /usr/local/bin/python3 /opt/mcparr \
    && uv pip install --python /opt/mcparr/bin/python --require-hashes -r /dist/requirements.txt \
    && uv pip install --python /opt/mcparr/bin/python --no-deps /dist/*.whl

# The runtime: the same Python, the environment, and a user that is not root.
FROM docker.io/library/python:3.13-slim@sha256:168d3a5d10f2152f8e8d77b6843ac82c22a846cfefeef7afdf9aa630404e82a7
RUN groupadd --system --gid 10001 mcparr \
    && useradd --system --uid 10001 --gid 10001 --home-dir /config --no-create-home \
        --shell /usr/sbin/nologin mcparr \
    && install -d -o 10001 -g 10001 -m 0700 /config
COPY --from=build /opt/mcparr /opt/mcparr
ENV PATH=/opt/mcparr/bin:$PATH \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    MCPARR_DATA_DIR=/config \
    MCPARR_BIND=0.0.0.0
USER 10001:10001
WORKDIR /config
VOLUME ["/config"]
EXPOSE 9797
ENTRYPOINT ["mcparr"]
