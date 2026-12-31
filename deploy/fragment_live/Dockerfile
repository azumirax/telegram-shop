FROM ghcr.io/astral-sh/uv:0.13.9@sha256:d3b601f0c7b118bc1753febf7c41cc80981df678445e0254284eecf84db79a7d AS uv
FROM python:3.12-slim@sha256:df5f432ededef71dda688441d1e57f631b2427541ac6cce5cf65da41745d3f76 AS base
COPY --from=uv /uv /bin/uv
WORKDIR /srv/shop
ENV PATH="/srv/shop/.venv/bin:$PATH" PYTHONDONTWRITEBYTECODE=1
COPY pyproject.toml uv.lock ./
COPY deploy/testnet/requirements.txt deploy/testnet/
COPY deploy/fragment_live/requirements.txt deploy/fragment_live/
RUN export UV_CONCURRENT_BUILDS=1 UV_CONCURRENT_INSTALLS=1 UV_CONCURRENT_DOWNLOADS=2 && \
    uv sync --locked --no-dev --no-install-project --no-cache && \
    uv pip install --no-cache --only-binary :all: --require-hashes -r deploy/fragment_live/requirements.txt && uv pip check
COPY alembic.ini .
COPY migrations migrations
COPY app app
COPY deploy/fragment_review deploy/fragment_review
COPY deploy/fragment_live deploy/fragment_live
COPY deploy/fragment_signer/__init__.py deploy/fragment_signer/owner_store.py deploy/fragment_signer/purchase.py deploy/fragment_signer/fee_policy.py deploy/fragment_signer/
RUN chmod -R a+rX app migrations deploy && chmod a+r alembic.ini pyproject.toml
USER 10001:10001
FROM base AS verify
USER root
COPY deploy/fragment_signer deploy/fragment_signer
RUN chmod -R a+rX deploy/fragment_signer
USER 10001:10001
FROM base AS purchase
USER root
COPY deploy/fragment_signer/owner_recovery.py deploy/fragment_signer/owner_sign.py deploy/fragment_signer/owner_worker.py deploy/fragment_signer/broadcast.py deploy/fragment_signer/chain.py deploy/fragment_signer/
RUN chmod -R a+rX deploy/fragment_signer
USER 10001:10001
CMD ["python","-E","-s","-B","-m","deploy.fragment_signer.owner_worker"]
FROM base AS market
USER root
COPY deploy/fragment_signer/customer.py deploy/fragment_signer/broadcast.py deploy/fragment_signer/chain.py deploy/fragment_signer/
RUN chmod -R a+rX deploy/fragment_signer
USER 10001:10001
CMD ["python","-E","-s","-B","-m","deploy.fragment_live.broker"]
FROM base AS runtime
CMD ["python","-E","-s","-B","-m","deploy.fragment_live","monitor"]
