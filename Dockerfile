
FROM python:3.12-slim

RUN apt-get update && apt-get install -y --no-install-recommends ca-certificates && rm -rf /var/lib/apt/lists/* && pip install uv

WORKDIR /app

COPY . .

RUN uv sync --frozen --no-dev --no-cache

EXPOSE 8080
CMD ["uv", "run", "--no-sync", "main.py"]
