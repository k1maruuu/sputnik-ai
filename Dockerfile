FROM python:3.12-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 POETRY_VIRTUALENVS_CREATE=false
WORKDIR /app
RUN pip install --no-cache-dir 'poetry>=2,<3' && apt-get update && apt-get install -y --no-install-recommends ffmpeg && rm -rf /var/lib/apt/lists/*
COPY pyproject.toml ./
RUN poetry install --only main --no-interaction --no-root
COPY . .
RUN useradd -m appuser
USER appuser
CMD ["python", "-m", "app.main"]
