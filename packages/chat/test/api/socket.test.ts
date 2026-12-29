import { mkdtempSync } from "node:fs";
import { createServer } from "node:http";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { describe, expect, it } from "vitest";
import { FaberonClient } from "../../src/api/client.js";

describe("Unix socket transport", () => {
  it("sends requests through the configured socket", async () => {
    const dir = mkdtempSync(join(tmpdir(), "faberon-chat-socket-"));
    const socketPath = join(dir, "faberon.sock");
    let requestedPath: string | undefined;
    const server = createServer((request, response) => {
      requestedPath = request.url;
      response.writeHead(200, { "Content-Type": "application/json" });
      response.end("[]");
    });
    await new Promise<void>((resolve, reject) => {
      server.once("error", reject);
      server.listen(socketPath, resolve);
    });
    const client = new FaberonClient({ socketPath });
    try {
      await expect(client.listCampaigns()).resolves.toEqual([]);
      expect(requestedPath).toBe("/v0/campaigns");
    } finally {
      await client.close();
      await new Promise<void>((resolve, reject) => {
        server.close((error) => {
          if (error) reject(error);
          else resolve();
        });
      });
    }
  });
});
