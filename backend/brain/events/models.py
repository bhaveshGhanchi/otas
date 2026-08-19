import uuid
from django.core.validators import MinValueValidator
from django.db import models
from django.utils import timezone


class BackendEvent(models.Model):

    event_id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)

    event_time = models.DateTimeField(default=timezone.now, db_index=True)
    event_date = models.DateField(editable=False, db_index=True)

    project_id = models.CharField(max_length=255, db_index=True)
    agent_id = models.CharField(max_length=255, blank=True, null=True, db_index=True)
    agent_session_id = models.CharField(max_length=255, blank=True, null=True, db_index=True)
    agent_run_id = models.UUIDField(blank=True, null=True, db_index=True)
    handoff_id = models.UUIDField(blank=True, null=True, db_index=True)

    path = models.TextField(db_index=True)
    method = models.CharField(max_length=20)
    status_code = models.PositiveIntegerField()
    event_type = models.CharField(max_length=255, blank=True, null=True)
    outcome = models.CharField(max_length=32, blank=True, null=True)
    parent_event_id = models.UUIDField(blank=True, null=True)
    attempt = models.PositiveIntegerField(
        blank=True,
        null=True,
        validators=[MinValueValidator(1)],
    )
    sequence = models.PositiveIntegerField(
        blank=True,
        null=True,
        validators=[MinValueValidator(1)],
    )

    latency_ms = models.FloatField()
    request_size_bytes = models.PositiveIntegerField(default=0)
    response_size_bytes = models.PositiveIntegerField(default=0)

    request_headers = models.TextField(blank=True, null=True)
    request_body = models.TextField(blank=True, null=True)
    query_params = models.TextField(blank=True, null=True)
    post_data = models.TextField(blank=True, null=True)

    response_headers = models.TextField(blank=True, null=True)
    response_body = models.TextField(blank=True, null=True)

    request_content_type = models.CharField(max_length=255, blank=True, null=True)
    response_content_type = models.CharField(max_length=255, blank=True, null=True)

    custom_properties = models.JSONField(blank=True, null=True)
    error = models.TextField(blank=True, null=True)
    metadata = models.JSONField(blank=True, null=True)

    trace_id = models.CharField(max_length=32, blank=True, null=True, db_index=True)
    span_id = models.CharField(max_length=16, blank=True, null=True)

    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "backend_event"
        indexes = [
            models.Index(fields=["project_id"]),
            models.Index(fields=["agent_id"]),
            models.Index(fields=["agent_session_id"]),
            models.Index(fields=["path"]),
            models.Index(fields=["event_date"]),
            models.Index(
                fields=["trace_id"],
                name="backend_eve_trace_i_8c21d4_idx",
            ),
            models.Index(
                fields=["agent_run_id", "event_time"],
                name="backend_run_time_idx",
            ),
            models.Index(
                fields=["agent_run_id", "parent_event_id"],
                name="backend_run_parent_idx",
            ),
            models.Index(
                fields=["agent_run_id", "event_type"],
                name="backend_run_type_idx",
            ),
        ]
        constraints = [
            models.CheckConstraint(
                check=models.Q(attempt__isnull=True) | models.Q(attempt__gte=1),
                name="backend_event_attempt_positive",
            ),
            models.CheckConstraint(
                check=models.Q(sequence__isnull=True) | models.Q(sequence__gte=1),
                name="backend_event_sequence_positive",
            ),
        ]

    def save(self, *args, **kwargs):
        # Auto-populate event_date from event_time
        if self.event_time:
            self.event_date = self.event_time.date()
        super().save(*args, **kwargs)

    def __str__(self):
        return f"{self.method} {self.path} - {self.status_code}"
