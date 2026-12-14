/**
 * Command-allowlist guidance for plan drafting. Built from the brain's live
 * policy when available so the text never drifts from the operator's config.
 */

import type { ProgramPolicy } from "./api/types.js";

/** Guidance for a plan's command field, from the live allowlist if known. */
export function commandGuidance(policies: ProgramPolicy[] | null): string {
  const rules =
    "Only allowlisted flags are accepted. Interpreters must name a script " +
    "that exists in the repo; inline code (python -c, node -e) is rejected.";
  if (!policies) {
    return (
      "The program must be on the brain's command allowlist (see the " +
      "brain's config file); the brain rejects anything else with a precise " +
      `error. ${rules}`
    );
  }
  const programs = policies.map(renderPolicy).join(", ");
  return `Only these programs are allowed: ${programs}. ${rules}`;
}

function renderPolicy(policy: ProgramPolicy): string {
  const notes: string[] = [];
  if (policy.subcommands.length > 0) {
    notes.push(`only ${policy.subcommands.join("/")}`);
  }
  if (policy.needs_script && !policy.inner_command) {
    notes.push("runs a script from the repo");
  }
  if (policy.inner_command) {
    notes.push("the rest of the command is validated recursively");
  }
  return notes.length > 0
    ? `${policy.program} (${notes.join(", ")})`
    : policy.program;
}
