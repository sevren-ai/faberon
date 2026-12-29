/**
 * `faberon_create_campaign` tool: submit a new campaign from a research plan.
 */

import { randomUUID } from "node:crypto";
import { Type } from "typebox";
import { defineTool } from "@earendil-works/pi-coding-agent";
import type { FaberonClient } from "../api/client.js";
import type { CampaignCreated, ResearchPlanInput } from "../api/types.js";
import { commandGuidance } from "../allowlist.js";
import { confirmedByHuman } from "./confirm.js";

/**
 * Render a created campaign for both the tool result and the slash command.
 */
export function formatCreated(created: CampaignCreated): string {
  return `campaign: ${created.campaign_id}\nworkflow: ${created.workflow_id}`;
}

/** Longest free-text value the confirm dialog shows in full. */
const MAX_TEXT_LENGTH = 120;

/** Shorten a free-text value so the confirm dialog stays readable. */
function truncateText(text: string): string {
  return text.length <= MAX_TEXT_LENGTH
    ? text
    : `${text.slice(0, MAX_TEXT_LENGTH)}...`;
}

/**
 * Render the plan for the confirm dialog: the full JSON, with a long
 * goal truncated.
 */
export function formatPlanForConfirm(plan: ResearchPlanInput): string {
  return JSON.stringify(
    {
      ...plan,
      goal: truncateText(plan.goal),
    },
    null,
    2,
  );
}

const commandSchema = Type.Union([
  Type.Object({
    program: Type.String({
      description: `Program to run. ${commandGuidance(null)}`,
      minLength: 1,
    }),
    args: Type.Optional(
      Type.Array(Type.String(), {
        description: "Arguments for the program, e.g. ['train.py'].",
        default: [],
      }),
    ),
  }),
  Type.String({
    description:
      "Command as a plain string, e.g. 'python3 train.py'. " +
      "The brain splits it shell-style.",
    minLength: 1,
  }),
]);

export const planSchema = Type.Object({
  goal: Type.String({
    description: "What the campaign tries to achieve.",
    minLength: 1,
  }),
  command: commandSchema,
  edit_policy: Type.Object({
    mode: Type.Union([Type.Literal("only"), Type.Literal("all_except")]),
    paths: Type.Array(
      Type.String({
        description: "Repository-relative file path, e.g. 'train.py'.",
        minLength: 1,
      }),
      { description: "Files allowed or denied by the edit policy." },
    ),
    allow_new_files: Type.Optional(Type.Boolean({ default: false })),
  }),
  metric: Type.String({
    description:
      "Bare name of the metric under optimization, e.g. 'val_bpb'. No spaces " +
      "or comments such as '(lower is better)': the brain matches the name " +
      "literally against a job log line like 'val_bpb: 1.10' and rejects the " +
      "plan otherwise.",
    minLength: 1,
    pattern: "^[A-Za-z0-9_.:/-]+$",
  }),
  baseline: Type.Number({
    description: "Metric value of the starting commit.",
  }),
  budget_gpu_hours: Type.Number({
    description: "Total GPU-hour budget.",
    exclusiveMinimum: 0,
  }),
  max_experiments: Type.Integer({
    description: "Maximum number of experiments.",
    minimum: 1,
  }),
  max_concurrency: Type.Optional(
    Type.Integer({
      description: "Maximum parallel jobs.",
      default: 1,
      minimum: 1,
    }),
  ),
  gpus: Type.Optional(
    Type.Integer({
      description: "GPUs requested per job.",
      default: 1,
      minimum: 1,
    }),
  ),
  walltime: Type.Integer({
    description: "Per-job walltime in minutes.",
    exclusiveMinimum: 0,
  }),
});

export function createCampaignTool(client: FaberonClient) {
  return defineTool({
    name: "faberon_create_campaign",
    label: "Create a Faberon campaign",
    description:
      "Submit a new Faberon campaign from a research plan. The plan is " +
      "validated upon submission.",
    promptSnippet: "Submit a new Faberon campaign from a research plan",
    parameters: Type.Object({
      plan: planSchema,
      repo_path: Type.String({
        description: "Path to the target repo on the shared filesystem.",
        minLength: 1,
      }),
      poll_interval_seconds: Type.Optional(
        Type.Number({
          description: "Poll interval in seconds.",
          default: 30,
          exclusiveMinimum: 0,
        }),
      ),
    }),
    annotations: {},
    executionMode: "sequential",
    async execute(_toolCallId, params, _signal, _onUpdate, ctx) {
      const plan: ResearchPlanInput = {
        max_concurrency: 1,
        gpus: 1,
        ...params.plan,
      };
      const confirmed = await confirmedByHuman(
        ctx,
        "Submit this Faberon campaign?",
        [
          `Repo: ${params.repo_path}`,
          "Plan:",
          formatPlanForConfirm(plan),
          "",
          `Faberon starts a campaign with edit policy ${JSON.stringify(plan.edit_policy)} and runs experiments until the budget is spent or a stop condition is met.`,
        ].join("\n"),
      );
      if (!confirmed) {
        return {
          content: [
            {
              type: "text",
              text: "The human declined the submission. No campaign was created. Do not resubmit unless they ask.",
            },
          ],
          details: undefined,
          isError: true,
        };
      }
      const created = await client.createCampaign({
        campaign_id: randomUUID(),
        plan,
        repo_path: params.repo_path,
        poll_interval_seconds: params.poll_interval_seconds ?? 30,
      });
      return {
        content: [{ type: "text", text: formatCreated(created) }],
        details: created,
      };
    },
  });
}
