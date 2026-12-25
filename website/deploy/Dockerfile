FROM ghcr.io/astral-sh/uv:0.13.9@sha256:d3b601f0c7b118bc1753febf7c41cc80981df678445e0254284eecf84db79a7d AS uv
FROM python:3.12-slim@sha256:df5f432ededef71dda688441d1e57f631b2427541ac6cce5cf65da41745d3f76
COPY --from=uv /uv /bin/uv
ENV PYTHONDONTWRITEBYTECODE=1 PATH="/srv/site/.venv/bin:$PATH"
WORKDIR /srv/site
COPY pyproject.toml uv.lock ./
RUN uv sync --locked --no-dev --no-cache --no-install-project --no-python-downloads
COPY starino starino
COPY dist dist
RUN chmod -R a+rX starino dist
USER 10002:10002
ENTRYPOINT ["python","-m","starino.runtime"]
CMD ["web"]
