from django.urls import path
from .views import (
    BackendEventCaptureView,
    AgentEventCaptureView,
    AgentPathTimeseriesView,
    AgentSessionEventsView,
    AgentLatencyPercentilesView,
    AgentErrorCountView,
    AgentRunCriticalPathView,
    AgentRunEventsView,
    AgentRunSummaryView,
    CanonicalEventCaptureView,
    ProjectTokenAnalyticsView,
)

urlpatterns = [
    path('api/v1/backend/log/sdk/', BackendEventCaptureView.as_view(), name='backend-sdk-event-capture'),
    path('api/v1/backend/log/agent/', AgentEventCaptureView.as_view(), name='agent-event-capture'),
    path('api/v2/events/', CanonicalEventCaptureView.as_view(), name='canonical-event-capture'),
    path("api/v1/agent/path-timeseries/", AgentPathTimeseriesView.as_view(), name="agent-path-timeseries"),
    path(
        "api/v1/agent/session/events/",
        AgentSessionEventsView.as_view(),
        name="agent-session-events",
    ),
    path("api/v1/agent/latency-percentiles/", AgentLatencyPercentilesView.as_view(), name="agent-latency-percentiles"),
    path("api/v1/agent/error-count/", AgentErrorCountView.as_view(), name="agent-error-count"),
    path(
        "api/v1/project/token-analytics/",
        ProjectTokenAnalyticsView.as_view(),
        name="project-token-analytics",
    ),
    path("api/v1/agent/run/events/", AgentRunEventsView.as_view(), name="agent-run-events"),
    path("api/v1/agent/run/summary/", AgentRunSummaryView.as_view(), name="agent-run-summary"),
    path(
        "api/v1/agent/run/critical-path/",
        AgentRunCriticalPathView.as_view(),
        name="agent-run-critical-path",
    ),
]
