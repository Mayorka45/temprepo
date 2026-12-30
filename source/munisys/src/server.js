// Start the BeeSpace integration:   cd munisys && npm start
import { createApp } from "./app.js";
import { config, requireSigningMaster } from "./config.js";
import { ensureSchema, pool } from "./db.js";
import { findActiveKey, signingSecretFor } from "./keys.js";
import { scanImage } from "./ocr.js";
import { saveReceipt } from "./store.js";

async function health() {
  const db = await pool.query("SELECT 1").then(() => true, () => false);
  const ocr = await fetch(`${config.ocrUrl}/health`, { signal: AbortSignal.timeout(3000) }).then((r) => r.ok, () => false);
  return { db, ocr };
}

requireSigningMaster();             // refuse to start without it: every request must be verifiable
await ensureSchema();
createApp({ config, findActiveKey, signingSecretFor, scanImage, saveReceipt, health })
  .listen(config.port, config.host, () => {
    console.log(`reçu x BeeSpace integration on http://${config.host}:${config.port}/beespace/v1`);
  });
