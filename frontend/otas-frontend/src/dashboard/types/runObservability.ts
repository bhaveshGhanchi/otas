export type RunStatus =
  | "queued"
  | "running"
  | "completed"
  | "succeeded"
  | "failed"
  | "rejected"
  | "cancelled"
  | "unknown"
  | string;

export interface RunRecord {
  id: string;
  status: RunStatus;
  startedAt: string | null;
  endedAt: string | null;
  rootAgentId: string | null;
  rootAgentName: string | null;
  rootTaskId: string | null;
  rootTaskName: string | null;
  traceId: string | null;
  agentCount: number | null;
  sessionCount: number | null;
  eventCount: number | null;
  taskCount: number | null;
  metadata?: Record<string, unknown>;
}

export interface RunSummary extends RunRecord {
  durationMs: number | null;
  failedCount: number | null;
  rejectedCount: number | null;
}

export interface RunTreeNode {
  id: string;
  parentId: string | null;
  agentId: string | null;
  agentName: string | null;
  name: string;
  status: RunStatus;
  startedAt: string | null;
  endedAt: string | null;
  durationMs: number | null;
  attempt: number | null;
  isHandoff: boolean;
  traceId: string | null;
  spanId: string | null;
}

export interface RunEvent {
  id: string;
  agentId: string | null;
  agentName: string | null;
  taskId: string | null;
  parentTaskId: string | null;
  sessionId: string | null;
  type: string;
  label: string;
  status: RunStatus;
  statusCode: number | null;
  timestamp: string;
  endTimestamp: string | null;
  durationMs: number | null;
  attempt: number | null;
  isHandoff: boolean;
  traceId: string | null;
  spanId: string | null;
  error: string | null;
  metadata: Record<string, unknown>;
}

export interface CriticalPath {
  available: boolean;
  eventIds: Set<string>;
  taskIds: Set<string>;
  durationMs: number | null;
  reason: string | null;
}

export interface LineageHealth {
  partial: boolean;
  cycleDetected: boolean;
  message: string | null;
}
