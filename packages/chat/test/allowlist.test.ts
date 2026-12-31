import { describe, expect, it } from "vitest";
import { commandGuidance } from "../src/allowlist.js";
import type { ProgramPolicy } from "../src/api/types.js";

const policies: ProgramPolicy[] = [
  {
    program: "python3",
    subcommands: [],
    flags: [],
    value_flags: [],
    needs_script: true,
    inner_command: false,
  },
  {
    program: "uv",
    subcommands: ["run"],
    flags: [],
    value_flags: [],
    needs_script: true,
    inner_command: true,
  },
  {
    program: "cargo",
    subcommands: ["build", "run", "test"],
    flags: [],
    value_flags: [],
    needs_script: false,
    inner_command: false,
  },
];

describe("commandGuidance", () => {
  it("renders the live allowlist with per-program rules", () => {
    const text = commandGuidance(policies);
    expect(text).toContain("Only these programs are allowed");
    expect(text).toContain("python3 (runs a script from the repo)");
    expect(text).toContain(
      "uv (only run, the rest of the command is validated recursively)",
    );
    expect(text).toContain("cargo (only build/run/test)");
    expect(text).not.toContain("perl");
  });

  it("falls back to generic rules without a program list", () => {
    const text = commandGuidance(null);
    expect(text).toContain("command allowlist");
    expect(text).toContain("precise error");
    expect(text).not.toContain("python3");
  });
});
