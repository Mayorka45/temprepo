"""
OCR service for the BeeSpace integration: the reçu scanner (ONNX OCR -> receipt parser -> category classifier)
and nothing else (no anomaly model, no LLM, no Paddle), so its Docker image stays small.

Same contract as reçu's server.py for the two routes the integration uses:
    GET  /health     -> {"ok": true}
    POST /api/scan   -> body = raw image bytes -> {fields, category, lines, width, height, elapsed_ms, ocr_engine}

It imports the capstone's modules unchanged (capture_ocr, ocr_engine, receipt_geometry, receipt_classifier).
Settings (environment): OCR_HOST (127.0.0.1), OCR_PORT (8000), RECU_ROOT (folder holding those modules),
OCR_EMBEDDINGS=0 to run the classifier without its multilingual embedding model.
"""
import json
import os
import sys
import time
from http.server import BaseHTTPRequestHandler, HTTPServer

ROOT = os.environ.get("RECU_ROOT") or os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import cv2  # noqa: E402
import numpy as np  # noqa: E402

from capture_ocr import ENABLE_IMAGE_ENHANCEMENT, MAX_OCR_WIDTH, enhance_receipt_for_ocr  # noqa: E402
from ocr_engine import OcrEngine  # noqa: E402
from receipt_classifier import ReceiptClassifier, classify_fields  # noqa: E402
from receipt_geometry import parse_receipt  # noqa: E402

HOST = os.environ.get("OCR_HOST", "127.0.0.1")
PORT = int(os.environ.get("OCR_PORT", "8000"))
MAX_BYTES = 15 * 1024 * 1024
USE_EMBEDDINGS = os.environ.get("OCR_EMBEDDINGS", "1") != "0"

ocr = None
clf = None


def scan(data: bytes) -> dict:
    img = cv2.imdecode(np.frombuffer(data, np.uint8), cv2.IMREAD_COLOR)
    if img is None:
        raise ValueError("That file isn't a readable image.")
    t0 = time.perf_counter()
    if ENABLE_IMAGE_ENHANCEMENT:
        img = enhance_receipt_for_ocr(img)
    h, w = img.shape[:2]
    if w > MAX_OCR_WIDTH:
        img = cv2.resize(img, (MAX_OCR_WIDTH, int(h * MAX_OCR_WIDTH / w)), interpolation=cv2.INTER_AREA)
        h, w = img.shape[:2]
    lines, engine = ocr.read(img)
    if not lines:
        raise ValueError("No text found. Try better light and a flatter receipt.")
    fields = parse_receipt([(l["box"], l["text"], l["confidence"]) for l in lines])
    try:
        category = classify_fields(fields, [l["text"] for l in lines], clf)
    except Exception as e:                     # a classifier bug must not lose the scan
        print("classify failed:", repr(e), flush=True)
        category = None
    return {"fields": fields, "category": category, "lines": lines, "width": w, "height": h,
            "elapsed_ms": round((time.perf_counter() - t0) * 1000), "ocr_engine": engine}


class Handler(BaseHTTPRequestHandler):
    def _reply(self, status: int, payload: dict):
        data = json.dumps(payload, ensure_ascii=False, default=str).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        if self.path == "/health":
            return self._reply(200, {"ok": True})
        self._reply(404, {"error": "not found"})

    def do_POST(self):
        if self.path != "/api/scan":
            return self._reply(404, {"error": "not found"})
        size = int(self.headers.get("Content-Length") or 0)
        if size <= 0:
            return self._reply(400, {"error": "Empty request body."})
        if size > MAX_BYTES:
            return self._reply(413, {"error": "Image is over 15 MB."})
        try:
            self._reply(200, scan(self.rfile.read(size)))
        except ValueError as e:
            self._reply(400, {"error": str(e)})
        except Exception as e:                 # keep the service alive on OCR / parser bugs
            print("scan failed:", repr(e), flush=True)
            self._reply(500, {"error": "Scan failed on the server."})

    def log_message(self, fmt, *args):         # one short line per request, no bodies
        print(f"{self.address_string()} {fmt % args}", flush=True)


if __name__ == "__main__":
    ocr = OcrEngine()
    clf = ReceiptClassifier(use_ml_fallback=USE_EMBEDDINGS, memory_path=None)
    clf.classify("warm up", [{"line": "cafe"}])    # trains + loads the embedding model before the first scan
    print(f"reçu OCR service for BeeSpace on http://{HOST}:{PORT}", flush=True)
    HTTPServer((HOST, PORT), Handler).serve_forever()   # one receipt at a time, like reçu's server.py
