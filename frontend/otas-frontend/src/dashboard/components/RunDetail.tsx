import {
  useCallback,
  useEffect,
  useMemo,
  useState,
} from "react";
import { useNavigate } from "react-router-dom";
import { alpha } from "@mui/material/styles";
import {
  Alert,
  Box,
  Button,
  Chip,
  CircularProgress,
  Collapse,
  IconButton,
  Link,
  Paper,
  Stack,
  TablePagination,
  Tooltip,
  Typography,
} from "@mui/material";
import AccountTreeRoundedIcon from "@mui/icons-material/AccountTreeRounded";
import ArrowBackRoundedIcon from "@mui/icons-material/ArrowBackRounded";
import CloseRoundedIcon from "@mui/icons-material/CloseRounded";
import OpenInNewRoundedIcon from "@mui/icons-material/OpenInNewRounded";
import RefreshRoundedIcon from "@mui/icons-material/RefreshRounded";
import SwapHorizRoundedIcon from "@mui/icons-material/SwapHorizRounded";
import {
  AGENT_RUN_CRITICAL_PATH_ENDPOINT,
  AGENT_RUN_DETAIL_V1_ENDPOINT,
  AGENT_RUN_EVENTS_ENDPOINT,
  AGENT_RUN_SUMMARY_ENDPOINT,
  AGENT_RUN_TREE_V1_ENDPOINT,
  JAEGER_TRACE_URL_TEMPLATE,
} from "../../constants";
import { useAuth } from "../../AuthContext";
import {
  apiErrorMessage,
  asRecord,
  assertApiSuccess,
  normalizeCriticalPath,
  normalizeLineageHealth,
  normalizeRun,
  normalizeRunEvents,
  normalizeRunSummary,
  normalizeRunTree,
  responsePayload,
} from "../runObservabilityApi";
import type {
  CriticalPath,
  LineageHealth,
  RunEvent,
  RunRecord,
  RunSummary,
  RunTreeNode,
} from "../types/runObservability";

const EVENTS_PER_LANE = 40;
const LANES_PER_PAGE = 8;

type SourceName = "detail" | "tree" | "events" | "summary" | "critical path";

interface TimelineEvent extends RunEvent {
  critical: boolean;
}

interface Lane {
  key: string;
  name: string;
  events: TimelineEvent[];
}

interface PositionedEvent {
  event: TimelineEvent;
  left: number;
  width: number;
  track: number;
}

function statusColor(
  status: string,
): "success" | "error" | "warning" | "info" | "default" {
  const normalized = status.toLowerCase();
  if (["completed", "complete", "succeeded", "success"].includes(normalized)) {
    return "success";
  }
  if (["failed", "error"].includes(normalized)) return "error";
  if (["rejected", "cancelled", "canceled"].includes(normalized)) {
    return "warning";
  }
  if (["running", "in_progress", "started"].includes(normalized)) return "info";
  return "default";
}

function eventPalette(status: string): "success" | "error" | "warning" | "info" {
  const color = statusColor(status);
  return color === "default" ? "info" : color;
}

function formatDate(value: string | null): string {
  if (!value) return "—";
  const timestamp = Date.parse(value);
  return Number.isFinite(timestamp)
    ? new Date(timestamp).toLocaleString()
    : "Unavailable";
}

function formatDuration(value: number | null): string {
  if (value === null || !Number.isFinite(value)) return "—";
  if (value < 1_000) return `${Math.round(value)} ms`;
  if (value < 60_000) return `${(value / 1_000).toFixed(1)} s`;
  const minutes = Math.floor(value / 60_000);
  const seconds = Math.round((value % 60_000) / 1_000);
  return `${minutes}m ${seconds}s`;
}

function shortId(value: string | null, length = 12): string {
  if (!value) return "—";
  return value.length > length ? `${value.slice(0, length)}…` : value;
}

function jaegerUrl(traceId: string | null): string | null {
  if (!traceId || !JAEGER_TRACE_URL_TEMPLATE) return null;
  if (JAEGER_TRACE_URL_TEMPLATE.includes("{trace_id}")) {
    return JAEGER_TRACE_URL_TEMPLATE.replace(
      "{trace_id}",
      encodeURIComponent(traceId),
    );
  }
  return `${JAEGER_TRACE_URL_TEMPLATE.replace(/\/$/, "")}/${encodeURIComponent(traceId)}`;
}

async function fetchRunSource(
  url: string,
  accessToken: string,
  projectId: string,
  signal: AbortSignal,
): Promise<unknown> {
  const response = await fetch(url, {
    signal,
    headers: {
      "X-OTAS-USER-TOKEN": accessToken,
      "X-OTAS-PROJECT-ID": projectId,
    },
  });
  const data: unknown = await response.json().catch(() => null);
  if (!response.ok) {
    throw new Error(
      apiErrorMessage(data, `Request failed with status ${response.status}.`),
    );
  }
  assertApiSuccess(data);
  return data;
}

function runFromDetail(value: unknown): RunRecord | null {
  const payload = responsePayload(value);
  const record = asRecord(payload);
  return normalizeRun(record?.run ?? record?.detail ?? payload);
}

function runFallback(runId: string): RunRecord {
  return {
    id: runId,
    status: "unknown",
    startedAt: null,
    endedAt: null,
    rootAgentId: null,
    rootAgentName: null,
    rootTaskId: null,
    rootTaskName: null,
    traceId: null,
    agentCount: null,
    sessionCount: null,
    eventCount: null,
    taskCount: null,
  };
}

function eventFromTreeNode(node: RunTreeNode): RunEvent | null {
  if (!node.startedAt || !Number.isFinite(Date.parse(node.startedAt))) return null;
  return {
    id: `task:${node.id}`,
    agentId: node.agentId,
    agentName: node.agentName,
    taskId: node.id,
    parentTaskId: node.parentId,
    sessionId: null,
    type: "TASK",
    label: node.name,
    status: node.status,
    statusCode: null,
    timestamp: node.startedAt,
    endTimestamp: node.endedAt,
    durationMs: node.durationMs,
    attempt: node.attempt,
    isHandoff: node.isHandoff,
    traceId: node.traceId,
    spanId: node.spanId,
    error: null,
    metadata: {},
  };
}

function eventEnd(event: RunEvent): number {
  const start = Date.parse(event.timestamp);
  if (event.endTimestamp) {
    const end = Date.parse(event.endTimestamp);
    if (Number.isFinite(end)) return Math.max(start, end);
  }
  return start + Math.max(1, event.durationMs ?? 1);
}

function positionEvents(
  events: TimelineEvent[],
  rangeStart: number,
  rangeEnd: number,
): { positioned: PositionedEvent[]; tracks: number } {
  const duration = Math.max(1, rangeEnd - rangeStart);
  const trackEnds: number[] = [];
  const positioned = events.map((event) => {
    const start = Date.parse(event.timestamp);
    const end = eventEnd(event);
    const left = Math.max(0, Math.min(99, ((start - rangeStart) / duration) * 100));
    const naturalWidth = ((Math.max(end, start + 1) - start) / duration) * 100;
    const width = Math.max(1.25, Math.min(100 - left, naturalWidth));
    let track = trackEnds.findIndex((trackEnd) => left >= trackEnd + 0.3);
    if (track === -1) {
      if (trackEnds.length < 4) {
        track = trackEnds.length;
        trackEnds.push(left + width);
      } else {
        track = trackEnds.indexOf(Math.min(...trackEnds));
        trackEnds[track] = left + width;
      }
    } else {
      trackEnds[track] = left + width;
    }
    return { event, left, width, track };
  });
  return { positioned, tracks: Math.max(1, trackEnds.length) };
}

function SummaryCard({
  label,
  value,
  detail,
}: {
  label: string;
  value: string;
  detail?: string;
}) {
  return (
    <Paper variant="outlined" sx={{ p: 2, borderRadius: 2, minWidth: 0 }}>
      <Typography variant="caption" color="text.secondary">
        {label}
      </Typography>
      <Typography variant="h6" fontWeight={700} noWrap title={value}>
        {value}
      </Typography>
      {detail && (
        <Typography variant="caption" color="text.secondary">
          {detail}
        </Typography>
      )}
    </Paper>
  );
}

function EventDetails({
  event,
  onClose,
}: {
  event: TimelineEvent | null;
  onClose: () => void;
}) {
  return (
    <Collapse in={event !== null} unmountOnExit>
      {event && (
        <Paper
          variant="outlined"
          aria-label="Selected event details"
          sx={{ mt: 2, p: { xs: 2, sm: 2.5 }, borderRadius: 3 }}
        >
          <Stack
            direction="row"
            justifyContent="space-between"
            alignItems="flex-start"
            spacing={2}
          >
            <Box sx={{ minWidth: 0 }}>
              <Typography variant="overline" color="text.secondary">
                Privacy-safe event details
              </Typography>
              <Typography variant="h6" sx={{ wordBreak: "break-word" }}>
                {event.label}
              </Typography>
            </Box>
            <IconButton onClick={onClose} aria-label="Close event details">
              <CloseRoundedIcon />
            </IconButton>
          </Stack>

          <Stack direction="row" gap={1} flexWrap="wrap" sx={{ my: 2 }}>
            <Chip
              size="small"
              color={statusColor(event.status)}
              label={event.status}
            />
            <Chip size="small" variant="outlined" label={event.type} />
            {event.critical && (
              <Chip size="small" color="primary" label="Critical path" />
            )}
            {event.parentTaskId && (
              <Chip
                size="small"
                variant="outlined"
                icon={<AccountTreeRoundedIcon />}
                label={`Child of ${shortId(event.parentTaskId, 8)}`}
              />
            )}
            {event.isHandoff && (
              <Chip
                size="small"
                variant="outlined"
                icon={<SwapHorizRoundedIcon />}
                label="Handoff"
              />
            )}
            {event.attempt !== null && (
              <Chip
                size="small"
                variant="outlined"
                label={`Attempt ${event.attempt}`}
              />
            )}
          </Stack>

          {event.error && (
            <Alert severity="error" sx={{ mb: 2 }}>
              {event.error}
            </Alert>
          )}

          <Box
            sx={{
              display: "grid",
              gridTemplateColumns: { xs: "1fr", sm: "repeat(2, minmax(0, 1fr))" },
              gap: 1.5,
            }}
          >
            {[
              ["Event ID", event.id],
              ["Task ID", event.taskId ?? "—"],
              ["Agent", event.agentName ?? event.agentId ?? "Unattributed"],
              ["Session ID", event.sessionId ?? "—"],
              ["Started", formatDate(event.timestamp)],
              ["Duration", formatDuration(event.durationMs)],
              ["Trace ID", event.traceId ?? "—"],
              ["Span ID", event.spanId ?? "—"],
            ].map(([label, value]) => (
              <Box key={label} sx={{ minWidth: 0 }}>
                <Typography variant="caption" color="text.secondary">
                  {label}
                </Typography>
                <Typography
                  variant="body2"
                  sx={{
                    fontFamily: label.includes("ID") ? "monospace" : undefined,
                    overflowWrap: "anywhere",
                  }}
                >
                  {value}
                </Typography>
              </Box>
            ))}
          </Box>

          {Object.keys(event.metadata).length > 0 && (
            <Box sx={{ mt: 2 }}>
              <Typography variant="subtitle2" sx={{ mb: 0.75 }}>
                Safe metadata
              </Typography>
              <Stack direction="row" gap={0.75} flexWrap="wrap">
                {Object.entries(event.metadata).map(([key, value]) => (
                  <Chip
                    key={key}
                    size="small"
                    variant="outlined"
                    label={`${key}: ${String(value)}`}
                  />
                ))}
              </Stack>
            </Box>
          )}

          <Typography
            variant="caption"
            color="text.secondary"
            sx={{ display: "block", mt: 2 }}
          >
            Request and response bodies, headers, and arbitrary metadata are
            intentionally not rendered.
          </Typography>
        </Paper>
      )}
    </Collapse>
  );
}

export default function RunDetail({
  projectId,
  runId,
}: {
  projectId: string;
  runId: string;
}) {
  const { accessToken } = useAuth();
  const navigate = useNavigate();
  const [summary, setSummary] = useState<RunSummary | null>(null);
  const [events, setEvents] = useState<TimelineEvent[]>([]);
  const [lineage, setLineage] = useState<LineageHealth>({
    partial: false,
    cycleDetected: false,
    message: null,
  });
  const [criticalPath, setCriticalPath] = useState<CriticalPath>({
    available: false,
    eventIds: new Set(),
    taskIds: new Set(),
    durationMs: null,
    reason: null,
  });
  const [sourceErrors, setSourceErrors] = useState<
    Partial<Record<SourceName, string>>
  >({});
  const [loading, setLoading] = useState(true);
  const [fatalError, setFatalError] = useState<string | null>(null);
  const [refreshKey, setRefreshKey] = useState(0);
  const [selectedEventId, setSelectedEventId] = useState<string | null>(null);
  const [lanePage, setLanePage] = useState(0);
  const [laneEventPages, setLaneEventPages] = useState<Record<string, number>>(
    {},
  );

  const loadRun = useCallback(
    async (signal: AbortSignal) => {
      if (!accessToken) return;
      setLoading(true);
      setFatalError(null);
      setSourceErrors({});

      const brainUrl = (endpoint: string) => {
        const url = new URL(endpoint, window.location.origin);
        url.searchParams.set("run_id", runId);
        return url.toString();
      };
      const requests: Array<[SourceName, Promise<unknown>]> = [
        [
          "detail",
          fetchRunSource(
            AGENT_RUN_DETAIL_V1_ENDPOINT(runId),
            accessToken,
            projectId,
            signal,
          ),
        ],
        [
          "tree",
          fetchRunSource(
            AGENT_RUN_TREE_V1_ENDPOINT(runId),
            accessToken,
            projectId,
            signal,
          ),
        ],
        [
          "events",
          fetchRunSource(
            brainUrl(AGENT_RUN_EVENTS_ENDPOINT),
            accessToken,
            projectId,
            signal,
          ),
        ],
        [
          "summary",
          fetchRunSource(
            brainUrl(AGENT_RUN_SUMMARY_ENDPOINT),
            accessToken,
            projectId,
            signal,
          ),
        ],
        [
          "critical path",
          fetchRunSource(
            brainUrl(AGENT_RUN_CRITICAL_PATH_ENDPOINT),
            accessToken,
            projectId,
            signal,
          ),
        ],
      ];

      try {
        const settled = await Promise.allSettled(
          requests.map(([, request]) => request),
        );
        if (signal.aborted) return;

        const values = new Map<SourceName, unknown>();
        const failures: Partial<Record<SourceName, string>> = {};
        settled.forEach((result, index) => {
          const name = requests[index][0];
          if (result.status === "fulfilled") {
            values.set(name, result.value);
          } else {
            failures[name] =
              result.reason instanceof Error
                ? result.reason.message
                : "Source unavailable.";
          }
        });

        if (values.size === 0) {
          setFatalError(
            "No run observability source could be loaded. Check that the run exists and that the services are reachable.",
          );
          setEvents([]);
          setSummary(null);
          setSourceErrors(failures);
          return;
        }

        const detail = values.has("detail")
          ? runFromDetail(values.get("detail"))
          : null;
        const summaryFallback = detail ?? runFallback(runId);
        const normalizedSummary = values.has("summary")
          ? normalizeRunSummary(values.get("summary"), summaryFallback)
          : detail
            ? normalizeRunSummary(detail, detail)
            : null;

        const treeResult = values.has("tree")
          ? normalizeRunTree(values.get("tree"))
          : { nodes: [], inferredCycle: false };
        const observedEvents = values.has("events")
          ? normalizeRunEvents(values.get("events"))
          : [];
        const observedTaskIds = new Set(
          observedEvents
            .map((event) => event.taskId)
            .filter((taskId): taskId is string => taskId !== null),
        );
        const taskEvents = treeResult.nodes
          .filter((node) => !observedTaskIds.has(node.id))
          .map(eventFromTreeNode)
          .filter((event): event is RunEvent => event !== null);

        const normalizedCritical = values.has("critical path")
          ? normalizeCriticalPath(values.get("critical path"))
          : {
              available: false,
              eventIds: new Set<string>(),
              taskIds: new Set<string>(),
              durationMs: null,
              reason: failures["critical path"] ?? "Endpoint unavailable.",
            };
        const combined = [...observedEvents, ...taskEvents]
          .map((event) => ({
            ...event,
            critical:
              normalizedCritical.eventIds.has(event.id) ||
              (event.taskId !== null &&
                normalizedCritical.taskIds.has(event.taskId)),
          }))
          .sort((a, b) => Date.parse(a.timestamp) - Date.parse(b.timestamp));

        const normalizedLineage = values.has("tree")
          ? normalizeLineageHealth(
              values.get("tree"),
              treeResult.inferredCycle,
            )
          : {
              partial: true,
              cycleDetected: false,
              message: "Task lineage endpoint unavailable.",
            };

        setSummary(normalizedSummary);
        setEvents(combined);
        setCriticalPath(normalizedCritical);
        setLineage(normalizedLineage);
        setSourceErrors(failures);
        setSelectedEventId(null);
        setLanePage(0);
        setLaneEventPages({});
      } catch (requestError) {
        if (requestError instanceof DOMException && requestError.name === "AbortError") {
          return;
        }
        setFatalError(
          requestError instanceof Error
            ? requestError.message
            : "Unable to load this run.",
        );
      } finally {
        if (!signal.aborted) setLoading(false);
      }
    },
    [accessToken, projectId, runId],
  );

  useEffect(() => {
    document.title = `Otas - Run ${shortId(runId, 10)}`;
  }, [runId]);

  useEffect(() => {
    const controller = new AbortController();
    void loadRun(controller.signal);
    return () => controller.abort();
  }, [loadRun, refreshKey]);

  const lanes = useMemo<Lane[]>(() => {
    const byAgent = new Map<string, Lane>();
    for (const event of events) {
      const key = event.agentId ?? event.agentName ?? "unattributed";
      const lane = byAgent.get(key) ?? {
        key,
        name: event.agentName ?? event.agentId ?? "Unattributed",
        events: [],
      };
      lane.events.push(event);
      byAgent.set(key, lane);
    }
    return [...byAgent.values()].sort((a, b) => {
      const firstA = Date.parse(a.events[0]?.timestamp ?? "");
      const firstB = Date.parse(b.events[0]?.timestamp ?? "");
      return firstA - firstB || a.name.localeCompare(b.name);
    });
  }, [events]);

  const range = useMemo(() => {
    const starts = events.map((event) => Date.parse(event.timestamp));
    const ends = events.map(eventEnd);
    if (summary?.startedAt) starts.push(Date.parse(summary.startedAt));
    if (summary?.endedAt) ends.push(Date.parse(summary.endedAt));
    const finiteStarts = starts.filter(Number.isFinite);
    const finiteEnds = ends.filter(Number.isFinite);
    const start = finiteStarts.length ? Math.min(...finiteStarts) : Date.now();
    const end = finiteEnds.length ? Math.max(...finiteEnds) : start + 1;
    return { start, end: Math.max(start + 1, end) };
  }, [events, summary?.endedAt, summary?.startedAt]);

  const visibleLanes = useMemo(
    () =>
      lanes.slice(
        lanePage * LANES_PER_PAGE,
        (lanePage + 1) * LANES_PER_PAGE,
      ),
    [lanePage, lanes],
  );

  const selectedEvent = useMemo(
    () => events.find((event) => event.id === selectedEventId) ?? null,
    [events, selectedEventId],
  );

  const traceId =
    summary?.traceId ??
    events.find((event) => event.traceId)?.traceId ??
    null;
  const traceUrl = jaegerUrl(traceId);
  const partialSources = Object.entries(sourceErrors);

  return (
    <Box sx={{ width: "100%", maxWidth: 1700 }}>
      <Stack
        direction={{ xs: "column", sm: "row" }}
        alignItems={{ sm: "center" }}
        justifyContent="space-between"
        spacing={2}
        sx={{ mb: 3 }}
      >
        <Stack direction="row" spacing={1.5} alignItems="center">
          <Button
            variant="outlined"
            startIcon={<ArrowBackRoundedIcon />}
            onClick={() => navigate(`/dashboard/${projectId}#runs`)}
          >
            Runs
          </Button>
          <Box sx={{ minWidth: 0 }}>
            <Typography component="h1" variant="h5" fontWeight={700}>
              Run details
            </Typography>
            <Typography
              variant="body2"
              color="text.secondary"
              sx={{ fontFamily: "monospace", overflowWrap: "anywhere" }}
            >
              {runId}
            </Typography>
          </Box>
        </Stack>
        <Button
          variant="outlined"
          startIcon={<RefreshRoundedIcon />}
          onClick={() => setRefreshKey((key) => key + 1)}
          disabled={loading}
        >
          Refresh
        </Button>
      </Stack>

      {loading && !summary && events.length === 0 && (
        <Box
          role="status"
          aria-label="Loading run details"
          sx={{ display: "flex", justifyContent: "center", py: 8 }}
        >
          <CircularProgress size={38} />
        </Box>
      )}

      {fatalError && (
        <Alert
          severity="error"
          sx={{ mb: 2 }}
          action={
            <Button
              color="inherit"
              size="small"
              onClick={() => setRefreshKey((key) => key + 1)}
            >
              Retry
            </Button>
          }
        >
          {fatalError}
        </Alert>
      )}

      {!fatalError && (summary || events.length > 0) && (
        <>
          <Box
            sx={{
              display: "grid",
              gridTemplateColumns: {
                xs: "1fr",
                sm: "repeat(2, minmax(0, 1fr))",
                lg: "repeat(4, minmax(0, 1fr))",
              },
              gap: 1.5,
              mb: 2,
            }}
          >
            <SummaryCard
              label="Status"
              value={summary?.status ?? "Unknown"}
              detail={
                summary?.endedAt
                  ? `Ended ${formatDate(summary.endedAt)}`
                  : "No end time reported"
              }
            />
            <SummaryCard
              label="Duration"
              value={formatDuration(summary?.durationMs ?? range.end - range.start)}
              detail={`Started ${formatDate(summary?.startedAt ?? null)}`}
            />
            <SummaryCard
              label="Agents / sessions"
              value={`${summary?.agentCount ?? lanes.length} / ${summary?.sessionCount ?? "—"}`}
              detail={`${summary?.taskCount ?? "—"} tasks observed`}
            />
            <SummaryCard
              label="Events"
              value={String(summary?.eventCount ?? events.length)}
              detail={`${summary?.failedCount ?? 0} failed · ${summary?.rejectedCount ?? 0} rejected`}
            />
          </Box>

          <Paper variant="outlined" sx={{ p: 2, mb: 2, borderRadius: 3 }}>
            <Stack
              direction={{ xs: "column", md: "row" }}
              alignItems={{ md: "center" }}
              justifyContent="space-between"
              spacing={1.5}
            >
              <Stack direction="row" gap={1} flexWrap="wrap">
                <Chip
                  label={`Root agent: ${
                    summary?.rootAgentName ??
                    summary?.rootAgentId ??
                    "Unavailable"
                  }`}
                  variant="outlined"
                />
                <Chip
                  label={`Root task: ${
                    summary?.rootTaskName ??
                    shortId(summary?.rootTaskId ?? null) ??
                    "Unavailable"
                  }`}
                  variant="outlined"
                />
                {criticalPath.available && (
                  <Chip
                    color="primary"
                    label={`Critical path${
                      criticalPath.durationMs !== null
                        ? ` · ${formatDuration(criticalPath.durationMs)}`
                        : ""
                    }`}
                  />
                )}
              </Stack>
              {traceId && (
                <Stack
                  direction="row"
                  alignItems="center"
                  spacing={1}
                  sx={{ minWidth: 0 }}
                >
                  <Typography
                    variant="caption"
                    sx={{ fontFamily: "monospace", overflowWrap: "anywhere" }}
                  >
                    Trace {traceId}
                  </Typography>
                  {traceUrl && (
                    <Link
                      href={traceUrl}
                      target="_blank"
                      rel="noopener noreferrer"
                      aria-label="Open trace in Jaeger"
                      sx={{ display: "inline-flex", alignItems: "center", gap: 0.5 }}
                    >
                      Jaeger
                      <OpenInNewRoundedIcon fontSize="inherit" />
                    </Link>
                  )}
                </Stack>
              )}
            </Stack>
          </Paper>

          {partialSources.length > 0 && (
            <Alert severity="warning" sx={{ mb: 2 }}>
              This view is partial.{" "}
              {partialSources
                .map(([source, message]) => `${source}: ${message}`)
                .join(" · ")}
            </Alert>
          )}

          {(lineage.partial || lineage.cycleDetected) && (
            <Alert severity="warning" sx={{ mb: 2 }}>
              {lineage.cycleDetected
                ? "A lineage cycle was reported or inferred. Parent/child links may be incomplete."
                : "Only partial lineage is available. Some parent/child links may be missing."}
              {lineage.message ? ` ${lineage.message}` : ""}
            </Alert>
          )}

          {!criticalPath.available && (
            <Alert severity="info" sx={{ mb: 2 }}>
              Critical path unavailable
              {criticalPath.reason ? `: ${criticalPath.reason}` : "."}
            </Alert>
          )}

          <Paper variant="outlined" sx={{ borderRadius: 3, overflow: "hidden" }}>
            <Box sx={{ p: 2, borderBottom: 1, borderColor: "divider" }}>
              <Typography variant="h6">Agent swimlanes</Typography>
              <Typography variant="body2" color="text.secondary">
                Events share a common time axis. Select an event for safe
                details. Dense lanes show {EVENTS_PER_LANE} events at a time.
              </Typography>
            </Box>

            {events.length === 0 ? (
              <Alert severity="info" sx={{ m: 2 }}>
                No timestamped run events or tasks are available to plot.
              </Alert>
            ) : (
              <>
                <Box sx={{ overflowX: "auto" }}>
                  <Box sx={{ minWidth: 940 }}>
                    <Box
                      sx={{
                        display: "grid",
                        gridTemplateColumns: "190px minmax(720px, 1fr)",
                        borderBottom: 1,
                        borderColor: "divider",
                      }}
                    >
                      <Box sx={{ p: 1.5 }}>
                        <Typography variant="caption" color="text.secondary">
                          Agent
                        </Typography>
                      </Box>
                      <Box sx={{ position: "relative", minHeight: 48, mx: 1 }}>
                        {[0, 0.25, 0.5, 0.75, 1].map((ratio) => {
                          const timestamp =
                            range.start + (range.end - range.start) * ratio;
                          return (
                            <Typography
                              key={ratio}
                              variant="caption"
                              color="text.secondary"
                              sx={{
                                position: "absolute",
                                left: `${ratio * 100}%`,
                                top: 14,
                                transform:
                                  ratio === 0
                                    ? "none"
                                    : ratio === 1
                                      ? "translateX(-100%)"
                                      : "translateX(-50%)",
                                whiteSpace: "nowrap",
                              }}
                            >
                              {new Date(timestamp).toLocaleTimeString()}
                            </Typography>
                          );
                        })}
                      </Box>
                    </Box>

                    {visibleLanes.map((lane) => {
                      const eventPage = laneEventPages[lane.key] ?? 0;
                      const eventStart = eventPage * EVENTS_PER_LANE;
                      const visibleEvents = lane.events.slice(
                        eventStart,
                        eventStart + EVENTS_PER_LANE,
                      );
                      const { positioned, tracks } = positionEvents(
                        visibleEvents,
                        range.start,
                        range.end,
                      );
                      const laneHeight = tracks * 36 + 20;
                      const hasPreviousEvents = eventPage > 0;
                      const hasNextEvents =
                        eventStart + visibleEvents.length < lane.events.length;

                      return (
                        <Box
                          key={lane.key}
                          sx={{
                            display: "grid",
                            gridTemplateColumns: "190px minmax(720px, 1fr)",
                            borderBottom: 1,
                            borderColor: "divider",
                            minHeight: laneHeight,
                          }}
                        >
                          <Box
                            sx={{
                              p: 1.5,
                              borderRight: 1,
                              borderColor: "divider",
                              minWidth: 0,
                            }}
                          >
                            <Typography variant="body2" fontWeight={600} noWrap>
                              {lane.name}
                            </Typography>
                            <Typography variant="caption" color="text.secondary">
                              {lane.events.length > EVENTS_PER_LANE
                                ? `${eventStart + 1}–${eventStart + visibleEvents.length} of `
                                : ""}
                              {lane.events.length} event
                              {lane.events.length === 1 ? "" : "s"}
                            </Typography>
                            {(hasPreviousEvents || hasNextEvents) && (
                              <Stack direction="row" spacing={0.5} sx={{ mt: 0.5 }}>
                                <Button
                                  size="small"
                                  sx={{ px: 0.5, minWidth: 0 }}
                                  disabled={!hasPreviousEvents}
                                  onClick={() => {
                                    setLaneEventPages((pages) => ({
                                      ...pages,
                                      [lane.key]: Math.max(0, eventPage - 1),
                                    }));
                                    setSelectedEventId(null);
                                  }}
                                >
                                  Prev
                                </Button>
                                <Button
                                  size="small"
                                  sx={{ px: 0.5, minWidth: 0 }}
                                  disabled={!hasNextEvents}
                                  onClick={() => {
                                    setLaneEventPages((pages) => ({
                                      ...pages,
                                      [lane.key]: eventPage + 1,
                                    }));
                                    setSelectedEventId(null);
                                  }}
                                >
                                  Next
                                </Button>
                              </Stack>
                            )}
                          </Box>

                          <Box
                            sx={{
                              position: "relative",
                              minHeight: laneHeight,
                              mx: 1,
                              backgroundImage: (theme) =>
                                `linear-gradient(to right, ${alpha(
                                  theme.palette.divider,
                                  0.55,
                                )} 1px, transparent 1px)`,
                              backgroundSize: "25% 100%",
                            }}
                          >
                            {positioned.map(({ event, left, width, track }) => {
                              const palette = eventPalette(event.status);
                              const isSelected = event.id === selectedEventId;
                              return (
                                <Tooltip
                                  key={event.id}
                                  title={`${event.label} · ${formatDuration(
                                    event.durationMs,
                                  )} · ${event.status}`}
                                  enterDelay={400}
                                >
                                  <Box
                                    component="button"
                                    type="button"
                                    onClick={() =>
                                      setSelectedEventId(
                                        isSelected ? null : event.id,
                                      )
                                    }
                                    aria-pressed={isSelected}
                                    aria-label={`${event.label}, ${event.status}, ${formatDate(
                                      event.timestamp,
                                    )}`}
                                    sx={(theme) => ({
                                      position: "absolute",
                                      left: `${left}%`,
                                      width: `${width}%`,
                                      minWidth: 12,
                                      maxWidth: "100%",
                                      top: track * 36 + 9,
                                      height: 28,
                                      px: 0.75,
                                      borderRadius: 1,
                                      border: "2px solid",
                                      borderColor: event.critical
                                        ? "primary.main"
                                        : `${palette}.main`,
                                      bgcolor: alpha(
                                        theme.palette[palette].main,
                                        isSelected ? 0.35 : 0.2,
                                      ),
                                      color: "text.primary",
                                      boxShadow: event.critical
                                        ? `0 0 0 2px ${alpha(
                                            theme.palette.primary.main,
                                            0.2,
                                          )}`
                                        : "none",
                                      cursor: "pointer",
                                      display: "flex",
                                      alignItems: "center",
                                      gap: 0.5,
                                      overflow: "hidden",
                                      zIndex: isSelected ? 3 : event.critical ? 2 : 1,
                                      "&:focus-visible": {
                                        outline: `3px solid ${alpha(
                                          theme.palette.primary.main,
                                          0.5,
                                        )}`,
                                        outlineOffset: 2,
                                      },
                                    })}
                                  >
                                    {event.parentTaskId && (
                                      <AccountTreeRoundedIcon
                                        aria-label="Child task"
                                        sx={{ fontSize: 14, flex: "0 0 auto" }}
                                      />
                                    )}
                                    {event.isHandoff && (
                                      <SwapHorizRoundedIcon
                                        aria-label="Handoff"
                                        sx={{ fontSize: 14, flex: "0 0 auto" }}
                                      />
                                    )}
                                    {event.attempt !== null && (
                                      <Box
                                        component="span"
                                        sx={{
                                          flex: "0 0 auto",
                                          px: 0.4,
                                          borderRadius: 0.5,
                                          border: 1,
                                          borderColor: "currentColor",
                                          fontSize: "0.62rem",
                                          lineHeight: 1.35,
                                          fontWeight: 700,
                                        }}
                                      >
                                        A{event.attempt}
                                      </Box>
                                    )}
                                    <Typography
                                      component="span"
                                      variant="caption"
                                      fontWeight={600}
                                      noWrap
                                    >
                                      {event.label}
                                      {["failed", "rejected"].includes(
                                        event.status.toLowerCase(),
                                      )
                                        ? ` · ${event.status.toUpperCase()}`
                                        : ""}
                                    </Typography>
                                  </Box>
                                </Tooltip>
                              );
                            })}
                          </Box>
                        </Box>
                      );
                    })}
                  </Box>
                </Box>

                {lanes.length > LANES_PER_PAGE && (
                  <TablePagination
                    component="div"
                    count={lanes.length}
                    page={lanePage}
                    rowsPerPage={LANES_PER_PAGE}
                    rowsPerPageOptions={[LANES_PER_PAGE]}
                    labelRowsPerPage="Agent lanes per page"
                    onPageChange={(_, nextPage) => {
                      setLanePage(nextPage);
                      setSelectedEventId(null);
                    }}
                  />
                )}
              </>
            )}
          </Paper>

          <EventDetails
            event={selectedEvent}
            onClose={() => setSelectedEventId(null)}
          />
        </>
      )}
    </Box>
  );
}
