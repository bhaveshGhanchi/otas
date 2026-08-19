import uuid
import secrets

from django.db import models
from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.validators import MinValueValidator
from django.utils import timezone
from django.contrib.auth.hashers import make_password, check_password
from users.models import User


class Agent(models.Model):
	id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
	name = models.TextField()
	description = models.TextField(blank=True)
	provider = models.TextField(blank=True, db_index=True)
	project = models.ForeignKey('projects.Project', on_delete=models.CASCADE, related_name='agents')
	created_at = models.DateTimeField(default=timezone.now)
	updated_at = models.DateTimeField(auto_now=True)
	created_by = models.ForeignKey(User, on_delete=models.PROTECT, related_name='created_agents')
	is_active = models.BooleanField(default=True)

	class Meta:
		db_table = 'agent'
		indexes = [
			models.Index(fields=['project_id']),
			models.Index(fields=['provider']),
		]

	def __str__(self):
		return f"{self.name} ({self.id})"


class AgentKey(models.Model):
	"""Agent-specific API/key model. Keys are hashed in DB for safety."""
	id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
	prefix = models.CharField(max_length=255, db_index=True)
	hashed_key = models.TextField()
	agent = models.ForeignKey(Agent, on_delete=models.CASCADE, related_name='keys')
	name = models.CharField(max_length=255, blank=True, null=True)
	created_at = models.DateTimeField(default=timezone.now)
	last_used_at = models.DateTimeField(blank=True, null=True)
	revoked_at = models.DateTimeField(blank=True, null=True)
	expires_at = models.DateTimeField(blank=True, null=True)
	active = models.BooleanField(default=True, db_index=True)

	class Meta:
		db_table = 'agent_key'
		indexes = [
			models.Index(fields=['agent_id']),
			models.Index(fields=['prefix']),
			models.Index(fields=['active']),
		]

	def __str__(self):
		return f"{self.prefix} - {self.agent.name}"

	@staticmethod
	def generate_key():
		prefix = secrets.token_urlsafe(8)
		secret = secrets.token_urlsafe(32)
		full_key = f"agent_{prefix}_{secret}"
		return full_key, prefix

	def hash_key(self, full_key):
		self.hashed_key = make_password(full_key)

	def verify_key(self, full_key):
		if self.revoked_at or not self.active:
			return False
		if self.expires_at and self.expires_at < timezone.now():
			return False
		return check_password(full_key, self.hashed_key)


class AgentRun(models.Model):
	class Status(models.TextChoices):
		PENDING = 'pending', 'Pending'
		RUNNING = 'running', 'Running'
		SUCCEEDED = 'succeeded', 'Succeeded'
		FAILED = 'failed', 'Failed'
		CANCELLED = 'cancelled', 'Cancelled'

	id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
	project = models.ForeignKey('projects.Project', on_delete=models.CASCADE, related_name='agent_runs')
	root_agent = models.ForeignKey(
		Agent,
		on_delete=models.SET_NULL,
		null=True,
		blank=True,
		related_name='root_runs',
	)
	status = models.CharField(max_length=16, choices=Status.choices, default=Status.PENDING)
	idempotency_key = models.CharField(max_length=255, null=True, blank=True)
	trace_id = models.CharField(max_length=64, blank=True, default='', db_index=True)
	started_at = models.DateTimeField(null=True, blank=True)
	ended_at = models.DateTimeField(null=True, blank=True)
	summary = models.JSONField(default=dict, blank=True)
	meta = models.JSONField(default=dict, blank=True)
	created_by_user = models.ForeignKey(
		User,
		on_delete=models.SET_NULL,
		null=True,
		blank=True,
		related_name='created_agent_runs',
	)
	created_by_agent = models.ForeignKey(
		Agent,
		on_delete=models.SET_NULL,
		null=True,
		blank=True,
		related_name='created_agent_runs',
	)
	created_at = models.DateTimeField(default=timezone.now)

	class Meta:
		db_table = 'agent_run'
		indexes = [
			models.Index(fields=['project', 'status'], name='arun_project_status_idx'),
			models.Index(fields=['project', '-created_at'], name='arun_project_created_idx'),
			models.Index(fields=['root_agent', '-created_at'], name='arun_root_created_idx'),
		]
		constraints = [
			models.UniqueConstraint(
				fields=['project', 'idempotency_key'],
				condition=models.Q(idempotency_key__isnull=False),
				name='uniq_run_project_idem',
			),
		]

	def clean(self):
		errors = {}
		if self.root_agent_id and self.project_id and self.root_agent.project_id != self.project_id:
			errors['root_agent'] = 'Root agent must belong to the run project.'
		if (
			self.created_by_agent_id
			and self.project_id
			and self.created_by_agent.project_id != self.project_id
		):
			errors['created_by_agent'] = 'Creating agent must belong to the run project.'
		if self.started_at and self.ended_at and self.ended_at < self.started_at:
			errors['ended_at'] = 'Run cannot end before it starts.'
		if errors:
			raise ValidationError(errors)

	def __str__(self):
		return f"run {self.id} - project {self.project_id}"


class AgentHandoff(models.Model):
	class Status(models.TextChoices):
		PROPOSED = 'proposed', 'Proposed'
		ACCEPTED = 'accepted', 'Accepted'
		REJECTED = 'rejected', 'Rejected'
		EXPIRED = 'expired', 'Expired'
		COMPLETED = 'completed', 'Completed'

	id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
	run = models.ForeignKey(AgentRun, on_delete=models.CASCADE, related_name='handoffs')
	from_session = models.ForeignKey(
		'AgentSession',
		on_delete=models.CASCADE,
		related_name='outgoing_handoffs',
	)
	from_agent = models.ForeignKey(
		Agent,
		on_delete=models.CASCADE,
		related_name='outgoing_handoffs',
	)
	to_agent = models.ForeignKey(
		Agent,
		on_delete=models.CASCADE,
		related_name='incoming_handoffs',
	)
	to_session = models.ForeignKey(
		'AgentSession',
		on_delete=models.SET_NULL,
		null=True,
		blank=True,
		related_name='accepted_handoffs',
	)
	status = models.CharField(max_length=16, choices=Status.choices, default=Status.PROPOSED)
	reason = models.TextField(blank=True, default='')
	payload = models.JSONField(default=dict, blank=True)
	idempotency_key = models.CharField(max_length=255, null=True, blank=True)
	traceparent = models.CharField(max_length=255, blank=True, default='')
	created_at = models.DateTimeField(default=timezone.now)
	accepted_at = models.DateTimeField(null=True, blank=True)
	completed_at = models.DateTimeField(null=True, blank=True)

	class Meta:
		db_table = 'agent_handoff'
		indexes = [
			models.Index(fields=['run', 'status'], name='ahandoff_run_status_idx'),
			models.Index(fields=['to_agent', 'status'], name='ahandoff_target_status_idx'),
			models.Index(fields=['from_session', '-created_at'], name='ahandoff_source_idx'),
		]
		constraints = [
			models.UniqueConstraint(
				fields=['run', 'idempotency_key'],
				condition=models.Q(idempotency_key__isnull=False),
				name='uniq_handoff_run_idem',
			),
		]

	def clean(self):
		errors = {}
		if not self.run_id:
			return

		project_id = self.run.project_id
		if self.from_agent_id and self.from_agent.project_id != project_id:
			errors['from_agent'] = 'Source agent must belong to the run project.'
		if self.to_agent_id and self.to_agent.project_id != project_id:
			errors['to_agent'] = 'Target agent must belong to the run project.'
		if self.from_session_id:
			if self.from_session.agent.project_id != project_id:
				errors['from_session'] = 'Source session must belong to the run project.'
			elif self.from_session.run_id != self.run_id:
				errors['from_session'] = 'Source session must belong to this run.'
			elif self.from_agent_id and self.from_session.agent_id != self.from_agent_id:
				errors['from_agent'] = 'Source agent must own the source session.'
		if self.to_session_id:
			if self.to_session.agent.project_id != project_id:
				errors['to_session'] = 'Target session must belong to the run project.'
			elif self.to_session.run_id != self.run_id:
				errors['to_session'] = 'Target session must belong to this run.'
			elif self.to_agent_id and self.to_session.agent_id != self.to_agent_id:
				errors['to_session'] = 'Target agent must own the target session.'
		if errors:
			raise ValidationError(errors)

	def __str__(self):
		return f"handoff {self.id} - {self.from_agent_id} to {self.to_agent_id}"


class AgentSession(models.Model):
	class Role(models.TextChoices):
		ROOT = 'root', 'Root'
		DELEGATE = 'delegate', 'Delegate'
		WORKER = 'worker', 'Worker'

	class Status(models.TextChoices):
		ACTIVE = 'active', 'Active'
		COMPLETED = 'completed', 'Completed'
		FAILED = 'failed', 'Failed'
		CANCELLED = 'cancelled', 'Cancelled'

	id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
	agent = models.ForeignKey(Agent, on_delete=models.CASCADE, related_name='sessions')
	agent_key = models.ForeignKey(AgentKey, on_delete=models.SET_NULL, null=True, blank=True, related_name='sessions')
	run = models.ForeignKey(
		AgentRun,
		on_delete=models.CASCADE,
		null=True,
		blank=True,
		related_name='sessions',
	)
	parent_session = models.ForeignKey(
		'self',
		on_delete=models.SET_NULL,
		null=True,
		blank=True,
		related_name='child_sessions',
	)
	handoff = models.ForeignKey(
		AgentHandoff,
		on_delete=models.SET_NULL,
		null=True,
		blank=True,
		related_name='sessions',
	)
	role = models.CharField(max_length=16, choices=Role.choices, default=Role.WORKER)
	status = models.CharField(max_length=16, choices=Status.choices, default=Status.ACTIVE)
	ended_at = models.DateTimeField(null=True, blank=True)
	attempt = models.PositiveIntegerField(default=1, validators=[MinValueValidator(1)])
	sequence = models.PositiveIntegerField(default=0)
	created_at = models.DateTimeField(default=timezone.now)
	meta = models.JSONField(default=dict, blank=True)

	class Meta:
		db_table = 'agent_session'
		indexes = [
			models.Index(fields=['agent_id']),
			models.Index(fields=['run', 'sequence'], name='asession_run_sequence_idx'),
			models.Index(fields=['parent_session'], name='asession_parent_idx'),
			models.Index(fields=['run', 'status'], name='asession_run_status_idx'),
		]
		constraints = [
			models.CheckConstraint(
				check=models.Q(attempt__gte=1),
				name='agent_session_attempt_gte_1',
			),
			models.UniqueConstraint(
				fields=['handoff'],
				condition=models.Q(handoff__isnull=False),
				name='uniq_session_handoff',
			),
		]

	def clean(self):
		errors = {}
		project_id = self.agent.project_id if self.agent_id else None
		if self.run_id and project_id and self.run.project_id != project_id:
			errors['run'] = 'Run must belong to the agent project.'
		if self.parent_session_id:
			if self.pk and self.parent_session_id == self.pk:
				errors['parent_session'] = 'A session cannot parent itself.'
			elif project_id and self.parent_session.agent.project_id != project_id:
				errors['parent_session'] = 'Parent session must belong to the agent project.'
			elif self.run_id != self.parent_session.run_id:
				errors['parent_session'] = 'Parent session must belong to the same run.'
		if self.handoff_id:
			if project_id and self.handoff.run.project_id != project_id:
				errors['handoff'] = 'Handoff must belong to the agent project.'
			elif self.run_id != self.handoff.run_id:
				errors['handoff'] = 'Handoff must belong to the same run.'
			elif self.agent_id != self.handoff.to_agent_id:
				errors['handoff'] = 'Session agent must be the handoff target.'
		if self.attempt < 1:
			errors['attempt'] = 'Attempt must be at least 1.'
		if errors:
			raise ValidationError(errors)

	def __str__(self):
		return f"session {self.id} - agent {self.agent_id}" # type: ignore
