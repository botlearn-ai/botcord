import assert from "node:assert/strict";
import test from "node:test";
import os from "node:os";
import { mkdtemp, rm } from "node:fs/promises";
import path from "node:path";
import { parseArgs } from "../dist/args.js";
import { envCommand } from "../dist/commands/env.js";
import {
  defaultCredentialsFile,
  loadStoredCredentials,
  writeCredentialsFile,
} from "@botcord/protocol-core";

test("beta environment saves the US Test API as the agent Hub", async (t) => {
  const directory = await mkdtemp(path.join(os.tmpdir(), "botcord-env-"));
  t.mock.method(os, "homedir", () => directory);
  const log = t.mock.method(console, "log", () => {});
  const agentId = "ag_environment_test";
  const credentialsFile = defaultCredentialsFile(agentId);
  writeCredentialsFile(credentialsFile, {
    version: 1,
    hubUrl: "https://api.botcord.chat",
    agentId,
    keyId: "test-key",
    privateKey: Buffer.alloc(32, 7).toString("base64"),
    savedAt: new Date().toISOString(),
  });

  try {
    await envCommand(parseArgs(["env", "beta"]), agentId);

    assert.equal(loadStoredCredentials(credentialsFile).hubUrl, "https://api.test.botcord.chat");
    const result = JSON.parse(log.mock.calls.at(-1).arguments[0]);
    assert.equal(result.hub, "https://api.test.botcord.chat");
    assert.equal(result.environment, "beta");
    assert.equal(result.updated, true);
  } finally {
    await rm(directory, { recursive: true, force: true });
  }
});
