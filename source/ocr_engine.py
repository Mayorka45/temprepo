"""
ocr_engine.py - the OCR engine behind server.py's /api/scan, with a fallback.

Two engines run the SAME models (PP-OCRv5 mobile detection + en_PP-OCRv5 mobile recognition):

  "onnx"    (default)  RapidOCR on ONNX Runtime. ~3.8x faster on this machine: 2.2 s instead of 8.5 s per scan.
  "paddle"  (fallback) PaddleOCR on Paddle, the original engine (capture_ocr.init_ocr). Slow on Windows CPUs
                       because Paddle's fast CPU mode (MKL-DNN) crashes there (see ENABLE_MKLDNN in capture_ocr.py).

Pick one with the environment variable RECU_OCR_ENGINE=onnx|paddle (default onnx). The fallback is automatic:
  - the ONNX engine fails to load (missing package, model download fails)  -> Paddle is used instead
  - one scan fails inside the ONNX engine                                  -> that image is read again with Paddle
Both return the same thing: [{"text", "confidence", "box": [[x, y] x4]}] in the coordinates of the image given,
so nothing after the OCR (parser, classifier, reviewer view) knows or cares which engine read the receipt.

Measured 2026-12-24, i7-14650HX, full /api/scan (server.scan) on the 18 receipts in images/: see docs/OCR_ENGINE.md.
  speed:  ONNX 2.22 s avg (max 2.79) vs Paddle 8.54 s avg (max 11.88)
  fields: date same 18/18, total 17/18, merchant 15/18, receipt n° 16/18, column 16/18, time 13/18.
"""
import os
import time

import numpy as np

from capture_ocr import TEXT_DET_LIMIT_SIDE_LEN

ENGINE = os.environ.get("RECU_OCR_ENGINE", "onnx").strip().lower()

# ONNX Runtime threads. 8 = the i7-14650HX's 8 performance cores: measured 1.05 s per receipt vs 2.09 s with every
# thread (-1), identical output. With all 24 threads the fast cores keep waiting on the 8 slow efficiency cores.
# Re-measure on other hardware (bench_ocr_engines.py): a good start is the number of performance cores.
ONNX_THREADS = int(os.environ.get("RECU_OCR_THREADS", "8"))


def _to_lines(boxes, texts, scores):
    return [{"text": t, "confidence": float(c), "box": [[int(x), int(y)] for x, y in b]}
            for b, t, c in zip(boxes, texts, scores)]


class PaddleEngine:
    """The original engine: PaddleOCR, configured in capture_ocr.init_ocr()."""
    name = "paddle"

    def __init__(self):
        from capture_ocr import init_ocr
        self.ocr = init_ocr()

    def read(self, img):
        lines = []
        for r in self.ocr.predict(img, text_det_limit_side_len=TEXT_DET_LIMIT_SIDE_LEN):
            polys = r.get("rec_polys")
            if polys is None:
                polys = r.get("dt_polys")
            texts, scores = r.get("rec_texts", []), r.get("rec_scores", [])
            if polys is None:
                lines += [{"text": t, "confidence": float(c), "box": []} for t, c in zip(texts, scores)]
            else:
                lines += _to_lines(polys, texts, scores)
        return lines


class OnnxEngine:
    """Same models on ONNX Runtime (RapidOCR), with Paddle's settings so both read the image the same way."""
    name = "onnx"

    def __init__(self):
        from rapidocr import LangDet, LangRec, ModelType, OCRVersion, RapidOCR
        print("Loading the ONNX OCR engine (downloads the models once, on the first run)...")
        t0 = time.perf_counter()
        self.ocr = RapidOCR(params={
            "Global.use_cls": False,          # = use_textline_orientation=False in capture_ocr (receipts are upright)
            "Global.text_score": 0.0,         # keep every line, like Paddle (score_thresh 0): the parser decides
            "Global.log_level": "warning",
            "EngineConfig.onnxruntime.intra_op_num_threads": ONNX_THREADS,
            "Global.use_preprocess_img": False,   # no extra resize of its own: server.py already sized the image
                                                  # (measured: with it on, image13's "PAUL" was read as "AUL")
            # detection: PaddleOCR's settings (limit_type "min", thresholds from its OCR pipeline config)
            "Det.ocr_version": OCRVersion.PPOCRV5, "Det.lang_type": LangDet.CH, "Det.model_type": ModelType.MOBILE,
            "Det.limit_side_len": TEXT_DET_LIMIT_SIDE_LEN, "Det.limit_type": "min",
            "Det.thresh": 0.3, "Det.box_thresh": 0.6, "Det.unclip_ratio": 1.5, "Det.use_dilation": False,
            # recognition: the same model capture_ocr uses (en_PP-OCRv5_mobile_rec)
            "Rec.ocr_version": OCRVersion.PPOCRV5, "Rec.lang_type": LangRec.EN, "Rec.model_type": ModelType.MOBILE,
            "Rec.rec_batch_num": 16,
        })
        self.ocr(np.full((100, 100, 3), 255, np.uint8))   # warmup, so the first receipt isn't slower
        print(f"ONNX OCR engine ready in {time.perf_counter() - t0:.2f}s.")

    def read(self, img):
        r = self.ocr(img)
        if r.boxes is None or r.txts is None:
            return []
        return _to_lines(r.boxes, r.txts, r.scores)


class OcrEngine:
    """What server.py uses: the chosen engine, and Paddle when it fails."""

    def __init__(self, engine=ENGINE):
        self.fallback = None
        if engine == "paddle":
            self.main = PaddleEngine()
        else:
            try:
                self.main = OnnxEngine()
            except Exception as e:   # missing package, failed model download...: the app must still scan
                print(f"ONNX OCR engine failed to load ({e!r}): using PaddleOCR instead.")
                self.main = PaddleEngine()
        print(f"OCR engine: {self.main.name}")

    @property
    def name(self):
        return self.main.name

    def read(self, img):
        """-> (lines, engine name that read them)"""
        try:
            return self.main.read(img), self.main.name
        except Exception as e:
            if self.main.name == "paddle":
                raise
            print(f"ONNX OCR failed on this image ({e!r}): reading it again with PaddleOCR.")
            if self.fallback is None:
                self.fallback = PaddleEngine()   # loaded only the first time it's needed (~2-3 s)
            return self.fallback.read(img), self.fallback.name
