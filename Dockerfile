FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_ROOT_USER_ACTION=ignore \
    # Модель распознавания речи скачивается один раз и хранится в томе с данными.
    HF_HOME=/app/data/models \
    DATABASE_URL=sqlite+aiosqlite:////app/data/assistant.db

WORKDIR /app

COPY pyproject.toml README.md LICENSE ./
COPY app ./app
RUN pip install .

RUN useradd --create-home bot && mkdir -p /app/data && chown -R bot:bot /app/data
USER bot

VOLUME /app/data
EXPOSE 8080

CMD ["python", "-m", "app.main"]
