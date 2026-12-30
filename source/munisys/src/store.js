// The trace: every image BeeSpace sends is kept (file + one row in munisys_receipts), whatever the result.
import crypto from "node:crypto";
import { mkdir, writeFile } from "node:fs/promises";
import path from "node:path";
import { config } from "./config.js";
import { pool } from "./db.js";

export async function saveReceipt(r) {
  const { rows } = await pool.query(
    `INSERT INTO munisys_receipts (api_key_id, batch_id, position, employee_ref, filename, image_sha256, image_bytes,
       status, problems, beespace_row, csv_line, ocr_fields, classification, ocr_engine, elapsed_ms)
     VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12,$13,$14,$15) RETURNING id`,
    [r.apiKeyId, r.batchId, r.position, r.employeeRef, r.filename,
     crypto.createHash("sha256").update(r.image.bytes).digest("hex"), r.image.bytes.length,
     r.status, JSON.stringify(r.problems), r.row ? JSON.stringify(r.row) : null, r.csvLine,
     r.scan?.fields ? JSON.stringify(r.scan.fields) : null, r.scan?.category ? JSON.stringify(r.scan.category) : null,
     r.scan?.ocr_engine ?? null, r.scan?.elapsed_ms ?? null]);
  const id = Number(rows[0].id);                              // bigserial comes back as text from pg
  await mkdir(config.storageDir, { recursive: true });
  const file = `${id}.${r.image.ext}`;                        // the name is ours, never the caller's
  await writeFile(path.join(config.storageDir, file), r.image.bytes);
  await pool.query(`UPDATE munisys_receipts SET image_path = $1 WHERE id = $2`, [file, id]);
  return id;
}
