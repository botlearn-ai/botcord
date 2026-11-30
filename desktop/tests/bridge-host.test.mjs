import assert from "node:assert/strict";
import test from "node:test";
import { createServer } from "vite";

test("bridge trusts the canonical Test Dashboard and rejects other Test hosts", async () => {
  const server = await createServer({
    server: { middlewareMode: true },
    appType: "custom",
    optimizeDeps: { noDiscovery: true, include: [] },
  });

  try {
    const { allowedOriginsFromConfig } = await server.ssrLoadModule("/src/bridge-host.ts");
    const origins = allowedOriginsFromConfig("https://www.test.botcord.chat/chats");

    assert.ok(origins.includes("https://www.test.botcord.chat"));
    assert.ok(origins.includes("https://www.botcord.chat"));
    assert.ok(!origins.includes("https://preview.botcord.chat"));
    assert.ok(
      !allowedOriginsFromConfig("https://other.test.botcord.chat").includes(
        "https://other.test.botcord.chat",
      ),
    );
  } finally {
    await server.close();
  }
});
