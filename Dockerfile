FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    HOME=/app \
    NEURODAILY_HOME=/app/neurodaily

WORKDIR /app
COPY pyproject.toml LICENSE NOTICE ./
COPY neurodaily ./neurodaily
RUN pip install --no-cache-dir .

EXPOSE 8031
ENV NEURODAILY_NO_OPEN=1 \
    NEURODAILY_WEB_LOCAL_PROXY=1
CMD ["sh", "-c", "python -m neurodaily config init || true; python -m neurodaily serve --host 0.0.0.0 --port 8031"]
