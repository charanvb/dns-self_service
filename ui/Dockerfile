# The one and only application image: FastAPI UI + all background workflows
# (triggered via internal endpoints, see ui/app/routes/internal.py) + DB
# migrations. Built/pushed by .github/workflows/ui.yml on every push to
# ui/** or shared/**. Runs as a single Cloud Run service — no Cloud Run Jobs.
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
