import Box from "@mui/material/Box";
import Stack from "@mui/material/Stack";
import Typography from "@mui/material/Typography";
import MenuItem from "@mui/material/MenuItem";
import Select from "@mui/material/Select";
import FormControl from "@mui/material/FormControl";
import InputLabel from "@mui/material/InputLabel";
import Chip from "@mui/material/Chip";
import IconButton from "@mui/material/IconButton";
import Dialog from "@mui/material/Dialog";
import DialogTitle from "@mui/material/DialogTitle";
import DialogContent from "@mui/material/DialogContent";
import CircularProgress from "@mui/material/CircularProgress";
import Alert from "@mui/material/Alert";
import OpenInFullIcon from "@mui/icons-material/OpenInFull";
import CloseIcon from "@mui/icons-material/Close";
import { useAuth } from "../../AuthContext";
import { useCallback, useEffect, useState } from "react";
import { useNavigate, useSearchParams } from "react-router-dom";
import {
  LineChart,
  Line,
  BarChart,
  Bar,
  XAxis,
  YAxis,
  CartesianGrid,
  Tooltip,
  Legend,
  ResponsiveContainer,
} from "recharts";
import {
  AGENT_PATH_TIMESERIES_ENDPOINT,
  AGENT_SESSION_LIST_V1_ENDPOINT,
  AGENT_LATENCY_PERCENTILES_ENDPOINT,
  AGENT_ERROR_COUNT_ENDPOINT,
  PROJECT_TOKEN_ANALYTICS_ENDPOINT,
} from "../../constants";
import type {
  ProjectTokenAnalyticsResponse,
  TokenUsageSource,
} from "../types/tokenAnalytics";

// ── helpers ───────────────────────────────────────────────────────────────────

function formatDate(d: Date) {
  return d.toISOString().split("T")[0];
}

function getLast7Days() {
  const end = new Date();
  const start = new Date();
  start.setDate(start.getDate() - 6);
  return { start: formatDate(start), end: formatDate(end) };
}

function formatTokenCount(value: number, compact = false) {
  return new Intl.NumberFormat("en-US", {
    maximumFractionDigits: 0,
    notation: compact ? "compact" : "standard",
  }).format(value);
}

function buildLast7DaysBuckets(): { date: string; sessions: number }[] {
  const buckets = [];
  for (let i = 6; i >= 0; i--) {
    const d = new Date();
    d.setDate(d.getDate() - i);
    buckets.push({ date: formatDate(d), sessions: 0 });
  }
  return buckets;
}

function pivotPathData(
  paths: { path: string; data: { date: string; count: number }[] }[],
) {
  const dateMap: Record<string, Record<string, number>> = {};
  for (const { path, data } of paths) {
    for (const { date, count } of data) {
      if (!dateMap[date]) dateMap[date] = {};
      dateMap[date][path] = count;
    }
  }
  return Object.entries(dateMap)
    .sort(([a], [b]) => a.localeCompare(b))
    .map(([date, vals]) => ({ date, ...vals }));
}

const LINE_COLORS = [
  "#2563eb",
  "#16a34a",
  "#dc2626",
  "#d97706",
  "#7c3aed",
  "#0891b2",
  "#db2777",
  "#65a30d",
];

// ── TimeseriesChart ───────────────────────────────────────────────────────────

function TimeseriesChart({
  paths,
  height = 220,
}: {
  paths: { path: string; data: { date: string; count: number }[] }[];
  height?: number;
}) {
  const chartData = pivotPathData(paths);
  const allPaths = paths.map((p) => p.path);

  if (chartData.length === 0) {
    return (
      <Box
        sx={{
          display: "flex",
          alignItems: "center",
          justifyContent: "center",
          height,
          width: "100%",
        }}
      >
        <Typography variant="body2" color="text.secondary">
          No data for this period
        </Typography>
      </Box>
    );
  }

  return (
    <ResponsiveContainer width="100%" height={height}>
      <LineChart
        data={chartData}
        margin={{ top: 8, right: 16, left: -10, bottom: 0 }}
      >
        <CartesianGrid strokeDasharray="3 3" stroke="rgba(0,0,0,0.06)" />
        <XAxis
          dataKey="date"
          tick={{ fontSize: 11 }}
          tickFormatter={(v) => v.slice(5)}
        />
        <YAxis tick={{ fontSize: 11 }} allowDecimals={false} />
        <Tooltip
          contentStyle={{ fontSize: 12, borderRadius: 8 }}
          labelFormatter={(l) => `Date: ${l}`}
        />
        <Legend wrapperStyle={{ fontSize: 12 }} />
        {allPaths.map((path, i) => (
          <Line
            key={path}
            type="monotone"
            dataKey={path}
            stroke={LINE_COLORS[i % LINE_COLORS.length]}
            strokeWidth={2}
            dot={{ r: 3 }}
            activeDot={{ r: 5 }}
          />
        ))}
      </LineChart>
    </ResponsiveContainer>
  );
}

// ── SessionsPerDayChart ───────────────────────────────────────────────────────

function SessionsPerDayChart({
  data,
  height = 220,
}: {
  data: { date: string; sessions: number }[];
  height?: number;
}) {
  if (data.every((d) => d.sessions === 0)) {
    return (
      <Box
        sx={{
          display: "flex",
          alignItems: "center",
          justifyContent: "center",
          height,
          width: "100%",
        }}
      >
        <Typography variant="body2" color="text.secondary">
          No sessions in the last 7 days
        </Typography>
      </Box>
    );
  }

  return (
    <ResponsiveContainer width="100%" height={height}>
      <LineChart
        data={data}
        margin={{ top: 8, right: 16, left: -10, bottom: 0 }}
      >
        <CartesianGrid strokeDasharray="3 3" stroke="rgba(0,0,0,0.06)" />
        <XAxis
          dataKey="date"
          tick={{ fontSize: 11 }}
          tickFormatter={(v) => v.slice(5)}
        />
        <YAxis tick={{ fontSize: 11 }} allowDecimals={false} />
        <Tooltip
          contentStyle={{ fontSize: 12, borderRadius: 8 }}
          labelFormatter={(l) => `Date: ${l}`}
          formatter={(value) => [value, "Sessions"]}
        />
        <Legend wrapperStyle={{ fontSize: 12 }} />
        <Line
          type="monotone"
          dataKey="sessions"
          name="Sessions"
          stroke="#2563eb"
          strokeWidth={2}
          dot={{ r: 3 }}
          activeDot={{ r: 5 }}
        />
      </LineChart>
    </ResponsiveContainer>
  );
}

// ── LatencyBarChart ───────────────────────────────────────────────────────────

function LatencyBarChart({
  data,
  height = 220,
}: {
  data: {
    date: string;
    p50: number | null;
    p95: number | null;
    p99: number | null;
  }[];
  height?: number;
}) {
  if (data.length === 0) {
    return (
      <Box
        sx={{
          display: "flex",
          alignItems: "center",
          justifyContent: "center",
          height,
          width: "100%",
        }}
      >
        <Typography variant="body2" color="text.secondary">
          No data for this period
        </Typography>
      </Box>
    );
  }

  return (
    <ResponsiveContainer width="100%" height={height}>
      <BarChart
        data={data}
        margin={{ top: 8, right: 16, left: -10, bottom: 0 }}
      >
        <CartesianGrid strokeDasharray="3 3" stroke="rgba(0,0,0,0.06)" />
        <XAxis
          dataKey="date"
          tick={{ fontSize: 11 }}
          tickFormatter={(v) => v.slice(5)}
        />
        <YAxis tick={{ fontSize: 11 }} unit="ms" />
        <Tooltip
          contentStyle={{ fontSize: 12, borderRadius: 8 }}
          labelFormatter={(l) => `Date: ${l}`}
          formatter={(value, name) => [
            `${value} ms`,
            name ?? "",
          ]}
        />
        <Legend wrapperStyle={{ fontSize: 12 }} />
        <Bar
          dataKey="p50"
          name="p50 (median)"
          fill="#2563eb"
          radius={[3, 3, 0, 0]}
        />
        <Bar dataKey="p95" name="p95" fill="#7c3aed" radius={[3, 3, 0, 0]} />
        <Bar dataKey="p99" name="p99" fill="#d97706" radius={[3, 3, 0, 0]} />
      </BarChart>
    </ResponsiveContainer>
  );
}

// ── ErrorCountChart ───────────────────────────────────────────────────────────

function ErrorCountChart({
  data,
  height = 220,
}: {
  data: { date: string; error_count: number }[];
  height?: number;
}) {
  if (data.length === 0) {
    return (
      <Box
        sx={{
          display: "flex",
          alignItems: "center",
          justifyContent: "center",
          height,
          width: "100%",
        }}
      >
        <Typography variant="body2" color="text.secondary">
          No errors in this period
        </Typography>
      </Box>
    );
  }

  return (
    <ResponsiveContainer width="100%" height={height}>
      <LineChart
        data={data}
        margin={{ top: 8, right: 16, left: -10, bottom: 0 }}
      >
        <CartesianGrid strokeDasharray="3 3" stroke="rgba(0,0,0,0.06)" />
        <XAxis
          dataKey="date"
          tick={{ fontSize: 11 }}
          tickFormatter={(v) => v.slice(5)}
        />
        <YAxis tick={{ fontSize: 11 }} allowDecimals={false} />
        <Tooltip
          contentStyle={{ fontSize: 12, borderRadius: 8 }}
          labelFormatter={(l) => `Date: ${l}`}
          formatter={(value) => [value, "Errors"]}
        />
        <Legend wrapperStyle={{ fontSize: 12 }} />
        <Line
          type="monotone"
          dataKey="error_count"
          name="Errors"
          stroke="#dc2626"
          strokeWidth={2}
          dot={{ r: 3 }}
          activeDot={{ r: 5 }}
        />
      </LineChart>
    </ResponsiveContainer>
  );
}

interface AnalyticsAgent {
  id: string;
  name: string;
  provider?: string;
  description?: string | null;
}

interface TokenChartRow {
  key: string;
  agentName: string;
  chartLabel: string;
  source: TokenUsageSource;
  sourceLabel: string;
  input_tokens: number;
  output_tokens: number;
  reasoning_tokens: number;
  total_tokens: number;
  eventsWithUsage: number;
  eventCount: number;
  coverageRatio: number;
}

function TokenUsageSection({
  data,
  agents,
  loading,
  error,
  start,
  end,
}: {
  data: ProjectTokenAnalyticsResponse | null;
  agents: AnalyticsAgent[];
  loading: boolean;
  error: string | null;
  start: string;
  end: string;
}) {
  const [displayLimit, setDisplayLimit] = useState("10");
  const agentNames = new Map(agents.map((agent) => [agent.id, agent.name]));
  const rows: TokenChartRow[] = (data?.agents ?? [])
    .flatMap((agent) =>
      (["reported", "estimated"] as const).flatMap((source) => {
        const usage = agent.sources[source];
        if (usage.event_count === 0) return [];
        const agentName =
          (agent.agent_id ? agentNames.get(agent.agent_id) : null) ??
          (agent.agent_id
            ? `Agent ${agent.agent_id.slice(0, 8)}`
            : "Unattributed events");
        const sourceLabel =
          source === "reported" ? "Provider-reported" : "CLI estimate";
        const shortenedName =
          agentName.length > 24 ? `${agentName.slice(0, 23)}…` : agentName;
        return [
          {
            key: `${agent.agent_id ?? "unattributed"}-${source}`,
            agentName,
            chartLabel: `${shortenedName} · ${sourceLabel} · ${formatTokenCount(usage.total_tokens, true)} total`,
            source,
            sourceLabel,
            input_tokens: usage.input_tokens,
            output_tokens: usage.output_tokens,
            reasoning_tokens: usage.reasoning_tokens,
            total_tokens: usage.total_tokens,
            eventsWithUsage: agent.events_with_usage,
            eventCount: agent.event_count,
            coverageRatio: agent.coverage_ratio,
          },
        ];
      }),
    )
    .sort(
      (left, right) =>
        right.total_tokens - left.total_tokens ||
        left.agentName.localeCompare(right.agentName),
    );
  const visibleRows =
    displayLimit === "all" ? rows : rows.slice(0, Number(displayLimit));
  const chartHeight = Math.max(280, visibleRows.length * 52);
  const hiddenCount = rows.length - visibleRows.length;
  const reportedTotal = data?.totals.sources.reported.total_tokens ?? 0;
  const estimatedTotal = data?.totals.sources.estimated.total_tokens ?? 0;

  return (
    <Box
      component="section"
      aria-labelledby="token-analytics-title"
      sx={{
        border: "1px solid",
        borderColor: "divider",
        borderRadius: 2,
        p: { xs: 1.5, sm: 2 },
        mb: 3,
        bgcolor: "background.paper",
        boxShadow: "0 1px 4px rgba(0,0,0,0.06)",
      }}
    >
      <Stack
        direction={{ xs: "column", sm: "row" }}
        alignItems={{ xs: "flex-start", sm: "center" }}
        justifyContent="space-between"
        spacing={1.5}
        sx={{ mb: 1.5 }}
      >
        <Box>
          <Typography id="token-analytics-title" variant="subtitle1" fontWeight={700}>
            Tokens by agent
          </Typography>
          <Typography variant="body2" color="text.secondary">
            Input, output, and reasoning usage · {start} → {end}
          </Typography>
        </Box>
        {rows.length > 10 && (
          <FormControl size="small" sx={{ minWidth: 145 }}>
            <InputLabel id="token-agent-limit-label">Show rows</InputLabel>
            <Select
              labelId="token-agent-limit-label"
              value={displayLimit}
              label="Show rows"
              onChange={(event) => setDisplayLimit(event.target.value)}
            >
              <MenuItem value="10">Top 10</MenuItem>
              <MenuItem value="25">Top 25</MenuItem>
              <MenuItem value="all">All agents</MenuItem>
            </Select>
          </FormControl>
        )}
      </Stack>

      <Alert severity="info" sx={{ mb: 2 }}>
        CLI estimates are approximations, not billing-grade data. Reported
        counts come from provider or integration payloads; pricing and costs
        are not calculated here.
      </Alert>

      {loading ? (
        <Box
          role="status"
          aria-label="Loading token analytics"
          sx={{ display: "flex", justifyContent: "center", py: 8 }}
        >
          <CircularProgress size={32} />
        </Box>
      ) : error ? (
        <Alert severity="error">{error}</Alert>
      ) : rows.length === 0 ? (
        <Box sx={{ py: 7, textAlign: "center" }}>
          <Typography variant="body2" color="text.secondary">
            No token usage was recorded for this period.
          </Typography>
          <Typography variant="caption" color="text.secondary">
            Coverage: 0/{data?.totals.event_count ?? 0} events
          </Typography>
        </Box>
      ) : (
        <>
          <Stack
            direction="row"
            flexWrap="wrap"
            useFlexGap
            spacing={1}
            sx={{ mb: 2 }}
          >
            <Chip
              label={`Provider-reported total: ${formatTokenCount(reportedTotal)}`}
              size="small"
              color="success"
              variant="outlined"
            />
            <Chip
              label={`CLI-estimated total: ${formatTokenCount(estimatedTotal)}`}
              size="small"
              color="warning"
              variant="outlined"
            />
            <Chip
              label={`Coverage: ${data?.totals.events_with_usage ?? 0}/${data?.totals.event_count ?? 0} events`}
              size="small"
              variant="outlined"
            />
          </Stack>

          <Box
            role="img"
            aria-label="Stacked token totals by agent and reporting source"
            sx={{ width: "100%", maxHeight: 640, overflowY: "auto" }}
          >
            <ResponsiveContainer width="100%" height={chartHeight}>
              <BarChart
                accessibilityLayer
                layout="vertical"
                data={visibleRows}
                margin={{ top: 8, right: 24, left: 16, bottom: 8 }}
              >
                <CartesianGrid
                  strokeDasharray="3 3"
                  stroke="rgba(0,0,0,0.06)"
                />
                <XAxis
                  type="number"
                  tick={{ fontSize: 11 }}
                  tickFormatter={(value) =>
                    formatTokenCount(Number(value), true)
                  }
                />
                <YAxis
                  type="category"
                  dataKey="chartLabel"
                  width={210}
                  interval={0}
                  tick={{ fontSize: 11 }}
                />
                <Tooltip
                  contentStyle={{ fontSize: 12, borderRadius: 8 }}
                  formatter={(value, name) => [
                    formatTokenCount(Number(value)),
                    String(name),
                  ]}
                />
                <Legend wrapperStyle={{ fontSize: 12 }} />
                <Bar
                  dataKey="input_tokens"
                  name="Input"
                  stackId="tokens"
                  fill="#2563eb"
                />
                <Bar
                  dataKey="output_tokens"
                  name="Output"
                  stackId="tokens"
                  fill="#16a34a"
                />
                <Bar
                  dataKey="reasoning_tokens"
                  name="Reasoning"
                  stackId="tokens"
                  fill="#7c3aed"
                  radius={[0, 3, 3, 0]}
                />
              </BarChart>
            </ResponsiveContainer>
          </Box>

          <Box
            component="ul"
            aria-label="Token totals and event coverage"
            sx={{
              listStyle: "none",
              p: 0,
              m: 0,
              mt: 2,
              display: "grid",
              gridTemplateColumns: {
                xs: "1fr",
                md: "repeat(2, minmax(0, 1fr))",
              },
              gap: 1,
            }}
          >
            {visibleRows.map((row) => (
              <Box
                component="li"
                key={row.key}
                sx={{
                  border: "1px solid",
                  borderColor: "divider",
                  borderRadius: 1.5,
                  p: 1.25,
                }}
              >
                <Stack
                  direction="row"
                  alignItems="center"
                  justifyContent="space-between"
                  spacing={1}
                >
                  <Typography variant="body2" fontWeight={600} noWrap>
                    {row.agentName}
                  </Typography>
                  <Chip
                    label={row.sourceLabel}
                    size="small"
                    color={row.source === "reported" ? "success" : "warning"}
                    variant="outlined"
                  />
                </Stack>
                <Typography variant="body2" sx={{ mt: 0.5 }}>
                  {formatTokenCount(row.total_tokens)} total tokens
                </Typography>
                <Typography variant="caption" color="text.secondary">
                  Coverage: {row.eventsWithUsage}/{row.eventCount} events (
                  {Math.round(row.coverageRatio * 100)}%)
                </Typography>
              </Box>
            ))}
          </Box>
          {hiddenCount > 0 && (
            <Typography
              variant="caption"
              color="text.secondary"
              sx={{ display: "block", mt: 1.5 }}
            >
              {hiddenCount} lower-usage source row
              {hiddenCount === 1 ? "" : "s"} hidden.
            </Typography>
          )}
        </>
      )}
    </Box>
  );
}

// ── AnalyticsCard ─────────────────────────────────────────────────────────────

function AnalyticsCard({
  title,
  loading,
  children,
}: {
  title: string;
  loading: boolean;
  children: React.ReactNode;
}) {
  const [open, setOpen] = useState(false);

  return (
    <>
      <Box
        sx={{
          position: "relative",
          border: "1px solid",
          borderColor: "divider",
          borderRadius: 2,
          p: 2,
          bgcolor: "background.paper",
          boxShadow: "0 1px 4px rgba(0,0,0,0.06)",
          minHeight: 280,
          display: "flex",
          flexDirection: "column",
        }}
      >
        <Stack
          direction="row"
          alignItems="center"
          justifyContent="space-between"
          sx={{ mb: 1 }}
        >
          <Typography variant="subtitle2" fontWeight={600}>
            {title}
          </Typography>
          <IconButton size="small" onClick={() => setOpen(true)} title="Expand">
            <OpenInFullIcon sx={{ fontSize: 16 }} />
          </IconButton>
        </Stack>
        <Box
          sx={{
            flex: 1,
            display: "flex",
            alignItems: "center",
            justifyContent: "center",
            minHeight: 220,
          }}
        >
          {loading ? <CircularProgress size={28} /> : children}
        </Box>
      </Box>

      <Dialog
        open={open}
        onClose={() => setOpen(false)}
        maxWidth="md"
        fullWidth
      >
        <DialogTitle
          sx={{
            display: "flex",
            alignItems: "center",
            justifyContent: "space-between",
            pb: 1,
          }}
        >
          <Typography variant="subtitle1" fontWeight={600}>
            {title}
          </Typography>
          <IconButton size="small" onClick={() => setOpen(false)}>
            <CloseIcon fontSize="small" />
          </IconButton>
        </DialogTitle>
        <DialogContent>
          {loading ? (
            <Box sx={{ display: "flex", justifyContent: "center", py: 6 }}>
              <CircularProgress />
            </Box>
          ) : (
            <Box sx={{ pt: 1 }}>{children}</Box>
          )}
        </DialogContent>
      </Dialog>
    </>
  );
}

// ── Analytics (page) ──────────────────────────────────────────────────────────

export default function Analytics({
  projectId,
  agents = [],
}: {
  projectId: string | undefined;
  agents: AnalyticsAgent[];
}) {
  const { accessToken } = useAuth();
  const navigate = useNavigate();
  const [searchParams] = useSearchParams();

  const agentIdFromUrl = searchParams.get("agent_id");
  const [selectedAgentId, setSelectedAgentId] = useState<string>("");

  const setAgentInUrl = useCallback(
    (id: string, replace = false) => {
      const next = new URLSearchParams(searchParams);
      next.set("agent_id", id);
      navigate({ search: next.toString(), hash: "analytics" }, { replace });
    },
    [navigate, searchParams],
  );

  useEffect(() => {
    if (agents.length === 0) return;
    if (agentIdFromUrl && agents.some((a) => a.id === agentIdFromUrl)) {
      setSelectedAgentId(agentIdFromUrl);
    } else {
      const firstId = agents[0].id;
      setSelectedAgentId(firstId);
      setAgentInUrl(firstId, true);
    }
  }, [agents, agentIdFromUrl, setAgentInUrl]);

  const handleAgentChange = (newId: string) => {
    setSelectedAgentId(newId);
    setAgentInUrl(newId, true);
  };

  const selectedAgent = agents.find((a) => a.id === selectedAgentId);
  const { start, end } = getLast7Days();

  // ── project token analytics ──────────────────────────────────────────────
  const [tokenData, setTokenData] =
    useState<ProjectTokenAnalyticsResponse | null>(null);
  const [tokenLoading, setTokenLoading] = useState(false);
  const [tokenError, setTokenError] = useState<string | null>(null);

  useEffect(() => {
    if (!accessToken || !projectId) {
      setTokenData(null);
      return;
    }
    const controller = new AbortController();
    const fetchTokenAnalytics = async () => {
      setTokenLoading(true);
      setTokenError(null);
      try {
        const query = new URLSearchParams({
          start_date: start,
          end_date: end,
        });
        const response = await fetch(
          `${PROJECT_TOKEN_ANALYTICS_ENDPOINT}?${query.toString()}`,
          {
            headers: {
              "X-OTAS-USER-TOKEN": accessToken,
              "X-OTAS-PROJECT-ID": projectId,
            },
            signal: controller.signal,
          },
        );
        const result =
          (await response.json()) as ProjectTokenAnalyticsResponse;
        if (!response.ok || result.status !== 1) {
          throw new Error(
            result.status_description || "Token analytics are unavailable.",
          );
        }
        setTokenData(result);
      } catch (requestError) {
        if (controller.signal.aborted) return;
        setTokenData(null);
        setTokenError(
          requestError instanceof Error
            ? requestError.message
            : "Token analytics are unavailable.",
        );
      } finally {
        if (!controller.signal.aborted) setTokenLoading(false);
      }
    };
    fetchTokenAnalytics();
    return () => controller.abort();
  }, [accessToken, projectId, start, end]);

  // ── path timeseries ──────────────────────────────────────────────────────
  const [timeseriesData, setTimeseriesData] = useState<
    { path: string; data: { date: string; count: number }[] }[]
  >([]);
  const [timeseriesLoading, setTimeseriesLoading] = useState(false);

  useEffect(() => {
    if (!accessToken || !projectId || !selectedAgentId) return;
    const fetch_ = async () => {
      setTimeseriesLoading(true);
      try {
        const res = await fetch(
          `${AGENT_PATH_TIMESERIES_ENDPOINT}?start_date=${start}&end_date=${end}`,
          {
            headers: {
              "X-OTAS-USER-TOKEN": accessToken,
              "X-OTAS-AGENT-ID": selectedAgentId,
              "X-OTAS-PROJECT-ID": projectId,
            },
          },
        );
        const result = await res.json();
        setTimeseriesData(result.status === 1 ? (result.paths ?? []) : []);
      } catch {
        setTimeseriesData([]);
      } finally {
        setTimeseriesLoading(false);
      }
    };
    fetch_();
  }, [selectedAgentId, projectId, accessToken, start, end]);

  // ── sessions per day ─────────────────────────────────────────────────────
  const [sessionsPerDay, setSessionsPerDay] = useState<
    { date: string; sessions: number }[]
  >([]);
  const [sessionsLoading, setSessionsLoading] = useState(false);

  useEffect(() => {
    if (!accessToken || !projectId || !selectedAgentId) return;
    const fetch_ = async () => {
      setSessionsLoading(true);
      const buckets = buildLast7DaysBuckets();
      try {
        const res = await fetch(
          `${AGENT_SESSION_LIST_V1_ENDPOINT}?agent_id=${selectedAgentId}`,
          {
            headers: {
              "X-OTAS-USER-TOKEN": accessToken,
              "X-OTAS-PROJECT-ID": projectId,
            },
          },
        );
        const data = await res.json();
        if (data.status === 1) {
          const sessions: { created_at: string }[] =
            data.response.sessions ?? [];
          for (const session of sessions) {
            const day = session.created_at.split("T")[0];
            const bucket = buckets.find((b) => b.date === day);
            if (bucket) bucket.sessions += 1;
          }
        }
      } catch (err) {
        console.error("Failed to fetch sessions", err);
      } finally {
        setSessionsPerDay(buckets);
        setSessionsLoading(false);
      }
    };
    fetch_();
  }, [selectedAgentId, projectId, accessToken, start, end]);

  // ── latency percentiles ──────────────────────────────────────────────────
  const [latencyData, setLatencyData] = useState<
    {
      date: string;
      p50: number | null;
      p95: number | null;
      p99: number | null;
    }[]
  >([]);
  const [latencyLoading, setLatencyLoading] = useState(false);

  useEffect(() => {
    if (!accessToken || !projectId || !selectedAgentId) return;
    const fetch_ = async () => {
      setLatencyLoading(true);
      try {
        const res = await fetch(
          `${AGENT_LATENCY_PERCENTILES_ENDPOINT}?start_date=${start}&end_date=${end}`,
          {
            headers: {
              "X-OTAS-USER-TOKEN": accessToken,
              "X-OTAS-AGENT-ID": selectedAgentId,
              "X-OTAS-PROJECT-ID": projectId,
            },
          },
        );
        const result = await res.json();
        setLatencyData(result.status === 1 ? (result.data ?? []) : []);
      } catch {
        setLatencyData([]);
      } finally {
        setLatencyLoading(false);
      }
    };
    fetch_();
  }, [selectedAgentId, projectId, accessToken, start, end]);

  // ── error counts ─────────────────────────────────────────────────────────
  const [errorData, setErrorData] = useState<
    { date: string; error_count: number }[]
  >([]);
  const [errorLoading, setErrorLoading] = useState(false);

  useEffect(() => {
    if (!accessToken || !projectId || !selectedAgentId) return;
    const fetch_ = async () => {
      setErrorLoading(true);
      try {
        const res = await fetch(
          `${AGENT_ERROR_COUNT_ENDPOINT}?start_date=${start}&end_date=${end}`,
          {
            headers: {
              "X-OTAS-USER-TOKEN": accessToken,
              "X-OTAS-AGENT-ID": selectedAgentId,
              "X-OTAS-PROJECT-ID": projectId,
            },
          },
        );
        const result = await res.json();
        setErrorData(result.status === 1 ? (result.data ?? []) : []);
      } catch {
        setErrorData([]);
      } finally {
        setErrorLoading(false);
      }
    };
    fetch_();
  }, [selectedAgentId, projectId, accessToken, start, end]);

  return (
    <Box sx={{ width: "100%", maxWidth: { sm: "100%", md: "1700px" } }}>
      <Typography component="h2" variant="h6" sx={{ mb: 2 }}>
        Analytics
      </Typography>

      <TokenUsageSection
        data={tokenData}
        agents={agents}
        loading={tokenLoading}
        error={tokenError}
        start={start}
        end={end}
      />

      {/* Agent selector */}
      <Stack direction="row" alignItems="center" spacing={2} sx={{ mb: 3 }}>
        <FormControl size="small" sx={{ minWidth: 240 }}>
          <InputLabel id="agent-select-label">Agent</InputLabel>
          <Select
            labelId="agent-select-label"
            value={selectedAgentId}
            label="Agent"
            onChange={(e) => handleAgentChange(e.target.value)}
            disabled={agents.length === 0}
          >
            {agents.map((agent) => (
              <MenuItem key={agent.id} value={agent.id}>
                <Stack direction="row" alignItems="center" spacing={1}>
                  <span>{agent.name}</span>
                  <Chip
                    label={agent.provider}
                    size="small"
                    variant="outlined"
                    sx={{ fontSize: "0.65rem", height: 18 }}
                  />
                </Stack>
              </MenuItem>
            ))}
          </Select>
        </FormControl>
        {selectedAgent && (
          <Typography variant="body2" color="text.secondary">
            {selectedAgent.description}
          </Typography>
        )}
      </Stack>

      {/* Chart grid */}
      <Box
        sx={{
          display: "grid",
          gridTemplateColumns: { xs: "1fr", sm: "1fr 1fr" },
          gap: 2,
        }}
      >
        <AnalyticsCard
          title={`API Path Requests  ${start} → ${end}`}
          loading={timeseriesLoading}
        >
          <TimeseriesChart paths={timeseriesData} height={220} />
        </AnalyticsCard>

        <AnalyticsCard
          title={`Sessions per Day  ${start} → ${end}`}
          loading={sessionsLoading}
        >
          <SessionsPerDayChart data={sessionsPerDay} height={220} />
        </AnalyticsCard>

        <AnalyticsCard
          title={`Latency Percentiles  ${start} → ${end}`}
          loading={latencyLoading}
        >
          <LatencyBarChart data={latencyData} height={220} />
        </AnalyticsCard>

        <AnalyticsCard
          title={`Errors per Day  ${start} → ${end}`}
          loading={errorLoading}
        >
          <ErrorCountChart data={errorData} height={220} />
        </AnalyticsCard>
      </Box>
    </Box>
  );
}
