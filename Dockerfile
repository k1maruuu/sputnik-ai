FROM python:3.12-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 POETRY_VIRTUALENVS_CREATE=false
WORKDIR /app
RUN pip install --no-cache-dir 'poetry>=2,<3'
RUN sed -i 's|http://deb.debian.org/|https://deb.debian.org/|g' /etc/apt/sources.list.d/debian.sources \
    && apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg \
    && rm -rf /var/lib/apt/lists/*
COPY . .
# Use committed lock when available; bootstrap only until stage 1 acceptance.
RUN if [ ! -f poetry.lock ]; then poetry lock; fi \
    && poetry install --only main --no-interaction --no-root
RUN useradd -m appuser
USER appuser
CMD ["python", "-m", "app.main"]
