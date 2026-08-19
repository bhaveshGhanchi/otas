import type {
  CriticalPath,
  LineageHealth,
  RunEvent,
  RunRecord,
  RunSummary,
  RunTreeNode,
} from "./types/runObservability";

type JsonRecord = Record<string, unknown>;

export function asRecord(value: unknown): JsonRecord | null {
  return value !== null && typeof value === "object" && !Array.isArray(value)
    ? (value as JsonRecord)
    : null;
}

function valueFrom(sources: JsonRecord[], keys: string[]): unknown {
  for (const source of sources) {
    for (const key of keys) {
      const value = source[key];
      if (value !== undefined && value !== null && value !== "") return value;
    }
  }
  return null;
}

function stringFrom(sources: JsonRecord[], keys: string[]): string | null {
  const value = valueFrom(sources, keys);
  if (typeof value === "string") return value;
  if (typeof value === "number") return String(value);
  return null;
}

function numberFrom(sources: JsonRecord[], keys: string[]): number | null {
  const value = valueFrom(sources, keys);
  if (typeof value === "number" && Number.isFinite(value)) return value;
  if (typeof value === "string" && value.trim() !== "") {
    const parsed = Number(value);
    return Number.isFinite(parsed) ? parsed : null;
  }
  return null;
}

function booleanFrom(sources: JsonRecord[], keys: string[]): boolean | null {
  const value = valueFrom(sources, keys);
  if (typeof value === "boolean") return value;
  if (value === 1 || value === "true") return true;
  if (value === 0 || value === "false") return false;
  return null;
}

export function responsePayload(value: unknown): unknown {
  const record = asRecord(value);
  if (!record) return value;
  return (
    record.response_body ??
    record.response ??
    record.payload ??
    record.data ??
    value
  );
}

export function apiErrorMessage(
  value: unknown,
  fallback = "The request could not be completed.",
): string {
  const record = asRecord(value);
  if (!record) return fallback;
  return (
    stringFrom(
      [record],
      ["status_description", "detail", "message", "error_description", "error"],
    ) ?? fallback
  );
}

export function assertApiSuccess(value: unknown): void {
  const record = asRecord(value);
  if (!record || record.status === undefined) return;
  if (
    record.status !== 1 &&
    record.status !== "1" &&
    record.status !== "success" &&
    record.status !== true
  ) {
    throw new Error(apiErrorMessage(value));
  }
}

function candidateRecords(value: unknown): JsonRecord[] {
  const root = asRecord(value);
  const payload = asRecord(responsePayload(value));
  const data = payload ? asRecord(payload.data) : null;
  return [payload, data, root].filter((item): item is JsonRecord => item !== null);
}

function collectionFrom(value: unknown, keys: string[]): unknown[] {
  const payload = responsePayload(value);
  if (Array.isArray(payload)) return payload;

  for (const record of candidateRecords(value)) {
    for (const key of keys) {
      if (Array.isArray(record[key])) return record[key];
    }
  }
  return [];
}

function statusFrom(
  sources: JsonRecord[],
  statusCode: number | null = null,
): string {
  const explicit = stringFrom(sources, ["status", "state", "outcome", "result"]);
  if (explicit) return explicit.toLowerCase();
  if (statusCode !== null) {
    if (statusCode >= 500) return "failed";
    if (statusCode >= 400) return "rejected";
    if (statusCode >= 200 && statusCode < 300) return "completed";
  }
  return "unknown";
}

function durationFrom(
  sources: JsonRecord[],
  startedAt: string | null,
  endedAt: string | null,
): number | null {
  const explicit = numberFrom(sources, [
    "duration_ms",
    "latency_ms",
    "elapsed_ms",
  ]);
  if (explicit !== null) return Math.max(0, explicit);
  if (!startedAt || !endedAt) return null;
  const duration = Date.parse(endedAt) - Date.parse(startedAt);
  return Number.isFinite(duration) ? Math.max(0, duration) : null;
}

export function normalizeRun(value: unknown): RunRecord | null {
  const run = asRecord(value);
  if (!run) return null;
  const rootAgent =
    asRecord(run.root_agent) ?? asRecord(run.agent) ?? asRecord(run.rootAgent);
  const rootTask = asRecord(run.root_task) ?? asRecord(run.task);
  const counts = asRecord(run.counts) ?? asRecord(run.summary);
  const sources = [run, counts].filter(
    (item): item is JsonRecord => item !== null,
  );

  const id = stringFrom(sources, ["id", "run_id", "runId"]);
  if (!id) return null;

  return {
    id,
    status: statusFrom(sources),
    startedAt: stringFrom(sources, [
      "started_at",
      "start_time",
      "start_at",
      "created_at",
    ]),
    endedAt: stringFrom(sources, [
      "ended_at",
      "end_time",
      "completed_at",
      "finished_at",
      "updated_at",
    ]),
    rootAgentId:
      stringFrom(sources, ["root_agent_id", "agent_id"]) ??
      (rootAgent ? stringFrom([rootAgent], ["id", "agent_id"]) : null),
    rootAgentName:
      stringFrom(sources, ["root_agent_name", "agent_name"]) ??
      (rootAgent ? stringFrom([rootAgent], ["name", "display_name"]) : null),
    rootTaskId:
      stringFrom(sources, ["root_task_id", "task_id"]) ??
      (rootTask ? stringFrom([rootTask], ["id", "task_id"]) : null),
    rootTaskName:
      stringFrom(sources, ["root_task_name", "task_name", "name"]) ??
      (rootTask
        ? stringFrom([rootTask], ["name", "label", "task_name"])
        : null),
    traceId: stringFrom(sources, ["trace_id", "traceId"]),
    agentCount: numberFrom(sources, [
      "agent_count",
      "agents_count",
      "unique_agent_count",
    ]),
    sessionCount: numberFrom(sources, [
      "session_count",
      "sessions_count",
      "unique_session_count",
    ]),
    eventCount: numberFrom(sources, ["event_count", "events_count"]),
    taskCount: numberFrom(sources, ["task_count", "tasks_count"]),
    metadata: asRecord(run.metadata) ?? undefined,
  };
}

export function normalizeRunList(value: unknown): {
  runs: RunRecord[];
  total: number | null;
} {
  const runs = collectionFrom(value, ["runs", "results", "items"])
    .map(normalizeRun)
    .filter((run): run is RunRecord => run !== null);
  const records = candidateRecords(value);
  const pagination = records
    .map((record) => asRecord(record.pagination))
    .find((record): record is JsonRecord => record !== null);
  const total = numberFrom(
    pagination ? [...records, pagination] : records,
    ["total", "count", "total_count", "total_runs"],
  );
  return { runs, total };
}

export function normalizeRunSummary(
  value: unknown,
  fallback: RunRecord | null,
): RunSummary | null {
  const payload = asRecord(responsePayload(value));
  const summary = payload
    ? asRecord(payload.summary) ?? asRecord(payload.run) ?? payload
    : null;
  const summaryId = summary
    ? stringFrom([summary], ["id", "run_id", "runId"])
    : null;
  const normalizedSummary = summary
    ? normalizeRun({
        ...summary,
        id: summaryId ?? fallback?.id,
      })
    : null;
  const base = fallback ?? normalizedSummary;
  if (!base) return null;
  const normalized = normalizedSummary
    ? {
        ...base,
        ...normalizedSummary,
        status:
          normalizedSummary.status === "unknown"
            ? base.status
            : normalizedSummary.status,
        startedAt: normalizedSummary.startedAt ?? base.startedAt,
        endedAt: normalizedSummary.endedAt ?? base.endedAt,
        rootAgentId: normalizedSummary.rootAgentId ?? base.rootAgentId,
        rootAgentName: normalizedSummary.rootAgentName ?? base.rootAgentName,
        rootTaskId: normalizedSummary.rootTaskId ?? base.rootTaskId,
        rootTaskName: normalizedSummary.rootTaskName ?? base.rootTaskName,
        traceId: normalizedSummary.traceId ?? base.traceId,
        agentCount: normalizedSummary.agentCount ?? base.agentCount,
        sessionCount: normalizedSummary.sessionCount ?? base.sessionCount,
        eventCount: normalizedSummary.eventCount ?? base.eventCount,
        taskCount: normalizedSummary.taskCount ?? base.taskCount,
      }
    : base;
  const sources = [summary].filter(
    (item): item is JsonRecord => item !== null,
  );
  return {
    ...normalized,
    durationMs: durationFrom(
      sources,
      normalized.startedAt,
      normalized.endedAt,
    ),
    failedCount: numberFrom(sources, [
      "failed_count",
      "failure_count",
      "failed_events",
    ]),
    rejectedCount: numberFrom(sources, [
      "rejected_count",
      "rejection_count",
      "rejected_events",
    ]),
  };
}

function sanitizedText(value: string): string {
  return value
    .replace(/Bearer\s+[A-Za-z0-9._~+/=-]+/gi, "Bearer [redacted]")
    .replace(
      /((?:api[_-]?key|token|secret|password)\s*[:=]\s*)[^\s,;]+/gi,
      "$1[redacted]",
    )
    .slice(0, 500);
}

const SAFE_METADATA_KEYS = new Set([
  "agent_name",
  "attempt",
  "category",
  "finish_reason",
  "handoff_from",
  "handoff_to",
  "model",
  "operation",
  "outcome",
  "parent_task_id",
  "provider",
  "queue",
  "retry",
  "retry_reason",
  "service",
  "task_id",
  "task_name",
  "task_type",
  "tool",
]);

function privacySafeMetadata(records: JsonRecord[]): JsonRecord {
  const result: JsonRecord = {};
  for (const record of records) {
    for (const [key, value] of Object.entries(record)) {
      if (!SAFE_METADATA_KEYS.has(key) || result[key] !== undefined) continue;
      if (typeof value === "string") result[key] = sanitizedText(value);
      if (typeof value === "number" || typeof value === "boolean") {
        result[key] = value;
      }
    }
  }
  return result;
}

function handoffFrom(sources: JsonRecord[], type: string): boolean {
  const explicit = booleanFrom(sources, ["is_handoff", "handoff"]);
  return (
    explicit === true ||
    type.toLowerCase().includes("handoff") ||
    valueFrom(sources, ["handoff_id", "handoff_from", "handoff_to"]) !== null
  );
}

export function normalizeRunEvents(value: unknown): RunEvent[] {
  return collectionFrom(value, ["events", "results", "items"])
    .map((item, index): RunEvent | null => {
      const event = asRecord(item);
      if (!event) return null;
      const metadata = asRecord(event.metadata);
      const properties = asRecord(event.custom_properties);
      const agent = asRecord(event.agent);
      const sources = [event, metadata, properties].filter(
        (record): record is JsonRecord => record !== null,
      );
      const id =
        stringFrom(sources, ["event_id", "id", "span_id"]) ?? `event-${index}`;
      const type =
        stringFrom(sources, [
          "event_type",
          "type",
          "method",
          "operation",
          "name",
        ]) ?? "EVENT";
      const timestamp = stringFrom(sources, [
        "event_time",
        "timestamp",
        "started_at",
        "start_time",
        "created_at",
      ]);
      if (!timestamp || !Number.isFinite(Date.parse(timestamp))) return null;
      const endTimestamp = stringFrom(sources, [
        "ended_at",
        "end_time",
        "completed_at",
        "finished_at",
      ]);
      const statusCode = numberFrom(sources, ["status_code", "http_status"]);
      const status = statusFrom(sources, statusCode);
      const label =
        stringFrom(sources, [
          "task_name",
          "label",
          "operation_name",
          "path",
          "name",
        ]) ?? type;

      return {
        id,
        agentId:
          stringFrom(sources, ["agent_id"]) ??
          (agent ? stringFrom([agent], ["id", "agent_id"]) : null),
        agentName:
          stringFrom(sources, ["agent_name"]) ??
          (agent ? stringFrom([agent], ["name", "display_name"]) : null),
        taskId: stringFrom(sources, ["task_id"]),
        parentTaskId: stringFrom(sources, [
          "parent_task_id",
          "parent_id",
          "parentTaskId",
        ]),
        sessionId: stringFrom(sources, ["agent_session_id", "session_id"]),
        type,
        label,
        status,
        statusCode,
        timestamp,
        endTimestamp,
        durationMs: durationFrom(sources, timestamp, endTimestamp),
        attempt: numberFrom(sources, [
          "attempt",
          "attempt_number",
          "retry_count",
        ]),
        isHandoff: handoffFrom(sources, type),
        traceId: stringFrom(sources, ["trace_id", "traceId"]),
        spanId: stringFrom(sources, ["span_id", "spanId"]),
        error: (() => {
          const error = stringFrom(sources, [
            "error",
            "error_message",
            "failure_reason",
          ]);
          return error ? sanitizedText(error) : null;
        })(),
        metadata: privacySafeMetadata(
          [metadata, properties].filter(
            (record): record is JsonRecord => record !== null,
          ),
        ),
      };
    })
    .filter((event): event is RunEvent => event !== null)
    .sort((a, b) => Date.parse(a.timestamp) - Date.parse(b.timestamp));
}

function normalizeTreeNode(
  value: JsonRecord,
  parentId: string | null,
  index: number,
): RunTreeNode {
  const agent = asRecord(value.agent);
  const metadata = asRecord(value.metadata);
  const sources = [value, metadata].filter(
    (record): record is JsonRecord => record !== null,
  );
  const id =
    stringFrom(sources, ["task_id", "id", "node_id", "span_id"]) ??
    `task-${index}`;
  const startedAt = stringFrom(sources, [
    "started_at",
    "start_time",
    "created_at",
  ]);
  const endedAt = stringFrom(sources, [
    "ended_at",
    "end_time",
    "completed_at",
    "finished_at",
  ]);
  const name =
    stringFrom(sources, ["task_name", "name", "label", "operation"]) ??
    `Task ${id.slice(0, 8)}`;
  return {
    id,
    parentId:
      stringFrom(sources, [
        "parent_task_id",
        "parent_id",
        "parentTaskId",
      ]) ?? parentId,
    agentId:
      stringFrom(sources, ["agent_id"]) ??
      (agent ? stringFrom([agent], ["id", "agent_id"]) : null),
    agentName:
      stringFrom(sources, ["agent_name"]) ??
      (agent ? stringFrom([agent], ["name", "display_name"]) : null),
    name,
    status: statusFrom(sources),
    startedAt,
    endedAt,
    durationMs: durationFrom(sources, startedAt, endedAt),
    attempt: numberFrom(sources, [
      "attempt",
      "attempt_number",
      "retry_count",
    ]),
    isHandoff: handoffFrom(sources, name),
    traceId: stringFrom(sources, ["trace_id", "traceId"]),
    spanId: stringFrom(sources, ["span_id", "spanId"]),
  };
}

export function normalizeRunTree(value: unknown): {
  nodes: RunTreeNode[];
  inferredCycle: boolean;
} {
  const records = candidateRecords(value);
  let source: unknown =
    collectionFrom(value, ["nodes", "tasks", "items", "results"]);
  if (Array.isArray(source) && source.length === 0) {
    source =
      valueFrom(records, ["tree", "root", "run_tree", "task_tree"]) ?? [];
  }

  const nodes: RunTreeNode[] = [];
  const seen = new Set<string>();
  let inferredCycle = false;

  const visit = (
    item: unknown,
    parentId: string | null,
    ancestors: Set<string>,
  ) => {
    if (Array.isArray(item)) {
      item.forEach((child) => visit(child, parentId, ancestors));
      return;
    }
    const record = asRecord(item);
    if (!record) return;
    const node = normalizeTreeNode(record, parentId, nodes.length);
    if (ancestors.has(node.id)) {
      inferredCycle = true;
      return;
    }
    if (!seen.has(node.id)) {
      seen.add(node.id);
      nodes.push(node);
    }
    const nextAncestors = new Set(ancestors);
    nextAncestors.add(node.id);
    const children =
      record.children ?? record.tasks ?? record.nodes ?? record.descendants;
    if (children !== undefined) visit(children, node.id, nextAncestors);
  };

  visit(source, null, new Set());
  const parentById = new Map(
    nodes.map((node) => [node.id, node.parentId] as const),
  );
  for (const node of nodes) {
    const ancestors = new Set<string>();
    let currentId: string | null = node.id;
    while (currentId) {
      if (ancestors.has(currentId)) {
        inferredCycle = true;
        break;
      }
      ancestors.add(currentId);
      currentId = parentById.get(currentId) ?? null;
    }
    if (inferredCycle) break;
  }
  return { nodes, inferredCycle };
}

function idsFrom(value: unknown, keys: string[]): Set<string> {
  const result = new Set<string>();
  const records = candidateRecords(value);
  const candidates: unknown[] = [];
  for (const record of records) {
    for (const key of keys) candidates.push(record[key]);
  }
  for (const candidate of candidates) {
    if (!Array.isArray(candidate)) continue;
    for (const item of candidate) {
      if (typeof item === "string" || typeof item === "number") {
        result.add(String(item));
        continue;
      }
      const record = asRecord(item);
      const id = record
        ? stringFrom([record], ["event_id", "task_id", "id", "span_id"])
        : null;
      if (id) result.add(id);
    }
  }
  return result;
}

export function normalizeCriticalPath(value: unknown): CriticalPath {
  const records = candidateRecords(value);
  const pathRecord =
    records.map((record) => asRecord(record.critical_path)).find(Boolean) ??
    null;
  const sources = pathRecord ? [pathRecord, ...records] : records;
  const pathEvents = records
    .map((record) => record.critical_path)
    .find((candidate): candidate is unknown[] => Array.isArray(candidate));
  const eventIds = idsFrom(value, [
    "event_ids",
    "critical_event_ids",
    "events",
    "path",
  ]);
  const taskIds = idsFrom(value, [
    "task_ids",
    "critical_task_ids",
    "tasks",
  ]);
  if (pathRecord) {
    for (const id of idsFrom(pathRecord, [
      "event_ids",
      "critical_event_ids",
      "events",
      "path",
    ])) {
      eventIds.add(id);
    }
    for (const id of idsFrom(pathRecord, [
      "task_ids",
      "critical_task_ids",
      "tasks",
    ])) {
      taskIds.add(id);
    }
  }
  for (const item of pathEvents ?? []) {
    const event = asRecord(item);
    const eventId = event
      ? stringFrom([event], ["event_id", "id", "span_id"])
      : null;
    if (eventId) eventIds.add(eventId);
    const taskId = event ? stringFrom([event], ["task_id"]) : null;
    if (taskId) taskIds.add(taskId);
  }
  const explicitAvailable = booleanFrom(sources, [
    "available",
    "is_available",
    "computed",
    "valid",
  ]);
  const issues = valueFrom(sources, ["issues"]);
  const reason = stringFrom(sources, [
    "reason",
    "unavailable_reason",
    "message",
  ]) ?? (Array.isArray(issues) ? issues.map(String).join(", ") : null);
  return {
    available:
      explicitAvailable ?? (eventIds.size > 0 || taskIds.size > 0),
    eventIds,
    taskIds,
    durationMs: numberFrom(sources, [
      "duration_ms",
      "critical_duration_ms",
      "critical_path_duration_ms",
      "total_latency_ms",
    ]),
    reason,
  };
}

export function normalizeLineageHealth(
  value: unknown,
  inferredCycle: boolean,
): LineageHealth {
  const records = candidateRecords(value);
  const lineage =
    records.map((record) => asRecord(record.lineage)).find(Boolean) ?? null;
  const sources = lineage ? [lineage, ...records] : records;
  const complete = booleanFrom(sources, [
    "lineage_complete",
    "complete",
    "is_complete",
  ]);
  const partial =
    booleanFrom(sources, ["partial_lineage", "partial", "is_partial"]) ===
      true || complete === false;
  const cycleDetected =
    inferredCycle ||
    booleanFrom(sources, [
      "cycle_detected",
      "has_cycle",
      "cyclic",
    ]) === true;
  return {
    partial,
    cycleDetected,
    message: stringFrom(sources, [
      "lineage_message",
      "lineage_warning",
      "warning",
      "message",
    ]),
  };
}
