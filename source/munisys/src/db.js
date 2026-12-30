// The integration's own tables, in the reçu database. They are created here if missing and never touch the
// capstone's tables: a receipt sent by BeeSpace is kept as a trace only (no expense, no anomaly check, no review).
import pg from "pg";
import { config } from "./config.js";

pg.types.setTypeParser(1700, (v) => (v === null ? null : Number(v)));     // numeric -> number

export const pool = new pg.Pool({ connectionString: config.databaseUrl, max: 5 });

const SCHEMA = `
CREATE TABLE IF NOT EXISTS munisys_api_keys (
  id           serial PRIMARY KEY,
  name         text        NOT NULL,                 -- who holds it ("BeeSpace production")
  key_prefix   text        NOT NULL,                 -- first characters, to recognise a key in lists and logs
  key_hash     char(64)    NOT NULL UNIQUE,          -- sha256 of the key; the key itself is never stored
  created_at   timestamptz NOT NULL DEFAULT now(),
  last_used_at timestamptz,
  revoked_at   timestamptz
);

CREATE TABLE IF NOT EXISTS munisys_receipts (
  id            bigserial PRIMARY KEY,
  received_at   timestamptz NOT NULL DEFAULT now(),
  api_key_id    integer     NOT NULL REFERENCES munisys_api_keys(id),
  batch_id      uuid        NOT NULL,                -- one call to the endpoint
  position      integer     NOT NULL,                -- index of the image in that call
  employee_ref  text,                                -- whatever BeeSpace sends to say whose receipt it is
  filename      text,
  image_path    text,                                -- file in MUNISYS_STORAGE_DIR
  image_sha256  char(64)    NOT NULL,
  image_bytes   integer     NOT NULL,
  status        text        NOT NULL,
  problems      jsonb       NOT NULL DEFAULT '[]',
  beespace_row  jsonb,                               -- the row returned to BeeSpace (null when failed)
  csv_line      text,
  ocr_fields    jsonb,                               -- what the scanner read, for the trace
  classification jsonb,
  ocr_engine    text,
  elapsed_ms    integer
);
-- 1.1: the "incomplete" status (receipt read, date and/or column missing)
ALTER TABLE munisys_receipts DROP CONSTRAINT IF EXISTS munisys_receipts_status_check;
ALTER TABLE munisys_receipts ADD CONSTRAINT munisys_receipts_status_check
  CHECK (status IN ('ok', 'needs_review', 'incomplete', 'failed'));
CREATE INDEX IF NOT EXISTS munisys_receipts_batch ON munisys_receipts (batch_id);
CREATE INDEX IF NOT EXISTS munisys_receipts_received ON munisys_receipts (received_at);
`;

export async function ensureSchema() {
  await pool.query(SCHEMA);
}
