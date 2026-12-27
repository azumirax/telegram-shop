FROM node:24-bookworm-slim@sha256:57701ab7c5e907b8a28c043c4ae5dad66156fc2016bc05602f07d688cf2c0202 AS panel
WORKDIR /panel
COPY frontend/package*.json ./
RUN npm ci --no-audit --no-fund
COPY frontend/ .
RUN npm run build

FROM ghcr.io/astral-sh/uv:0.13.9@sha256:d3b601f0c7b118bc1753febf7c41cc80981df678445e0254284eecf84db79a7d AS uv
FROM python:3.12-slim@sha256:df5f432ededef71dda688441d1e57f631b2427541ac6cce5cf65da41745d3f76
COPY --from=uv /uv /bin/uv
WORKDIR /srv/shop
ENV PATH="/srv/shop/.venv/bin:$PATH" PYTHONDONTWRITEBYTECODE=1
COPY pyproject.toml uv.lock ./
RUN uv sync --locked --no-dev --no-cache --no-install-project
COPY alembic.ini .
COPY --from=panel /panel/dist frontend/dist
COPY app app
COPY migrations migrations
# A private checkout may have mode 0600. Keep runtime code root-owned.
RUN chmod -R a+rX app migrations frontend/dist && chmod a+r alembic.ini pyproject.toml
USER 10001:10001
CMD ["uvicorn","app.main:app","--host","0.0.0.0","--no-access-log","--no-proxy-headers"]
