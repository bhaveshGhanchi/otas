import { useCallback, useEffect, useMemo, useState } from "react";
import { useNavigate } from "react-router-dom";
import {
  Alert,
  Box,
  Button,
  Chip,
  CircularProgress,
  Paper,
  Stack,
  Table,
  TableBody,
  TableCell,
  TableContainer,
  TableHead,
  TablePagination,
  TableRow,
  Typography,
} from "@mui/material";
import RefreshRoundedIcon from "@mui/icons-material/RefreshRounded";
import VisibilityRoundedIcon from "@mui/icons-material/VisibilityRounded";
import { useAuth } from "../../AuthContext";
import { AGENT_RUN_LIST_V1_ENDPOINT } from "../../constants";
import {
  apiErrorMessage,
  assertApiSuccess,
  normalizeRunList,
} from "../runObservabilityApi";
import type { RunRecord } from "../types/runObservability";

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

function formatDate(value: string | null): string {
  if (!value) return "—";
  const timestamp = Date.parse(value);
  return Number.isFinite(timestamp)
    ? new Date(timestamp).toLocaleString()
    : "Unavailable";
}

function countLabel(value: number | null, label: string): string {
  return value === null ? `${label} —` : `${value} ${label}`;
}

export default function Runs({
  projectId,
}: {
  projectId: string | undefined;
}) {
  const { accessToken } = useAuth();
  const navigate = useNavigate();
  const [runs, setRuns] = useState<RunRecord[]>([]);
  const [total, setTotal] = useState<number | null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [page, setPage] = useState(0);
  const [rowsPerPage, setRowsPerPage] = useState(20);
  const [refreshKey, setRefreshKey] = useState(0);

  const loadRuns = useCallback(
    async (signal: AbortSignal) => {
      if (!accessToken || !projectId) {
        setRuns([]);
        setTotal(0);
        return;
      }

      setLoading(true);
      setError(null);
      try {
        const url = new URL(AGENT_RUN_LIST_V1_ENDPOINT, window.location.origin);
        url.searchParams.set("limit", String(rowsPerPage));
        url.searchParams.set("offset", String(page * rowsPerPage));
        url.searchParams.set("page", String(page + 1));
        url.searchParams.set("page_size", String(rowsPerPage));

        const response = await fetch(url.toString(), {
          signal,
          headers: {
            "X-OTAS-USER-TOKEN": accessToken,
            "X-OTAS-PROJECT-ID": projectId,
          },
        });
        const data: unknown = await response.json().catch(() => null);
        if (!response.ok) {
          throw new Error(
            apiErrorMessage(data, `Run list request failed (${response.status}).`),
          );
        }
        assertApiSuccess(data);
        const normalized = normalizeRunList(data);
        setRuns(normalized.runs);
        setTotal(normalized.total);
      } catch (requestError) {
        if (requestError instanceof DOMException && requestError.name === "AbortError") {
          return;
        }
        setRuns([]);
        setTotal(0);
        setError(
          requestError instanceof Error
            ? requestError.message
            : "Unable to load runs.",
        );
      } finally {
        if (!signal.aborted) setLoading(false);
      }
    },
    [accessToken, page, projectId, rowsPerPage],
  );

  useEffect(() => {
    const controller = new AbortController();
    void loadRuns(controller.signal);
    return () => controller.abort();
  }, [loadRuns, refreshKey]);

  useEffect(() => {
    setPage(0);
  }, [projectId]);

  const visibleRuns = useMemo(() => {
    if (runs.length <= rowsPerPage) return runs;
    const start = page * rowsPerPage;
    return runs.slice(start, start + rowsPerPage);
  }, [page, rowsPerPage, runs]);

  const paginationCount = useMemo(() => {
    if (total !== null) return total;
    if (runs.length > rowsPerPage) return runs.length;
    if (runs.length < rowsPerPage) return page * rowsPerPage + runs.length;
    return -1;
  }, [page, rowsPerPage, runs.length, total]);

  return (
    <Box sx={{ width: "100%", maxWidth: 1500 }}>
      <Stack
        direction={{ xs: "column", sm: "row" }}
        alignItems={{ sm: "center" }}
        justifyContent="space-between"
        spacing={2}
        sx={{ mb: 3 }}
      >
        <Box>
          <Typography component="h1" variant="h5" fontWeight={700}>
            Runs
          </Typography>
          <Typography variant="body2" color="text.secondary">
            Follow multi-agent work from the root task through every handoff.
          </Typography>
        </Box>
        <Button
          variant="outlined"
          startIcon={<RefreshRoundedIcon />}
          onClick={() => setRefreshKey((key) => key + 1)}
          disabled={loading || !projectId}
        >
          Refresh
        </Button>
      </Stack>

      {error && (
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
          {error}
        </Alert>
      )}

      {loading && runs.length === 0 && (
        <Box
          role="status"
          aria-label="Loading runs"
          sx={{ display: "flex", justifyContent: "center", py: 8 }}
        >
          <CircularProgress size={36} />
        </Box>
      )}

      {!loading && !error && runs.length === 0 && (
        <Paper
          variant="outlined"
          sx={{ p: { xs: 3, sm: 6 }, textAlign: "center", borderRadius: 3 }}
        >
          <Typography variant="h6">No runs yet</Typography>
          <Typography variant="body2" color="text.secondary" sx={{ mt: 1 }}>
            Runs will appear here after agents report run context for this
            project.
          </Typography>
        </Paper>
      )}

      {runs.length > 0 && (
        <Paper variant="outlined" sx={{ overflow: "hidden", borderRadius: 3 }}>
          <TableContainer sx={{ overflowX: "auto" }}>
            <Table aria-label="Project runs" sx={{ minWidth: 960 }}>
              <TableHead>
                <TableRow>
                  <TableCell>Run</TableCell>
                  <TableCell>Status</TableCell>
                  <TableCell>Started</TableCell>
                  <TableCell>Ended</TableCell>
                  <TableCell>Root agent / task</TableCell>
                  <TableCell>Observed</TableCell>
                  <TableCell align="right">Action</TableCell>
                </TableRow>
              </TableHead>
              <TableBody>
                {visibleRuns.map((run) => (
                  <TableRow key={run.id} hover>
                    <TableCell>
                      <Typography
                        variant="body2"
                        fontWeight={600}
                        sx={{ fontFamily: "monospace" }}
                      >
                        {run.id.length > 20
                          ? `${run.id.slice(0, 12)}…${run.id.slice(-6)}`
                          : run.id}
                      </Typography>
                      {run.traceId && (
                        <Typography
                          variant="caption"
                          color="text.secondary"
                          sx={{ fontFamily: "monospace" }}
                        >
                          trace {run.traceId.slice(0, 12)}…
                        </Typography>
                      )}
                    </TableCell>
                    <TableCell>
                      <Chip
                        size="small"
                        label={run.status}
                        color={statusColor(run.status)}
                        variant="outlined"
                      />
                    </TableCell>
                    <TableCell>
                      <Typography
                        component="time"
                        dateTime={run.startedAt ?? undefined}
                        variant="body2"
                      >
                        {formatDate(run.startedAt)}
                      </Typography>
                    </TableCell>
                    <TableCell>
                      <Typography
                        component="time"
                        dateTime={run.endedAt ?? undefined}
                        variant="body2"
                      >
                        {formatDate(run.endedAt)}
                      </Typography>
                    </TableCell>
                    <TableCell>
                      <Typography variant="body2" fontWeight={600}>
                        {run.rootAgentName ?? run.rootAgentId ?? "Unknown agent"}
                      </Typography>
                      <Typography
                        variant="caption"
                        color="text.secondary"
                        sx={{ display: "block", maxWidth: 260 }}
                        noWrap
                      >
                        {run.rootTaskName ?? run.rootTaskId ?? "Root task unavailable"}
                      </Typography>
                    </TableCell>
                    <TableCell>
                      <Stack direction="row" gap={0.75} flexWrap="wrap">
                        <Chip
                          size="small"
                          variant="outlined"
                          label={countLabel(run.agentCount, "agents")}
                        />
                        <Chip
                          size="small"
                          variant="outlined"
                          label={countLabel(run.sessionCount, "sessions")}
                        />
                        <Chip
                          size="small"
                          variant="outlined"
                          label={countLabel(run.eventCount, "events")}
                        />
                      </Stack>
                    </TableCell>
                    <TableCell align="right">
                      <Button
                        size="small"
                        variant="contained"
                        startIcon={<VisibilityRoundedIcon />}
                        aria-label={`View run ${run.id}`}
                        onClick={() =>
                          navigate(
                            `/dashboard/${projectId}/runs/${encodeURIComponent(run.id)}`,
                          )
                        }
                      >
                        View
                      </Button>
                    </TableCell>
                  </TableRow>
                ))}
              </TableBody>
            </Table>
          </TableContainer>
          <TablePagination
            component="div"
            count={paginationCount}
            page={page}
            rowsPerPage={rowsPerPage}
            onPageChange={(_, nextPage) => setPage(nextPage)}
            onRowsPerPageChange={(event) => {
              setRowsPerPage(Number.parseInt(event.target.value, 10));
              setPage(0);
            }}
            rowsPerPageOptions={[10, 20, 50]}
          />
        </Paper>
      )}
    </Box>
  );
}
