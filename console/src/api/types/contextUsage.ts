export type ContextUsageStatus =
  | "normal"
  | "governance"
  | "active"
  | "emergency"
  | "overflow";

export interface ContextUsageUnavailableSnapshot {
  available: false;
}

export interface ContextUsageAvailableSnapshot {
  available: true;
  schema_version: number;
  used_tokens: number;
  max_tokens: number;
  remaining_tokens: number;
  usage_ratio: number;
  governance_threshold_ratio: number;
  active_threshold_ratio: number;
  emergency_threshold_ratio: number;
  status: ContextUsageStatus;
  measurement?: {
    prompt_tokens: number;
    completion_tokens: number;
    total_tokens: number;
    context_tokens?: number | null;
    cached_tokens: number | null;
    reasoning_tokens: number | null;
    provider_id: string | null;
    model: string | null;
    system_fingerprint: string | null;
    captured_at: string | null;
  } | null;
  stale: boolean;
  as_of: string;
}

export type ContextUsageSnapshot =
  | ContextUsageUnavailableSnapshot
  | ContextUsageAvailableSnapshot;
