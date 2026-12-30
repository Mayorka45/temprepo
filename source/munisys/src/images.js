// Receipt images arrive as base64 (plain or a data URL). The type is decided from the file's first bytes, never
// from a name or a declared type, so only real JPEG / PNG / WebP images reach the scanner.

const B64_RE = /^[A-Za-z0-9+/]+={0,2}$/;

/** -> { ext, bytes } or { error } */
export function decodeImage(content, maxBytes) {
  if (typeof content !== "string" || !content) return { error: "No image content." };
  const raw = content.replace(/^data:[\w/+.-]+;base64,/, "").replace(/\s+/g, "");
  if (raw.length % 4 !== 0 || !B64_RE.test(raw)) return { error: "The image isn't valid base64." };
  if (raw.length * 3 / 4 > maxBytes + 3) return { error: `The image is larger than ${Math.round(maxBytes / 1048576)} MB.` };
  return checkImage(Buffer.from(raw, "base64"), maxBytes);
}

/** raw image bytes (from base64 or a multipart file) -> { ext, bytes } or { error } */
export function checkImage(bytes, maxBytes) {
  if (!bytes?.length) return { error: "No image content." };
  if (bytes.length > maxBytes) return { error: `The image is larger than ${Math.round(maxBytes / 1048576)} MB.` };
  const ext = sniff(bytes);
  if (!ext) return { error: "Only JPEG, PNG and WebP images are accepted." };
  return { ext, bytes };
}

export function sniff(b) {
  if (b.length >= 3 && b[0] === 0xff && b[1] === 0xd8 && b[2] === 0xff) return "jpg";
  if (b.length >= 8 && b.subarray(0, 8).equals(Buffer.from([0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a]))) return "png";
  if (b.length >= 12 && b.toString("ascii", 0, 4) === "RIFF" && b.toString("ascii", 8, 12) === "WEBP") return "webp";
  return null;
}

export const MIME = { jpg: "image/jpeg", png: "image/png", webp: "image/webp" };
