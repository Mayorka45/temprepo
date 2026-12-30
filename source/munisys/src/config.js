// Settings, from munisys/.env (see .env.example). Nothing here is shared with the capstone's backend config.
import path from "node:path";
import { fileURLToPath } from "node:url";
import dotenv from "dotenv";

const root = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
dotenv.config({ path: path.join(root, ".env") });

const num = (name, fallback) => {
  const v = Number(process.env[name] ?? fallback);
  if (!Number.isFinite(v) || v <= 0) throw new Error(`${name} must be a positive number`);
  return v;
};

export const config = {
  databaseUrl: process.env.DATABASE_URL || "postgres://recu:recu_dev@localhost:5432/recu",
  ocrUrl: (process.env.OCR_URL || "http://127.0.0.1:8000").replace(/\/$/, ""),
  host: process.env.MUNISYS_HOST || "127.0.0.1",
  port: num("MUNISYS_PORT", 4100),
  storageDir: path.resolve(root, process.env.MUNISYS_STORAGE_DIR || "storage/receipts"),
  maxImages: num("MUNISYS_MAX_IMAGES", 10),
  maxImageBytes: num("MUNISYS_MAX_IMAGE_MB", 8) * 1024 * 1024,
  ratePerMinute: num("MUNISYS_RATE_PER_MINUTE", 30),
  ocrTimeoutMs: 90_000,
  // Master secret the per-key signing secrets are derived from (never sent anywhere). Changing it invalidates
  // every signing secret already given out.
  signingMaster: process.env.MUNISYS_SIGNING_MASTER || "",
  signatureMaxAgeSec: 300,          // a signed request older than 5 minutes is refused (replay protection)
};

export function requireSigningMaster() {
  if (config.signingMaster.length < 32) {
    throw new Error("MUNISYS_SIGNING_MASTER is missing or shorter than 32 characters: set it in munisys/.env "
      + "(generate one with: node -e \"console.log(require('crypto').randomBytes(32).toString('base64url'))\")");
  }
  return config.signingMaster;
}
