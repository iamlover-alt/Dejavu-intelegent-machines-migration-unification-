FROM python:3.12.7-slim

WORKDIR /app

COPY pyproject.toml README.md episode_schema.sql episode_example.json ./
COPY midplane ./midplane
COPY migrations ./migrations
COPY openapi ./openapi

RUN pip install --no-cache-dir ".[postgres]"

EXPOSE 8000

CMD ["python", "-m", "midplane.gateway"]
