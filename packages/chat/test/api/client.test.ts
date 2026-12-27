import { mkdtempSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import type { RequestInit } from "undici";
import { afterEach, describe, expect, it, vi } from "vitest";
import {
  ApiError,
  FaberonClient,
  loadClientConfig,
} from "../../src/api/client.js";
import { makeEvent, makeInfo, samplePlan } from "../fixtures.js";

const { fetchMock } = vi.hoisted(() => ({ fetchMock: vi.fn() }));
vi.mock("undici", async (importOriginal) => {
  const actual = await importOriginal<typeof import("undici")>();
  return { ...actual, fetch: fetchMock };
});

const sampleInfo = makeInfo();

// Point at a nonexistent config file unless a test writes one.
const NO_CONFIG = { FABERON_CONFIG: "/nonexistent/faberon/config.toml" };

function writeConfig(contents: string): string {
  const dir = mkdtempSync(join(tmpdir(), "faberon-chat-test-"));
  const path = join(dir, "config.toml");
  writeFileSync(path, contents);
  return path;
}

describe("loadClientConfig", () => {
  it("requires the socket path", () => {
    expect(() => loadClientConfig(NO_CONFIG)).toThrow(/faberon init/);
  });

  it("reads the socket path from the config file", () => {
    const path = writeConfig('socket_path = "/tmp/faberon-file.sock"\n');
    const config = loadClientConfig({ FABERON_CONFIG: path });
    expect(config.socketPath).toBe("/tmp/faberon-file.sock");
  });

  it("does not fall back to legacy TCP and token settings", () => {
    const path = writeConfig(
      'api_token = "tok"\napi_url = "http://localhost:9100"\n',
    );
    expect(() => loadClientConfig({ FABERON_CONFIG: path })).toThrow(
      /faberon init/,
    );
  });

  it("ignores env var overrides and keys inside sections", () => {
    const path = writeConfig('[env]\nsocket_path = "/tmp/section.sock"\n');
    expect(() =>
      loadClientConfig({
        FABERON_CONFIG: path,
        FABERON_SOCKET_PATH: "/tmp/env.sock",
      }),
    ).toThrow(/faberon init/);
  });
});

describe("FaberonClient", () => {
  afterEach(() => {
    fetchMock.mockReset();
  });

  function client(): FaberonClient {
    return new FaberonClient({ socketPath: "/tmp/faberon-test.sock" });
  }

  function lastCall(): [string, RequestInit] {
    return fetchMock.mock.calls[0] as [string, RequestInit];
  }

  it("uses the socket dispatcher and parses the response", async () => {
    fetchMock.mockResolvedValue(
      new Response(JSON.stringify([sampleInfo]), { status: 200 }),
    );
    const infos = await client().listCampaigns();
    expect(infos).toEqual([sampleInfo]);
    const [url, init] = lastCall();
    expect(url).toBe("http://localhost/v0/campaigns");
    expect(init.headers).toBeUndefined();
    expect(init.dispatcher).toBeDefined();
  });

  it("fetches the command allowlist", async () => {
    const policies = [{ program: "python3", subcommands: [] }];
    fetchMock.mockResolvedValue(
      new Response(JSON.stringify(policies), { status: 200 }),
    );
    expect(await client().getCommandAllowlist()).toEqual(policies);
    const [url] = lastCall();
    expect(url).toBe("http://localhost/v0/command-allowlist");
  });

  it("raises ApiError with the FastAPI detail message", async () => {
    fetchMock.mockResolvedValue(
      new Response(JSON.stringify({ detail: "campaign not found" }), {
        status: 404,
      }),
    );
    const err = await client()
      .getCampaign("nope")
      .catch((e: unknown) => e);
    expect(err).toBeInstanceOf(ApiError);
    expect((err as ApiError).status).toBe(404);
    expect((err as ApiError).message).toBe("campaign not found");
  });

  it("raises a helpful error when Faberon is unreachable", async () => {
    fetchMock.mockRejectedValue(new Error("fetch failed: ECONNREFUSED"));
    await expect(client().listCampaigns()).rejects.toThrow(
      /Cannot reach Faberon/,
    );
  });

  it("posts a new campaign", async () => {
    fetchMock.mockResolvedValue(
      new Response(JSON.stringify({ campaign_id: "c", workflow_id: "w" }), {
        status: 201,
      }),
    );
    const created = await client().createCampaign({
      campaign_id: "c",
      plan: samplePlan(),
      repo_path: "/srv/autoresearch",
      poll_interval_seconds: 30,
    });
    expect(created).toEqual({ campaign_id: "c", workflow_id: "w" });
    const [url, init] = lastCall();
    expect(url).toBe("http://localhost/v0/campaigns");
    expect(init.method).toBe("POST");
    const body = JSON.parse(init.body as string) as Record<string, unknown>;
    expect(body.campaign_id).toBe("c");
    expect(body.repo_path).toBe("/srv/autoresearch");
  });

  it("posts a successor with the explicit limits", async () => {
    fetchMock.mockResolvedValue(
      new Response(JSON.stringify({ campaign_id: "s", workflow_id: "w" }), {
        status: 201,
      }),
    );
    const created = await client().createSuccessor("c", {
      campaign_id: "s",
      budget_gpu_hours: 5,
      max_experiments: 2,
    });
    expect(created).toEqual({ campaign_id: "s", workflow_id: "w" });
    const [url, init] = lastCall();
    expect(url).toBe("http://localhost/v0/campaigns/c/successor");
    expect(init.method).toBe("POST");
    expect(JSON.parse(init.body as string)).toEqual({
      campaign_id: "s",
      budget_gpu_hours: 5,
      max_experiments: 2,
    });
  });

  it("posts a cancellation with the reason", async () => {
    fetchMock.mockResolvedValue(
      new Response(
        JSON.stringify({ campaign_id: "c", status: "cancel requested" }),
        { status: 202 },
      ),
    );
    const result = await client().cancelCampaign("c", "no longer relevant");
    expect(result.status).toBe("cancel requested");
    const [url, init] = lastCall();
    expect(url).toBe("http://localhost/v0/campaigns/c/cancel");
    expect(init.method).toBe("POST");
    expect(JSON.parse(init.body as string)).toEqual({
      reason: "no longer relevant",
    });
  });

  it("posts an idea with text and reason", async () => {
    fetchMock.mockResolvedValue(
      new Response(
        JSON.stringify({ campaign_id: "c", status: "idea injected" }),
        { status: 202 },
      ),
    );
    const result = await client().injectIdea("c", "try a wider model", "hunch");
    expect(result.status).toBe("idea injected");
    const [url, init] = lastCall();
    expect(url).toBe("http://localhost/v0/campaigns/c/ideas");
    expect(JSON.parse(init.body as string)).toEqual({
      text: "try a wider model",
      reason: "hunch",
    });
  });

  it("posts a resume with an empty body", async () => {
    fetchMock.mockResolvedValue(
      new Response(
        JSON.stringify({ campaign_id: "c", status: "resume requested" }),
        { status: 202 },
      ),
    );
    const result = await client().resumeCampaign("c");
    expect(result.status).toBe("resume requested");
    const [url, init] = lastCall();
    expect(url).toBe("http://localhost/v0/campaigns/c/resume");
    expect(init.method).toBe("POST");
  });

  it("parses the events.jsonl snapshot", async () => {
    const events = [makeEvent(), makeEvent({ seq: 2 })];
    const body = events.map((e) => JSON.stringify(e)).join("\n") + "\n";
    fetchMock.mockResolvedValue(new Response(body, { status: 200 }));
    const parsed = await client().getEvents("c", 5);
    expect(parsed).toEqual(events);
    const [url] = lastCall();
    expect(url).toBe("http://localhost/v0/campaigns/c/events.jsonl?after=5");
  });

  it("raises ApiError on a failed events read", async () => {
    fetchMock.mockResolvedValue(
      new Response(JSON.stringify({ detail: "campaign not found" }), {
        status: 404,
      }),
    );
    const err = await client()
      .getEvents("nope")
      .catch((e: unknown) => e);
    expect(err).toBeInstanceOf(ApiError);
    expect((err as ApiError).status).toBe(404);
  });
});
