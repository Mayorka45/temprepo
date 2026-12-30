"""
reçu API client in plain Python 3.8+ (standard library only: no pip install).

Sends receipt photos to reçu, signed with HMAC-SHA256, and prints the BeeSpace expense-sheet lines.

    export RECU_API=https://recu.munisys.example/beespace/v1     # given by Munisys IT
    export RECU_API_KEY=bsk_...                                   # given by Munisys IT
    export RECU_SIGNING_SECRET=bss_...                            # given by Munisys IT, never sent
    python recu_client.py receipt1.jpg [receipt2.jpg ...] [--employee EMP-042] [--json]

Used as a module: send_receipts(paths, employee_ref) -> the parsed JSON answer (raises RecuError on refusal).
The receipts travel as JSON with base64 images (the Java template shows the multipart form of the same call).
"""
import base64
import hashlib
import hmac
import json
import os
import sys
import time
import urllib.error
import urllib.request

API = os.environ.get("RECU_API", "http://127.0.0.1:4100/beespace/v1").rstrip("/")


class RecuError(Exception):
    """A refused call: .status is the HTTP status, str() is reçu's message."""
    def __init__(self, status, message, retry_after=None):
        super().__init__(message)
        self.status, self.retry_after = status, retry_after


def sign(secret: str, timestamp: str, body: bytes) -> str:
    """hex( HMAC-SHA256( secret, timestamp + "." + body ) ), lowercase, 64 characters."""
    return hmac.new(secret.encode(), timestamp.encode() + b"." + body, hashlib.sha256).hexdigest()


def send_receipts(paths, employee_ref=None):
    key, secret = os.environ.get("RECU_API_KEY"), os.environ.get("RECU_SIGNING_SECRET")
    if not key or not secret:
        raise SystemExit("Set RECU_API_KEY and RECU_SIGNING_SECRET (given by Munisys IT).")
    images = [{"filename": os.path.basename(p), "content": base64.b64encode(open(p, "rb").read()).decode()} for p in paths]
    # 1. the body, serialised ONCE: these exact bytes are signed and sent
    body = json.dumps({"employee_ref": employee_ref, "images": images}, separators=(",", ":")).encode()
    # 2. the timestamp: now, in Unix seconds
    ts = str(int(time.time()))
    # 3-6. sign and send
    req = urllib.request.Request(f"{API}/receipts", data=body, method="POST", headers={
        "Content-Type": "application/json", "X-API-Key": key,
        "X-Timestamp": ts, "X-Signature": "v1=" + sign(secret, ts, body)})
    try:
        with urllib.request.urlopen(req, timeout=120) as r:
            return json.loads(r.read())
    except urllib.error.HTTPError as e:
        try:
            message = json.loads(e.read()).get("error", e.reason)
        except ValueError:
            message = e.reason
        raise RecuError(e.code, message, e.headers.get("Retry-After")) from None


COLUMNS = {"petit_dejeuner": "Petit déjeuner", "dejeuner": "Déjeuner", "diner": "Dîner",
           "hotel": "Hôtel", "parking": "Parking", "divers": "Divers"}

if __name__ == "__main__":
    args = sys.argv[1:]
    employee = args[args.index("--employee") + 1] if "--employee" in args else None
    files = [a for i, a in enumerate(args) if not a.startswith("--") and (i == 0 or args[i - 1] != "--employee")]
    if not files:
        raise SystemExit(__doc__)
    try:
        out = send_receipts(files, employee)
    except RecuError as e:
        print(f"reçu refused the call: HTTP {e.status}: {e}" + (f" (retry in {e.retry_after} s)" if e.retry_after else ""))
        sys.exit(1)
    if "--json" in args:
        print(json.dumps(out, ensure_ascii=False, indent=2))
        sys.exit(0)
    print(f"batch {out['batch_id']}")
    for r in out["receipts"]:
        row = r.get("row") or {}
        col = next((k for k in COLUMNS if row.get(k)), None)
        line = f"{row['date']}  {COLUMNS[col]}  {row[col]} MAD" if col else ""
        print(f"  #{r['position']} {r['filename']}: {r['status']}  {line}")
        for p in r["problems"]:
            print(f"      - {p}")
        if r.get("missing"):
            print(f"      missing: {', '.join(r['missing'])}")
    print("\nBeeSpace CSV:\n" + out["csv"])
