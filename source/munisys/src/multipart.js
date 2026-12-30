// multipart/form-data bodies: the same receipts as the JSON form, sent as files.
//   field  employee_ref   (optional)
//   files  images         (1 to MUNISYS_MAX_IMAGES; any file field name is accepted, in the order sent)
// The body is parsed from the exact bytes the signature was checked on (req.rawBody), never re-read from the socket.
import Busboy from "busboy";

/** -> Promise<{ fields, files: [{ filename, bytes, truncated }], tooMany }>; rejects if the body isn't valid multipart */
export function parseMultipart(body, contentType, { maxImages, maxImageBytes }) {
  return new Promise((resolve, reject) => {
    let bb;
    try {
      bb = Busboy({ headers: { "content-type": contentType },
        limits: { files: maxImages, fileSize: maxImageBytes, fields: 10, fieldSize: 1024 } });
    } catch (e) {
      return reject(e);                                   // not multipart, or no boundary
    }
    const fields = {};
    const files = [];
    let tooMany = false;
    bb.on("field", (name, value) => { fields[name] = value; });
    bb.on("file", (_name, stream, info) => {
      const file = { filename: info.filename || null, chunks: [], truncated: false };
      files.push(file);
      stream.on("data", (c) => file.chunks.push(c));
      stream.on("limit", () => { file.truncated = true; });   // over the size limit: rest discarded
    });
    bb.on("filesLimit", () => { tooMany = true; });
    bb.on("error", reject);
    bb.on("close", () => resolve({
      fields, tooMany,
      files: files.map((f) => ({ filename: f.filename, bytes: Buffer.concat(f.chunks), truncated: f.truncated })),
    }));
    bb.end(body);
  });
}
