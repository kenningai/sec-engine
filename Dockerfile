FROM python:3.12-slim

COPY --from=ghcr.io/astral-sh/uv:latest /uv /usr/local/bin/uv

WORKDIR /app
COPY pyproject.toml .
COPY sec_engine/ sec_engine/
RUN uv pip install --system --no-cache .

EXPOSE 8000

ENTRYPOINT ["sec-engine"]
