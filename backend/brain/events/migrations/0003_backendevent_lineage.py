from django.core.validators import MinValueValidator
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("events", "0002_backendevent_trace_context"),
    ]

    operations = [
        migrations.AddField(
            model_name="backendevent",
            name="agent_run_id",
            field=models.UUIDField(blank=True, db_index=True, null=True),
        ),
        migrations.AddField(
            model_name="backendevent",
            name="attempt",
            field=models.PositiveIntegerField(
                blank=True,
                null=True,
                validators=[MinValueValidator(1)],
            ),
        ),
        migrations.AddField(
            model_name="backendevent",
            name="event_type",
            field=models.CharField(blank=True, max_length=255, null=True),
        ),
        migrations.AddField(
            model_name="backendevent",
            name="handoff_id",
            field=models.UUIDField(blank=True, db_index=True, null=True),
        ),
        migrations.AddField(
            model_name="backendevent",
            name="outcome",
            field=models.CharField(blank=True, max_length=32, null=True),
        ),
        migrations.AddField(
            model_name="backendevent",
            name="parent_event_id",
            field=models.UUIDField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name="backendevent",
            name="sequence",
            field=models.PositiveIntegerField(
                blank=True,
                null=True,
                validators=[MinValueValidator(1)],
            ),
        ),
        migrations.AddIndex(
            model_name="backendevent",
            index=models.Index(
                fields=["agent_run_id", "event_time"],
                name="backend_run_time_idx",
            ),
        ),
        migrations.AddIndex(
            model_name="backendevent",
            index=models.Index(
                fields=["agent_run_id", "parent_event_id"],
                name="backend_run_parent_idx",
            ),
        ),
        migrations.AddIndex(
            model_name="backendevent",
            index=models.Index(
                fields=["agent_run_id", "event_type"],
                name="backend_run_type_idx",
            ),
        ),
        migrations.AddConstraint(
            model_name="backendevent",
            constraint=models.CheckConstraint(
                check=models.Q(attempt__isnull=True) | models.Q(attempt__gte=1),
                name="backend_event_attempt_positive",
            ),
        ),
        migrations.AddConstraint(
            model_name="backendevent",
            constraint=models.CheckConstraint(
                check=models.Q(sequence__isnull=True) | models.Q(sequence__gte=1),
                name="backend_event_sequence_positive",
            ),
        ),
    ]
