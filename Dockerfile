FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PLAYWRIGHT_BROWSERS_PATH=/ms-playwright
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt \
    && python -m playwright install --with-deps chromium \
    && useradd --create-home --user-group --uid 10001 collector \
    && mkdir -p /data \
    && chown -R collector:collector /data
COPY collector ./collector
COPY input/journals.json ./input/journals.json
USER collector
ENTRYPOINT ["python", "-m", "collector"]
CMD ["--data", "/data"]
