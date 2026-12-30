// One scanned receipt -> one BeeSpace expense-sheet row, in exactly the format of reçu's own BeeSpace export:
// the formatting functions are imported from the capstone (read-only), so both always produce the same file.
import { csvCell, formatAmount, HEADER, normalizeDate } from "../../backend/src/export/beespace.js";

export { HEADER };

// reçu expense-sheet column -> BeeSpace column
const COLUMN_FIELD = { "P. déj": "petit_dejeuner", "Déj.": "dejeuner", "Dîner": "diner", "Hôtel": "hotel",
  "Park.": "parking", "Divers": "divers" };
const AMOUNTS = ["petit_dejeuner", "dejeuner", "diner", "hotel", "parking", "divers"];
const LOW_TOTAL_CONFIDENCE = 0.8;

/** scan (the OCR service's answer) -> { status, problems, missing, row, extracted }
 *  status: "ok"            every field read with confidence
 *          "needs_review"  a row could be made, but something should be checked (reasons in problems)
 *          "incomplete"    the receipt was read and its total found, but its date and/or expense column are not on it
 *                          (or not readable): `missing` lists them, the caller completes them.
 *                          Only the date missing: a row with an empty date, in the CSV. The column missing: no row
 *                          (the amount has no column to go in), not in the CSV.
 *          "failed"        no usable receipt: unreadable image, no total, not in MAD (reasons in problems) */
export function toBeespace(scan) {
  if (!scan || scan.error) {
    return { status: "failed", problems: [scan?.error || "The image couldn't be read."], missing: [], row: null, extracted: null };
  }

  const f = scan.fields || {};
  const c = scan.category || {};
  const month = c.annee && c.mois ? `${c.annee}-${String(c.mois).padStart(2, "0")}` : null;
  const extracted = {
    merchant: f.merchant ?? null, date: f.date ?? null, time: f.time ?? null, receipt_no: f.receipt_no ?? null,
    total: f.total_amount ?? null, currency: f.currency ?? null,
    category: c.category ?? null, column: c.column ?? null,
  };

  const field = COLUMN_FIELD[c.column];
  const date = normalizeDate(f.date ?? null, month);
  const cents = f.total_amount == null ? null : Math.round(Number(f.total_amount) * 100);

  // no total or not MAD: nothing BeeSpace can use
  const fail = [];
  if ((f.currency || "MAD") !== "MAD") fail.push(`Amount in ${f.currency}: BeeSpace takes MAD only.`);
  if (!(cents > 0)) fail.push("No total could be read.");
  if (fail.length) return { status: "failed", problems: fail, missing: [], row: null, extracted };

  // total read, but the date and/or the column are missing: the caller completes them
  const missing = [];
  const toAsk = [];
  if (!date) {
    missing.push("date");
    toAsk.push(f.date ? `The date "${f.date}" couldn't be read: ask for it.` : "No date is printed on the receipt (or it is unreadable): ask for it.");
  }
  if (!field) {
    missing.push("column");
    toAsk.push(c.category && ["Meal", "Breakfast", "Lunch", "Dinner"].includes(c.category)
      ? "A meal, but the time isn't printed: ask whether it was breakfast, lunch or dinner."
      : "The expense column couldn't be decided: ask for it (breakfast, lunch, dinner, hotel, parking or misc).");
  }
  if (!field) return { status: "incomplete", problems: toAsk, missing, row: null, extracted };

  const review = [];
  const check = f.geometry?.total_check;
  const conf = f.reconciliation?.total_confidence;
  if (check && check.status !== "ok") review.push(...(check.flags?.length ? check.flags : ["The total should be checked."]));
  else if (conf != null && conf < LOW_TOTAL_CONFIDENCE) review.push("The total was read with low confidence.");
  if (c.needs_review) review.push("The expense column should be checked.");

  const row = { date: date || "", ...Object.fromEntries(AMOUNTS.map((k) => [k, k === field ? cents : 0])), commentaire: "" };
  if (field === "divers") {          // BeeSpace needs to know what a "divers" amount was
    const what = c.category && c.category !== "Miscellaneous" ? `${c.category} - ` : "";
    row.commentaire = `${what}${f.merchant?.trim() || "sans marchand"}`;
  }
  // only the date missing: the line is made with an empty date (BeeSpace or the employee fills it in)
  if (missing.length) return { status: "incomplete", problems: [...toAsk, ...new Set(review)], missing, row, extracted };
  return { status: review.length ? "needs_review" : "ok", problems: [...new Set(review)], missing: [], row, extracted };
}

/** a row -> one CSV line (no line ending), same cells as the reçu export */
export function csvLine(row) {
  const cells = { date: row.date, ...Object.fromEntries(AMOUNTS.map((k) => [k, formatAmount(row[k])])),
    km: "", code_client: "", code_projet: "", id_opportunite: "", commentaire: row.commentaire };
  return HEADER.map((k) => csvCell(cells[k])).join(";");
}

/** rows -> the whole CSV text: header + one line per row, CRLF, no BOM (as the reçu export) */
export const toCsv = (rows) => [HEADER.join(";"), ...rows.map(csvLine)].join("\r\n") + "\r\n";

/** the row as BeeSpace columns with formatted amounts, for the JSON answer */
export const rowForJson = (row) => ({
  date: row.date, ...Object.fromEntries(AMOUNTS.map((k) => [k, formatAmount(row[k])])), commentaire: row.commentaire,
});
