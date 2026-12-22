FROM python:3.12-slim AS base

WORKDIR /app

RUN groupadd --system app && useradd --system --gid app --no-create-home app

COPY pyproject.toml ./
COPY README.md ./
COPY alembic.ini ./
COPY migrations ./migrations
COPY realworld ./realworld

RUN pip install --no-cache-dir .

USER app

EXPOSE 8000

CMD ["uvicorn", "realworld.main:app", "--host", "0.0.0.0", "--port", "8000"]
