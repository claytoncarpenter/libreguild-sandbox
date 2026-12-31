FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    LEDGER_DB_PATH=/data/ledger.db
WORKDIR /app
RUN groupadd --gid 10001 ledger && useradd --uid 10001 --gid 10001 --no-create-home ledger \
    && install -d -m 0750 -o ledger -g ledger /data
COPY pyproject.toml ./
COPY app ./app
RUN pip install --no-cache-dir .
USER 10001:10001
EXPOSE 8000
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", "--no-proxy-headers"]
