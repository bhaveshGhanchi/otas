export type TokenUsageSource = "reported" | "estimated";

export interface TokenSourceTotals {
  event_count: number;
  input_tokens: number;
  output_tokens: number;
  reasoning_tokens: number;
  total_tokens: number;
}

export interface TokenCoverage {
  event_count: number;
  events_with_usage: number;
  events_without_usage: number;
  coverage_ratio: number;
}

export interface AgentTokenAnalytics extends TokenCoverage {
  agent_id: string | null;
  sources: Record<TokenUsageSource, TokenSourceTotals>;
}

export interface ProjectTokenAnalyticsResponse {
  status: number;
  status_description: string;
  project_id: string;
  filters: {
    start_date: string | null;
    end_date: string | null;
    run_id: string | null;
  };
  source_definitions: Record<TokenUsageSource, string>;
  billing_grade: false;
  totals: TokenCoverage & {
    sources: Record<TokenUsageSource, TokenSourceTotals>;
  };
  agents: AgentTokenAnalytics[];
}
