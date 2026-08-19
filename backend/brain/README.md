# To start BRAIN

docker compose -f docker-compose/docker-compose-local.yml up --build

## Redis + Celery event ingest

Both event endpoints validate authentication and payloads in Django, assign an
event ID, enqueue the event through Redis, and return `202 event_queued`.
`brain-celery` consumes the job and writes the `backend_event` row to Postgres.

If Redis is unavailable, the endpoint falls back to a synchronous Postgres
write and returns `201 event_captured`, so accepted telemetry is not dropped.
Celery retries transient database connection failures up to five times and
uses the preassigned event ID to make redelivery idempotent.

```text
agent -> Brain API -> Redis -> Celery worker -> Postgres
                         \-> synchronous Postgres fallback if Redis is down
```

`brain-celery-beat` remains available for future scheduled cleanup or rollup
tasks; it is not involved in request ingest.

# To migrate DataBases
> docker exec -it docker-compose-brain-backend-1 bash
> python manage.py makemigrations
> python manage.py migrate

# To accesss DB

> docker exec -it docker-compose-brain-db-1 bash
> psql -U brainuser -d braindb
