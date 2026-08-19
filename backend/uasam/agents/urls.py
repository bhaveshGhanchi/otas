from django.urls import path
from django.views.decorators.csrf import csrf_exempt

from .views import (
    CreateAgentSessionViewV1, 
    AgentCreateView, 
    AgentListView, 
    AgentSessionListView,
    AgentKeyCreateView,
    AgentKeyRevokeView,
    AgentAuthVerifyView,
    AgentUserAuthenticate,
    AgentRunCreateView,
    AgentRunCompleteView,
    AgentHandoffCreateView,
    AgentHandoffAcceptView,
    AgentSessionCompleteView,
    AgentRunListView,
    AgentRunDetailView,
    AgentRunTreeView,
)

urlpatterns = [
    path('v1/create/', csrf_exempt(AgentCreateView.as_view()), name='agent-create'),
    path('v1/agents/key/create/', csrf_exempt(AgentKeyCreateView.as_view()), name='agent-key-create'), 
    path('v1/agents/key/revoke/', csrf_exempt(AgentKeyRevokeView.as_view()), name='agent-key-revoke'),
    path('v1/session/create/', csrf_exempt(CreateAgentSessionViewV1.as_view()), name='agent-session-create'),
    path('v1/session/<uuid:session_id>/complete/', csrf_exempt(AgentSessionCompleteView.as_view()), name='agent-session-complete'),
    path('v1/sessions/list/', AgentSessionListView.as_view(), name='agent-session-list'),
    path('v1/run/create/', csrf_exempt(AgentRunCreateView.as_view()), name='agent-run-create'),
    path('v1/run/<uuid:run_id>/complete/', csrf_exempt(AgentRunCompleteView.as_view()), name='agent-run-complete'),
    path('v1/run/<uuid:run_id>/detail/', AgentRunDetailView.as_view(), name='agent-run-detail'),
    path('v1/run/<uuid:run_id>/tree/', AgentRunTreeView.as_view(), name='agent-run-tree'),
    path('v1/runs/list/', AgentRunListView.as_view(), name='agent-run-list'),
    path('v1/handoff/create/', csrf_exempt(AgentHandoffCreateView.as_view()), name='agent-handoff-create'),
    path('v1/handoff/<uuid:handoff_id>/accept/', csrf_exempt(AgentHandoffAcceptView.as_view()), name='agent-handoff-accept'),
    path('v1/auth/verify/', csrf_exempt(AgentAuthVerifyView.as_view()), name='agent-auth-verify'),
    path('v1/list/', csrf_exempt(AgentListView.as_view()), name='agent-list'),
    path('v1/user/authenticate/', csrf_exempt(AgentUserAuthenticate.as_view()), name='agent-user-authenticate'),
]