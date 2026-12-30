// API keys for the systems that call this service (BeeSpace). A key is 32 random bytes, shown once when it is
// created; only its sha256 is stored, so a copy of the database does not reveal any key.
//
// Each key also has a SIGNING SECRET: the caller signs every request with it (HMAC-SHA256), which proves the
// request comes from the key's holder and was not changed on the way. The secret is not stored either: it is
// derived from the key's id and the server's master secret (MUNISYS_SIGNING_MASTER), so the server can recompute
// it to check a signature, and a copy of the database alone can't forge one.
import crypto from "node:crypto";
import { requireSigningMaster } from "./config.js";
import { pool } from "./db.js";

export const signingSecretFor = (keyId, master = requireSigningMaster()) =>
  "bss_" + crypto.createHmac("sha256", master).update(`munisys-signing:${keyId}`).digest("base64url");

/** The signature a caller sends: hex HMAC-SHA256 of "<timestamp>.<raw body>" with its signing secret. */
export const sign = (secret, timestamp, rawBody) =>
  crypto.createHmac("sha256", secret).update(`${timestamp}.`).update(rawBody).digest("hex");

const PREFIX = "bsk_";
const KEY_RE = /^bsk_[A-Za-z0-9_-]{43}$/;

export const hashKey = (key) => crypto.createHash("sha256").update(key, "utf8").digest("hex");
export const newKey = () => PREFIX + crypto.randomBytes(32).toString("base64url");
export const looksLikeKey = (key) => typeof key === "string" && KEY_RE.test(key);

export async function createKey(name) {
  const key = newKey();
  const { rows } = await pool.query(
    `INSERT INTO munisys_api_keys (name, key_prefix, key_hash) VALUES ($1, $2, $3) RETURNING id, name, key_prefix, created_at`,
    [name, key.slice(0, 10), hashKey(key)]);
  return { ...rows[0], key, signingSecret: signingSecretFor(rows[0].id) };
}

export async function listKeys() {
  const { rows } = await pool.query(
    `SELECT id, name, key_prefix, created_at, last_used_at, revoked_at FROM munisys_api_keys ORDER BY id`);
  return rows;
}

export async function revokeKey(id) {
  const { rowCount } = await pool.query(
    `UPDATE munisys_api_keys SET revoked_at = now() WHERE id = $1 AND revoked_at IS NULL`, [id]);
  return rowCount === 1;
}

/** The active key matching `key`, or null. Lookup is by hash (an index), so no key text is ever compared. */
export async function findActiveKey(key) {
  if (!looksLikeKey(key)) return null;
  const { rows } = await pool.query(
    `UPDATE munisys_api_keys SET last_used_at = now() WHERE key_hash = $1 AND revoked_at IS NULL
     RETURNING id, name, key_prefix`, [hashKey(key)]);
  return rows[0] ?? null;
}
