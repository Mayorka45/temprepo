// Manage the API keys BeeSpace uses to call this service.
//   npm run key -- create "BeeSpace production"    prints the key and its signing secret ONCE: give both to BeeSpace
//   npm run key -- create "BeeSpace mock" --mock   same, and writes them into mock-beespace/.env for the demo site
//   npm run key -- list
//   npm run key -- revoke 3                         the key stops working immediately
//   npm run key -- demo-revoked                     a key created then revoked at once, for the demo's "revoked key"
//                                                   case (added to mock-beespace/.env)
import { appendFile, readFile, writeFile } from "node:fs/promises";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { ensureSchema, pool } from "./src/db.js";
import { createKey, listKeys, revokeKey } from "./src/keys.js";
import { config, requireSigningMaster } from "./src/config.js";

const here = path.dirname(fileURLToPath(import.meta.url));
const [cmd, arg, flag] = process.argv.slice(2);
await ensureSchema();
try {
  if (cmd === "create" && arg) {
    requireSigningMaster();
    const k = await createKey(arg);
    console.log(`Key #${k.id} for "${k.name}":\n\n  API key:        ${k.key}\n  Signing secret: ${k.signingSecret}\n`);
    if (flag === "--mock") {
      const env = [
        "# Written by `npm run key -- create ... --mock`. The mock BeeSpace site's credentials (never commit).",
        `BEESPACE_API_KEY=${k.key}`,
        `BEESPACE_SIGNING_SECRET=${k.signingSecret}`,
        `RECU_API_URL=http://${config.host}:${config.port}`,
        "",
      ].join("\n");
      await writeFile(path.join(here, "mock-beespace", ".env"), env, { mode: 0o600 });
      console.log("Saved in mock-beespace/.env for the demo site.");
    } else {
      console.log("Give both to BeeSpace now, over a secure channel: neither is stored, they can't be shown again.");
    }
  } else if (cmd === "list") {
    for (const k of await listKeys()) {
      console.log(`#${k.id}  ${k.key_prefix}...  ${k.name}  created ${k.created_at.toISOString().slice(0, 10)}`
        + `  last used ${k.last_used_at ? k.last_used_at.toISOString().slice(0, 16) : "never"}${k.revoked_at ? "  REVOKED" : ""}`);
    }
  } else if (cmd === "demo-revoked") {
    const file = path.join(here, "mock-beespace", ".env");
    const current = await readFile(file, "utf8").catch(() => "");
    if (/^BEESPACE_REVOKED_API_KEY=/m.test(current)) {
      console.log("mock-beespace/.env already has a revoked demo key.");
    } else {
      requireSigningMaster();
      const k = await createKey("Demo: revoked key");
      await revokeKey(k.id);
      await appendFile(file, `BEESPACE_REVOKED_API_KEY=${k.key}\n`);
      console.log(`Key #${k.id} created and revoked at once; saved in mock-beespace/.env for the "revoked key" demo.`);
    }
  } else if (cmd === "revoke" && /^\d+$/.test(arg ?? "")) {
    console.log((await revokeKey(Number(arg))) ? `Key #${arg} revoked.` : `No active key #${arg}.`);
  } else {
    console.log('Usage: npm run key -- create "<name>" [--mock] | list | revoke <id> | demo-revoked');
  }
} finally {
  await pool.end();
}
