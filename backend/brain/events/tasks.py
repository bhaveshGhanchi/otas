"""Celery tasks for durable, asynchronous event persistence."""

from celery import shared_task
from django.db import InterfaceError, OperationalError

from .models import BackendEvent


@shared_task(
    bind=True,
    autoretry_for=(OperationalError, InterfaceError),
    retry_backoff=True,
    retry_jitter=True,
    retry_kwargs={"max_retries": 5},
    acks_late=True,
    ignore_result=True,
)
def persist_backend_event(self, event_kwargs):
    """
    Persist one queued event.

    The API assigns the event ID before enqueueing. ``get_or_create`` makes a
    redelivered task safe if a worker exits after the database commit but
    before acknowledging the Redis message.
    """
    event_kwargs = dict(event_kwargs)
    event_id = event_kwargs.pop("event_id")
    event, created = BackendEvent.objects.get_or_create(
        event_id=event_id,
        defaults=event_kwargs,
    )
    return {
        "event_id": str(event.event_id),
        "created": created,
    }
