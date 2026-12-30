// BeeSpace -> reçu: receipt images in, BeeSpace expense-sheet rows out.
//
//   POST /beespace/v1/receipts      headers X-API-Key: bsk_...
//                                           X-Timestamp: <unix seconds>
//                                           X-Signature: v1=<hex HMAC-SHA256 of "<timestamp>.<raw body>">
//                                    (signed with the key's signing secret: proves the caller holds it, that the
//                                     body wasn't changed, and the timestamp stops old requests being replayed)
//        body { "employee_ref": "optional, who the receipts belong to",
//               "images": [ { "filename": "optional", "content": "<base64 or data URL>" }, ... ] }
//        -> 200 { batch_id, csv, receipts: [{ position, receipt_id, filename, status, problems, row, extracted }] }
//           ?format=csv -> the CSV alone (text/csv), batch id in the X-Batch-Id header
//   GET  /beespace/v1/health        no key; says whether the database and the OCR service answer
//
// Each image is scanned by the reçu OCR service, turned into one BeeSpace row and kept as a trace. No expense is
// created in reçu and no anomaly check or review runs.
import crypto from "node:crypto";
import express from "express";
import { checkImage, decodeImage } from "./images.js";
import { parseMultipart } from "./multipart.js";
import { sign } from "./keys.js";
import { OcrUnavailable } from "./ocr.js";
import { csvLine, rowForJson, toBeespace, toCsv } from "./rows.js";

/** deps (tests pass doubles): { config, findActiveKey, signingSecretFor, scanImage, saveReceipt, health } */
export function createApp(deps) {
  const { config, findActiveKey, signingSecretFor, scanImage, saveReceipt, health } = deps;
  const app = express();
  app.disable("x-powered-by");
  app.set("trust proxy", "loopback");                    // the HTTPS reverse proxy runs on the same machine
  // no CORS on purpose: this is server-to-server; browsers on other sites must not call it

  const bodyLimit = Math.ceil((config.maxImages * config.maxImageBytes * 4) / 3) + 1024 * 1024;
  // keep the exact bytes received: the signature is checked on them, not on a re-serialised copy
  app.use(express.json({ limit: bodyLimit, verify: (req, _res, buf) => { req.rawBody = buf; } }));
  app.use(express.raw({ type: "multipart/form-data", limit: config.maxImages * config.maxImageBytes + 1024 * 1024 }));
  // any other type: kept too (small), so the signature is still checked on the real bytes before the 415
  app.use(express.raw({ type: (req) => !req.is("application/json") && !req.is("multipart/form-data"), limit: "1mb" }));
  app.use((req, _res, next) => { if (Buffer.isBuffer(req.body)) req.rawBody = req.body; next(); });

  // one log line per call: never the body, never the key (only its prefix)
  app.use((req, res, next) => {
    const t0 = Date.now();
    res.on("finish", () => console.log(`${new Date().toISOString()} ${req.method} ${req.path} ${res.statusCode} `
      + `${Date.now() - t0}ms key=${req.apiKey?.key_prefix ?? "-"}`));
    next();
  });

  app.get("/beespace/v1/health", async (_req, res) => {
    const h = await health();
    res.status(h.db && h.ocr ? 200 : 503).json({ ok: h.db && h.ocr, ...h });
  });

  // ---- API key + signature + rate limit (per key, per minute)
  const hits = new Map();                                // key id -> timestamps of the last minute
  const seen = new Map();                                // signature -> expiry: each signed request is accepted once
  const requireKey = async (req, res, next) => {
    const key = req.get("x-api-key");
    const found = key ? await findActiveKey(key) : null;
    if (!found) return res.status(401).json({ error: "Missing or invalid API key." });
    req.apiKey = found;

    const ts = req.get("x-timestamp") ?? "";
    const m = /^v1=([0-9a-f]{64})$/.exec(req.get("x-signature") ?? "");
    const nowSec = Math.floor(Date.now() / 1000);
    if (!/^\d{10}$/.test(ts) || !m) return res.status(401).json({ error: "Missing request signature." });
    if (Math.abs(nowSec - Number(ts)) > config.signatureMaxAgeSec) {
      return res.status(401).json({ error: "The request signature has expired: sign with the current time." });
    }
    const expected = Buffer.from(sign(signingSecretFor(found.id), ts, req.rawBody ?? Buffer.alloc(0)), "hex");
    const given = Buffer.from(m[1], "hex");
    if (!crypto.timingSafeEqual(expected, given)) return res.status(401).json({ error: "Invalid request signature." });
    for (const [sig, exp] of seen) if (exp < nowSec) seen.delete(sig);
    if (seen.has(m[1])) return res.status(401).json({ error: "This signed request was already used." });
    seen.set(m[1], nowSec + config.signatureMaxAgeSec);

    const now = Date.now();
    const recent = (hits.get(found.id) || []).filter((t) => now - t < 60_000);
    if (recent.length >= config.ratePerMinute) {
      res.set("Retry-After", String(Math.ceil((60_000 - (now - recent[0])) / 1000)));
      return res.status(429).json({ error: `Too many requests: ${config.ratePerMinute} per minute at most.` });
    }
    recent.push(now);
    hits.set(found.id, recent);
    next();
  };

  app.post("/beespace/v1/receipts", requireKey, async (req, res) => {
    const cleanName = (n) => (typeof n === "string" ? n.replace(/[^\w.\- ]/g, "_").slice(0, 120) : null);
    const tooMany = { error: `${config.maxImages} images per call at most.` };
    const none = { error: "Send at least one image." };
    let employeeRaw;
    let decoded;               // [{ position, filename, ext, bytes } | { position, filename, error }]

    if (req.is("multipart/form-data")) {
      // files sent as multipart: field employee_ref + one file per receipt
      const mp = await parseMultipart(req.rawBody, req.get("content-type"), config).catch(() => null);
      if (!mp) return res.status(400).json({ error: "The multipart body couldn't be read." });
      if (mp.tooMany) return res.status(400).json(tooMany);
      if (mp.files.length === 0) return res.status(400).json(none);
      employeeRaw = mp.fields.employee_ref;
      decoded = mp.files.map((f, i) => ({ position: i, filename: cleanName(f.filename),
        ...(f.truncated ? { error: `The image is larger than ${Math.round(config.maxImageBytes / 1048576)} MB.` }
          : checkImage(f.bytes, config.maxImageBytes)) }));
    } else if (req.is("application/json")) {
      // images as base64 in JSON
      const images = Array.isArray(req.body?.images) ? req.body.images : null;
      if (!images || images.length === 0) return res.status(400).json(none);
      if (images.length > config.maxImages) return res.status(400).json(tooMany);
      employeeRaw = req.body.employee_ref;
      decoded = images.map((im, i) => ({ position: i, filename: cleanName(im?.filename),
        ...decodeImage(im?.content, config.maxImageBytes) }));
    } else {
      return res.status(415).json({ error: "Send the receipts as application/json or multipart/form-data." });
    }
    const employeeRef = employeeRaw == null ? null : String(employeeRaw).trim().slice(0, 100) || null;

    const batchId = crypto.randomUUID();
    const receipts = [];
    const rows = [];
    for (const d of decoded) {
      let scan = null;
      let result;
      if (d.error) result = { status: "failed", problems: [d.error], missing: [], row: null, extracted: null };
      else {
        try {
          scan = await scanImage(d);
        } catch (e) {
          if (e instanceof OcrUnavailable) {
            return res.status(503).json({ error: `${e.message} Nothing was processed past image ${d.position}; try again later.`,
              batch_id: batchId, receipts });
          }
          throw e;
        }
        result = toBeespace(scan);
      }
      const line = result.row ? csvLine(result.row) : null;
      const receiptId = d.error ? null : await saveReceipt({
        apiKeyId: req.apiKey.id, batchId, position: d.position, employeeRef, filename: d.filename,
        image: d, status: result.status, problems: result.problems, row: result.row, csvLine: line, scan,
      });
      if (result.row) rows.push(result.row);
      receipts.push({ position: d.position, receipt_id: receiptId, filename: d.filename, status: result.status,
        problems: result.problems, missing: result.missing, row: result.row ? rowForJson(result.row) : null,
        extracted: result.extracted });
    }

    const csv = toCsv(rows);
    if (req.query.format === "csv") {
      res.set("X-Batch-Id", batchId);
      return res.type("text/csv; charset=utf-8").send(Buffer.from(csv, "utf8"));
    }
    res.json({ batch_id: batchId, csv, receipts });
  });

  app.use((_req, res) => res.status(404).json({ error: "Not found." }));
  // eslint-disable-next-line no-unused-vars
  app.use((err, _req, res, _next) => {
    if (err.type === "entity.too.large") return res.status(413).json({ error: "The request is too big." });
    if (err.type === "entity.parse.failed") return res.status(400).json({ error: "The body isn't valid JSON." });
    if (err.type === "encoding.unsupported" || err.type === "charset.unsupported") {
      return res.status(415).json({ error: "Unsupported body encoding." });
    }
    console.error(err);
    res.status(500).json({ error: "Something went wrong on the server." });
  });
  return app;
}
