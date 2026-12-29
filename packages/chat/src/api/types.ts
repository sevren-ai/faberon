/**
 * v0 API wire shapes, mirroring the Pydantic models. They are hand-maintained for now
 * but will be automatically generated later through an OpenAPI spec later.
 */

export interface Command {
  program: string;
  args: string[];
}

/** GET /v0/command-allowlist entry: what a plan's command may do with one program. */
export interface ProgramPolicy {
  program: string;
  subcommands: string[];
  flags: string[];
  value_flags: string[];
  needs_script: boolean;
  inner_command: boolean;
}

export interface EditPolicy {
  mode: "only" | "all_except";
  paths: string[];
  allow_new_files: boolean;
}

export interface ResearchPlan {
  goal: string;
  command: Command;
  edit_policy: EditPolicy;
  metric: string;
  baseline: number;
  budget_gpu_hours: number;
  max_experiments: number;
  max_concurrency: number;
  gpus: number;
  walltime: number;
}

export type CampaignStatus = "active" | "ended" | "died";

export interface Campaign {
  campaign_id: string;
  workflow_id: string;
  plan: ResearchPlan;
  repo_path: string;
  branch: string;
  start_sha: string;
  poll_interval_seconds: number;
  created_at: string;
}

export interface CampaignProgress {
  experiments_done: number;
  gpu_hours_burned: number;
  baseline: number;
  best_metric: number | null;
}

export interface CampaignInfo {
  campaign: Campaign;
  status: CampaignStatus;
  progress: CampaignProgress;
  stop_reason?: string | null;
}

/** Command as accepted on writes: `args` may be omitted; the brain defaults it. */
export interface CommandInput {
  program: string;
  args?: string[];
}

export type EditPolicyInput = Omit<EditPolicy, "allow_new_files"> & {
  allow_new_files?: boolean;
};

/**
 * Plan shape accepted on writes: the command may be a bare string, which the
 * brain splits shell-style, or the structured form. Reads always show the
 * structured form and defaulted values.
 */
export type ResearchPlanInput = Omit<
  ResearchPlan,
  "command" | "edit_policy"
> & {
  command: string | CommandInput;
  edit_policy: EditPolicyInput;
};

/** POST /v0/campaigns body. */
export interface CampaignCreate {
  campaign_id: string;
  plan: ResearchPlanInput;
  repo_path: string;
  branch?: string;
  poll_interval_seconds: number;
}

/** POST /v0/campaigns result: new campaign ID and DBOS workflow ID. */
export interface CampaignCreated {
  campaign_id: string;
  workflow_id: string;
}

/** POST /v0/campaigns/{id}/successor body. */
export interface SuccessorCreate {
  campaign_id: string;
  branch?: string;
  budget_gpu_hours: number;
  max_experiments: number;
}

/** Status body returned by the write endpoints. */
export interface StatusResponse {
  campaign_id: string;
  status: string;
}

/** Ledger event record, one line of the campaign's event log. */
export interface FaberonEvent {
  seq: number | null;
  ts: string;
  campaign_id: string;
  actor: "agent" | "human";
  type: string;
  reason: string;
  payload: Record<string, unknown>;
}

/** FastAPI error body shape. */
export interface ApiErrorBody {
  detail?: string;
}
