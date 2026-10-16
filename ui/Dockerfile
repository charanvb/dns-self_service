# One application image serves the IAP-protected UI and runs as a Cloud Run Job
# with an overridden command for background work. The UI applies DB migrations
# at startup. Built/pushed by .github/workflows/ui.yml.
FROM python:3.12-slim

WORKDIR /app

COPY ui/requirements.txt /app/ui/requirements.txt
RUN pip install --no-cache-dir -r /app/ui/requirements.txt

COPY shared /app/shared
COPY ui/app /app/ui/app

ENV PORT=8080
EXPOSE 8080
# Apply any pending Alembic migrations, then start the web server. Safe to run
# on every container start: alembic upgrade head is a no-op once up to date.
CMD ["sh", "-c", "cd /app/shared/database && alembic upgrade head && cd /app && uvicorn ui.app.main:app --host 0.0.0.0 --port ${PORT}"]
