FROM python:3.13-slim

ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
WORKDIR /app

COPY pyproject.toml requirements.lock ./
COPY app ./app
# Install the versions CI tested (the lock pins every package except the Postgres driver).
RUN pip install --no-cache-dir -c requirements.lock -e ".[postgres]"

EXPOSE 8000
# The app seeds the synthetic scenario on first startup (lifespan) when the DB is empty.
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
