// The reçu OCR service (server.py, POST /api/scan with the raw image). Unchanged; called one image at a time
// because it reads one receipt at a time.
import { config } from "./config.js";
import { MIME } from "./images.js";

export class OcrUnavailable extends Error {}

/** -> the scan result ({ fields, category, lines, elapsed_ms, ocr_engine, ... }) or { error } for an unreadable image.
 *  Throws OcrUnavailable when the service can't be reached at all. */
export async function scanImage({ ext, bytes }) {
  let r;
  try {
    r = await fetch(`${config.ocrUrl}/api/scan`, {
      method: "POST",
      headers: { "Content-Type": MIME[ext] },
      body: bytes,
      signal: AbortSignal.timeout(config.ocrTimeoutMs),
    });
  } catch (e) {
    throw new OcrUnavailable(e.name === "TimeoutError" ? "The OCR service took too long." : "The OCR service is unreachable.");
  }
  const body = await r.json().catch(() => ({}));
  if (r.ok) return body;
  // 400 = not a readable receipt, 500 = the scan crashed on this image: that image fails, the others go on.
  // Anything else (502, 503...) = the service itself is down: the whole call fails.
  if (r.status === 400 || r.status === 413 || r.status === 500) {
    return { error: body.error || `The image couldn't be read (${r.status}).` };
  }
  throw new OcrUnavailable(`The OCR service answered ${r.status}.`);
}
