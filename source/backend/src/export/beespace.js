// BeeSpace "note de frais" export: one CSV per calendar month, one row per expense
// (BeeSpace does the sums itself, so nothing is added up here).
// Pure functions (no database), so they can be tested on their own: see test/beespace.test.js.
//
// BeeSpace imports a file all-or-nothing, so nothing is written while any expense has a problem:
// expenseRows() returns { rows, problems } and the route refuses to build a file when problems is not empty.

export const HEADER = ["date", "petit_dejeuner", "dejeuner", "diner", "hotel", "parking", "divers", "km",
  "code_client", "code_projet", "id_opportunite", "commentaire"];
const AMOUNTS = ["petit_dejeuner", "dejeuner", "diner", "hotel", "parking", "divers"];

// expenses.sheet_column (what the employee confirmed after the scan) -> BeeSpace column
const COLUMN_FIELD = { "P. déj": "petit_dejeuner", "Déj.": "dejeuner", "Dîner": "diner", "Hôtel": "hotel",
  "Park.": "parking", "Divers": "divers" };

// "18 JUIL 2025", "3 sept. 24": French and English month names, matched on their first letters (accents removed)
const MONTHS = [["janv", "jan"], ["fev", "feb"], ["mars", "mar"], ["avr", "apr"], ["mai", "may"], ["juin", "jun"],
  ["juil", "jul"], ["aou", "aug"], ["sep"], ["oct"], ["nov"], ["dec"]];
const plain = (s) => s.normalize("NFD").replace(/[\u0300-\u036f]/g, "").toLowerCase().replace(/\./g, "");
const monthFromName = (s) => {
  const w = plain(s);
  const i = MONTHS.findIndex((names) => names.some((n) => w.startsWith(n)));
  return i < 0 ? null : i + 1;
};
const fullYear = (y) => (y < 100 ? 2000 + y : y);
const pad = (n) => String(n).padStart(2, "0");
const isRealDate = (y, m, d) => {
  const dt = new Date(Date.UTC(y, m - 1, d));
  return dt.getUTCFullYear() === y && dt.getUTCMonth() === m - 1 && dt.getUTCDate() === d;
};

/** A receipt date as printed -> "yyyy-MM-dd", or null when it can't be read.
 *  Day-first (Moroccan receipts) unless the parts only make sense another way. When several readings are
 *  possible ("05/10/19"), the one in `want` ("yyyy-MM", the sheet month) wins. */
export function normalizeDate(text, want = null) {
  if (typeof text !== "string") return null;
  const s = text.trim();
  let candidates = [];
  let m;
  if ((m = /^(\d{4})[/.-](\d{1,2})[/.-](\d{1,2})$/.exec(s))) {
    candidates = [[+m[1], +m[2], +m[3]]];
  } else if ((m = /^(\d{1,2})[/.-](\d{1,2})[/.-](\d{2}|\d{4})$/.exec(s))) {
    const [a, b, c] = [+m[1], +m[2], +m[3]];
    candidates = [[fullYear(c), b, a], [fullYear(c), a, b]];                 // dd/mm/yy, then mm/dd/yy
    if (m[3].length === 2) candidates.push([fullYear(a), b, c]);            // yy/mm/dd
  } else if ((m = /^(\d{1,2})\s+([A-Za-zÀ-ÿ.]{3,6})\s+(\d{2}|\d{4})$/.exec(s))) {
    const month = monthFromName(m[2]);
    if (month) candidates = [[fullYear(+m[3]), month, +m[1]]];
  }
  const valid = candidates.filter(([y, mo, d]) => isRealDate(y, mo, d)).map(([y, mo, d]) => `${y}-${pad(mo)}-${pad(d)}`);
  return valid.find((d) => want && d.startsWith(want)) ?? valid[0] ?? null;
}

const toCents = (v) => Math.round(Number(v) * 100);
/** cents -> "123.50"; 0 -> "" (BeeSpace wants an empty cell, not 0) */
export const formatAmount = (cents) => (cents ? `${Math.floor(cents / 100)}.${pad(cents % 100)}` : "");

const why = (e) => (e.status === "rejected" ? (e.review_note?.trim() || "refusé") : "en attente de validation");

/** expenses: rows from the database (id, receipt_no, merchant, receipt_date, total, currency, sheet_column,
 *  category, status, review_note). month: "yyyy-MM".  -> { rows, problems }
 *  rows:     [{ date, petit_dejeuner: cents, ..., divers: cents, comments: [] }]: one per expense, its amount in
 *            its own column only, sorted by date then id
 *  problems: [{ id, receipt_no, merchant, problem }]: one per expense that can't go in the file */
export function expenseRows(expenses, month) {
  const rows = [];
  const problems = [];
  for (const e of expenses) {
    const flag = (problem) => problems.push({ id: Number(e.id), receipt_no: e.receipt_no ?? null, merchant: e.merchant ?? null, problem });
    const field = COLUMN_FIELD[e.sheet_column];
    const date = normalizeDate(e.receipt_date, month);
    const cents = e.total == null ? null : toCents(e.total);
    if ((e.currency ?? "MAD") !== "MAD") { flag(`Amount in ${e.currency}: BeeSpace takes MAD only.`); continue; }
    if (cents == null || !(cents > 0)) { flag("No total, or a total of 0."); continue; }
    if (!field) { flag("No expense column (P. déj, Déj., Dîner, Hôtel, Park., Divers)."); continue; }
    if (!date) { flag(`Can't read the date "${e.receipt_date ?? ""}".`); continue; }
    if (!date.startsWith(month)) { flag(`Dated ${date}, outside ${month}. Fix the date or the expense's month.`); continue; }

    const row = { id: Number(e.id), date, ...Object.fromEntries(AMOUNTS.map((k) => [k, 0])), comments: [] };
    row[field] = cents;
    if (field === "divers") {          // BeeSpace needs to know what a "divers" amount was
      const what = e.category && e.category !== "Miscellaneous" ? `${e.category} - ` : "";
      row.comments.push(`${what}${e.merchant?.trim() || "sans marchand"}`);
    }
    if (e.status !== "approved") row.comments.push(`Non pre-approuvé: ${why(e)}`);
    rows.push(row);
  }
  rows.sort((a, b) => a.date.localeCompare(b.date) || a.id - b.id);
  return { rows, problems };
}

/** A cell: no line breaks; quoted (inner quotes doubled) when it holds ; or " */
export function csvCell(v) {
  const s = String(v ?? "").replace(/[\r\n]+/g, " ");
  return /[;"]/.test(s) ? `"${s.replaceAll('"', '""')}"` : s;
}

/** rows from expenseRows -> the CSV text (UTF-8 without BOM is up to the caller: send it as is, no \uFEFF). */
export function toCsv(rows) {
  const lines = [HEADER.join(";")];
  for (const r of rows) {
    const comment = [...new Set(r.comments)].join(" | ");
    const cells = { date: r.date, ...Object.fromEntries(AMOUNTS.map((k) => [k, formatAmount(r[k])])),
      km: "", code_client: "", code_projet: "", id_opportunite: "", commentaire: comment };
    lines.push(HEADER.map((k) => csvCell(cells[k])).join(";"));
  }
  return lines.join("\r\n") + "\r\n";
}

export const MONTH_RE = /^(\d{4})-(0[1-9]|1[0-2])$/;
