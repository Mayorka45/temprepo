"""
capture_ocr.py

Asks in the terminal whether to use the camera or an existing file:
  - 'cam'  -> opens the webcam; press '+' (or '=') to capture a photo and
             OCR it, 'q'/ESC to quit. Photos land in captures/.
  - 'file' -> prompts for a filename (extension optional) already sitting in
             images/ — put pictures you want to import there. Also accepts a
             full/relative path if you'd rather point at a file elsewhere.
  - 'batch'-> runs image1 .. image15 from images/ in one single run and
             appends everything to two debug files (see BATCH section).

Either way, results are OCR'd with PaddleOCR and receipt fields (merchant,
date, total, currency) are parsed out via receipt_parser.py.

IMAGE ENHANCEMENT: before OCR, each image goes through enhance_receipt_for_ocr()
- auto-crops to the receipt (drops the surrounding table/background so
  contrast steps aren't diluted by a big flat area)
- flattens the slow fold-shadow gradient (crumpled thermal paper) so a
  shadowed crease doesn't read as "darker ink" than it is
- bilateral filter + CLAHE + mild unsharp + gamma lift to make faded
  thermal-printer strokes pop without also amplifying paper grain
Toggle with ENABLE_IMAGE_ENHANCEMENT below. The cleaned-up image is saved
next to the raw/parsed output (toggle with SAVE_ENHANCED_IMAGE) so you can
check what OCR actually saw.

CROP SAFETY NET: the auto-crop is a guess, and a wrong guess (e.g. it keeps
only the header block) silently throws text away. ocr_best_of() therefore
reads the cropped image first and, if that finds fewer than MIN_EXPECTED_LINES
text lines, also reads the same image WITHOUT cropping and keeps whichever
version found more text. The crop used is printed ("auto-crop" / "full frame").

TIMING: every stage of the pipeline (image load, enhance, resize, OCR
inference, parsing, file I/O) is timed and printed after each run, plus a
summary table, plus ms/line to tell whether OCR cost scales with text
volume or is mostly fixed overhead.

MACHINE BASELINE: right before each OCR run, a tiny fixed CPU benchmark
(20 matrix multiplications) is timed and logged next to the OCR timing.
If ms/line doubles AND the baseline doubles, the machine was slow (power
mode, thermal throttling, background load), not the code. If ms/line
changes but the baseline stays flat, the change is in your code/config.

Folder layout:
    captures/            photos taken with the camera
        raw/             extracted plain text (.txt) for each capture
        parsed/          parsed receipt fields (.json) for each capture
        enhanced/        cleaned-up image actually fed to OCR (if enabled)
    images/              photos you import yourself (drop files in here)
        raw/             extracted plain text (.txt) for each import
                         + batch_raw.txt (every batch run appended here)
        parsed/          parsed receipt fields (.json) for each import
                         + batch_parsed.json (every batch run appended here)
        enhanced/        cleaned-up image actually fed to OCR (if enabled)

Setup:
    pip install opencv-python paddleocr paddlepaddle numpy

Note: paddlepaddle is the inference engine paddleocr depends on. On some
systems you may need a specific wheel (e.g. GPU vs CPU) — see
https://www.paddlepaddle.org.cn/en/install/quick for details if the plain
`pip install paddlepaddle` doesn't work for your platform.

Usage:
    python capture_ocr.py
"""

import json   # writing the per-receipt .json output and the batch json log
import os     # paths, folder creation, file existence checks
import sys    # sys.exit() on bad input / camera-open failure
import time   # perf_counter() for timing, strftime() for timestamps in filenames/logs

import cv2           # OpenCV: image load/resize/crop/filter, webcam capture
import numpy as np   # pixel-array math for the enhancement pipeline + the CPU baseline benchmark
# PaddleOCR is imported inside init_ocr(): server.py uses the faster ONNX engine by default (ocr_engine.py) and
# only loads Paddle as a fallback, so importing this file for its constants/enhancer mustn't load Paddle.

from receipt_geometry import parse_receipt  # your own module: raw OCR lines -> structured receipt fields

# ---- Top-level folders: camera captures vs. imported images. ----
CAPTURES_DIR = "captures"   # where photos taken with '+' in cam mode get saved
IMAGES_DIR = "images"       # where you drop your own photos for 'file'/'batch' mode

# Extensions to try when a filename is given without one (so "receipt1" finds
# "receipt1.jpg" automatically instead of forcing you to type the extension).
IMAGE_EXTENSIONS = [".png", ".jpg", ".jpeg", ".bmp", ".webp", ".tiff"]

# Which camera to use. 0 is usually the built-in laptop webcam (1, 2... would
# be other connected cameras, if any).
CAMERA_INDEX = 0

# Keys that trigger a capture (covers '+' and the unshifted '=' key,
# since on most keyboards '+' requires holding shift and OpenCV sometimes
# reports the base key instead). ord() converts the character to its
# underlying key-code integer, which is what cv2.waitKey() returns.
CAPTURE_KEYS = {ord("+"), ord("=")}
QUIT_KEYS = {ord("q"), 27}  # 27 = ESC key code

# If a captured frame is wider than this, downscale it before OCR — OCR
# speed scales with pixel count, and webcams often capture bigger than needed.
# The saved .png keeps full resolution; only the OCR pass uses the smaller copy.
MAX_OCR_WIDTH = 1600

# Caps the detection model's internal resize target (it upscales/downscales
# to this before running detection regardless of your input size). Lowering
# this cut a tiny 338x450 receipt from ~6s to much less — tune per your
# actual receipt sizes; too low risks missing small/faint text.
TEXT_DET_LIMIT_SIDE_LEN = 480

# ---- image enhancement (crumpled/faded thermal receipt cleanup) ----
# Runs after load, before resize/OCR. See enhance_receipt_for_ocr() below.
ENABLE_IMAGE_ENHANCEMENT = True  # master on/off switch for the whole cleanup step

# Save the enhanced image next to raw/parsed output so you can see exactly
# what got fed to OCR (handy for tuning the pipeline against real receipts).
SAVE_ENHANCED_IMAGE = True

# If auto-crop can't find a confident document boundary, the largest
# contour candidate still has to cover at least this fraction of the frame
# to be trusted — otherwise we skip cropping rather than risk cutting off
# part of the receipt. (0.05 = the candidate region must be at least 5% of
# the whole photo's area.)
MIN_CROP_AREA_FRACTION = 0.05

# Padding added around the detected receipt box, as a fraction of the box
# size. Generous on purpose: keeping a bit of table is harmless, cutting off
# a header or a total is not.
CROP_PAD_FRACTION = 0.04

# If the detected box already covers this much of the frame, cropping gains
# nothing — skip it and use the whole frame.
CROP_SKIP_ABOVE = 0.92

# A real receipt gives well over this many OCR text lines. If the cropped
# image gives fewer, the crop probably clipped the receipt, so ocr_best_of()
# retries on the uncropped frame and keeps whichever read more text.
MIN_EXPECTED_LINES = 10

# Ways of feeding the receipt to the OCR, tried in this order by ocr_best_of() until one reads at least
# MIN_EXPECTED_LINES lines. If none does, the one with the most readable text wins.
#   "auto-crop"   the detected receipt box
#   "column"      the box's left/right edges but the FULL photo height - rescues a crop that latched onto
#                 only the header (or any top/bottom slice) of the receipt
#   "full frame"  the whole photo, enhanced
#   "raw frame"   the whole photo with no enhancement at all (in case the enhancer itself is hurting)
# Remove names to make failing receipts faster; a receipt that reads cleanly on the first try never runs the rest.
CROP_LADDER = ("auto-crop", "column", "full frame", "raw frame")
COLUMN_PAD_FRACTION = 0.20   # extra width on each side of the "column" box, as a fraction of the box width
EDGE_TOUCH_FRACTION = 0.015  # text closer than this (x image size) to an invented crop edge counts as clipped

# OFF by default. When True, a read with 10+ lines is still rejected if text runs into an edge the crop invented
# (catches a crop that cuts the price column but keeps plenty of lines). On real receipts this fired too easily:
# it sent receipts that already read fine down the ladder, where a different step won and merchant/time/items got
# worse. The clipped sides are still printed in the ladder trail and the _cropbox.jpg either way.
CLIP_TRIGGERS_RETRY = False

# Save <image>_cropbox.jpg next to the enhanced image: the original photo with the detected box (green),
# the ladder step that won and what each step read. This is how you see WHY a receipt cropped badly.
SAVE_CROP_DEBUG = True

# If the (possibly cropped) image's longer side is under this, upscale it
# before filtering — thin thermal-printer strokes need enough pixels for
# the filters to help rather than just smear them. (In pixels.)
ENHANCE_UPSCALE_TARGET = 1000

# Where the running list of per-run timing summaries gets appended, so you
# can look back at multiple runs later instead of just the last one.
# NOTE: this is a NEW file name because the schema gained two columns
# (timestamp, baseline_s). Appending the new rows to the old timing_log.csv
# would mix schemas in one file.
TIMING_LOG = "timing_log_v2.csv"

# enable_mkldnn=True crashes on this Windows/paddlepaddle combo
# (NotImplementedError in onednn_instruction.cc) — keep False here.
ENABLE_MKLDNN = False

# 2 threads measured faster than 4/8 on this machine — re-test if you deploy
# to different hardware, this isn't universal.
CPU_THREADS = 2

# Machine baseline benchmark settings (see machine_baseline()). Matrix size
# and iteration count are both fixed constants — the point is that this
# workload NEVER changes between runs, so any change in how long it takes
# can only be explained by the machine itself running faster/slower.
BASELINE_MATRIX_SIZE = 600
BASELINE_ITERATIONS = 20

# Header row written once at the top of the timing CSV; column order here
# must match the order values are appended in append_timing_log() calls.
TIMING_LOG_HEADER = (
    "timestamp,image_path,image_width,image_height,line_count,"
    "load_s,enhance_s,resize_s,ocr_s,ms_per_line,parse_s,file_io_s,total_s,baseline_s\n"
)

# ---- BATCH: image1 .. image15 in one run, appended to two debug files ----
BATCH_IMAGE_PREFIX = "image"  # filenames are expected to look like "image1", "image2", ...
BATCH_FIRST = 1
BATCH_LAST = 15
# Every batch run is APPENDED to these two files (nothing gets overwritten) —
# so you build up a history of every batch you've ever run, rather than
# losing the previous run's output each time.
BATCH_RAW_FILE = os.path.join(IMAGES_DIR, "raw", "batch_raw.txt")
BATCH_PARSED_FILE = os.path.join(IMAGES_DIR, "parsed", "batch_parsed.json")


def machine_baseline():
    """
    Tiny fixed CPU benchmark: 20 multiplications of a 600x600 matrix.
    Returns elapsed seconds. The workload never changes, so if this number
    goes up between runs, the machine itself got slower (battery saver,
    thermal throttling, background processes) — not your OCR code.
    """
    # Random 600x600 matrix — the actual values don't matter, only that the
    # matrix stays the same SIZE every time, so the amount of work is fixed.
    a = np.random.rand(BASELINE_MATRIX_SIZE, BASELINE_MATRIX_SIZE)
    a @ a  # warm-up so one-time BLAS setup isn't counted
    t0 = time.perf_counter()
    for _ in range(BASELINE_ITERATIONS):
        a @ a  # the actual timed work: just matrix-multiply 20 times and discard the result
    return time.perf_counter() - t0


def ensure_output_dirs(base_dir):
    """Make sure base_dir/raw, base_dir/parsed, base_dir/enhanced exist."""
    raw_dir = os.path.join(base_dir, "raw")
    parsed_dir = os.path.join(base_dir, "parsed")
    enhanced_dir = os.path.join(base_dir, "enhanced")
    os.makedirs(base_dir, exist_ok=True)       # exist_ok=True: don't error if it's already there
    os.makedirs(raw_dir, exist_ok=True)
    os.makedirs(parsed_dir, exist_ok=True)
    os.makedirs(enhanced_dir, exist_ok=True)
    return raw_dir, parsed_dir, enhanced_dir


def resolve_image_path(name, search_dir):
    """
    Find an image the user referred to by name. Tries, in order:
      1. name as given (covers full/relative paths, and names with an
         extension that already exist)
      2. name inside search_dir, as given
      3. name (with or without an extension) inside search_dir, trying each
         of IMAGE_EXTENSIONS in turn — this is what makes the extension optional
    Returns the resolved path, or None if nothing matched.
    """
    # 1. Maybe they typed a full path, or a filename (with extension) that
    #    already exists relative to wherever the script is run from.
    if os.path.isfile(name):
        return name

    # 2. Maybe it's a bare filename meant to live inside search_dir (e.g.
    #    they typed "receipt1.jpg" and it's really "images/receipt1.jpg").
    direct = os.path.join(search_dir, name)
    if os.path.isfile(direct):
        return direct

    # 3. Extension-optional lookup: strip whatever extension (if any) they
    #    typed, then try every known extension in turn inside search_dir.
    stem = os.path.splitext(name)[0]
    for ext in IMAGE_EXTENSIONS:
        candidate = os.path.join(search_dir, stem + ext)
        if os.path.isfile(candidate):
            return candidate

    return None  # nothing matched any of the above


def _largest_box(mask, min_area):
    """Bounding box (x0, y0, x1, y1) of the biggest blob in a binary mask, or None if it is too small."""
    # RETR_EXTERNAL: only outermost contours (ignore shapes nested inside
    # other shapes, e.g. printed text within the receipt outline).
    # CHAIN_APPROX_SIMPLE: compress the contour to just its corner points.
    contours, _ = cv2.findContours(mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    if not contours:
        return None
    largest = max(contours, key=cv2.contourArea)
    if cv2.contourArea(largest) < min_area:
        return None
    x, y, w, h = cv2.boundingRect(largest)
    return (x, y, x + w, y + h)


def auto_crop_to_document(gray_full):
    """
    Find the receipt's bounding box. Returns (x0, y0, x1, y1) or None when
    cropping isn't worth the risk (then the caller uses the full frame).

    Two independent guesses are combined, and the crop is the UNION of both:
      A. edges: Canny edges, closed with a big kernel so the printed text
         block and the receipt outline merge into one blob. On its own this
         can latch onto just the header block (logo + first lines).
      B. paper brightness: paper is usually brighter than the table, so Otsu
         thresholding on a heavily blurred copy finds the whole sheet even
         when the edges are weak.
    Taking the union can only make the crop bigger than either guess alone,
    which is the safe direction: extra table is harmless, a clipped receipt
    loses text for good. If the union is almost the whole frame, no crop.
    """
    H, W = gray_full.shape[:2]
    min_area = MIN_CROP_AREA_FRACTION * H * W
    # Closing kernel scales with the photo so it behaves the same on a 640px
    # webcam frame and a 4000px phone photo. `| 1` forces it odd.
    k = max(15, min(H, W) // 25) | 1
    close_kernel = np.ones((k, k), np.uint8)

    # --- A. edge blob ---
    blurred = cv2.GaussianBlur(gray_full, (5, 5), 0)
    edges = cv2.Canny(blurred, 30, 100)
    edges = cv2.morphologyEx(edges, cv2.MORPH_CLOSE, close_kernel)
    box_edges = _largest_box(edges, min_area)

    # --- B. bright-paper blob ---
    soft = cv2.GaussianBlur(gray_full, (0, 0), max(3, min(H, W) // 100))
    _, bright = cv2.threshold(soft, 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)
    bright = cv2.morphologyEx(bright, cv2.MORPH_CLOSE, close_kernel)  # fills the dark text holes
    box_bright = _largest_box(bright, min_area)

    boxes = [b for b in (box_edges, box_bright) if b is not None]
    if not boxes:
        return None
    x0 = min(b[0] for b in boxes)
    y0 = min(b[1] for b in boxes)
    x1 = max(b[2] for b in boxes)
    y1 = max(b[3] for b in boxes)

    # Pad, then clamp to the image bounds.
    pad_x = max(10, int((x1 - x0) * CROP_PAD_FRACTION))
    pad_y = max(10, int((y1 - y0) * CROP_PAD_FRACTION))
    x0, y0 = max(0, x0 - pad_x), max(0, y0 - pad_y)
    x1, y1 = min(W, x1 + pad_x), min(H, y1 + pad_y)

    if (x1 - x0) * (y1 - y0) >= CROP_SKIP_ABOVE * H * W:
        return None  # the "receipt" is basically the whole photo, nothing to crop
    return (x0, y0, x1, y1)


def enhance_receipt_for_ocr(image_bgr, crop=True, box=None):
    """
    Crumpled/faded thermal-receipt cleanup, run before OCR:
      1. auto-crop to the document (drops surrounding background so later
         contrast steps aren't diluted by a big flat table/desk area);
         skipped when crop=False, or replaced by an explicit `box` (x0, y0, x1, y1)
      2. upscale if the crop is small — thin thermal-printer strokes need
         enough pixels for filtering to help rather than smear them
      3. bilateral filter: smooths flat shaded regions (paper folds) while
         mostly preserving sharp edges (character strokes)
      4. large-radius background flatten (divide out the slow fold-shadow
         gradient) so a shadowed crease doesn't read as "darker ink"
      5. CLAHE for local contrast, coarse tile grid so it reacts at
         receipt-scale, not per-wrinkle micro-contrast
      6. mild unsharp mask + gamma lift to crisp edges and brighten paper
    Returns a 3-channel BGR image (drops straight into ocr.predict).
    """
    # Grayscale is needed for the crop-detection step (Canny edges don't
    # care about color) and for most of the filtering below.
    gray_full = cv2.cvtColor(image_bgr, cv2.COLOR_BGR2GRAY)
    if box is None and crop:
        box = auto_crop_to_document(gray_full)
    # If a confident crop box was found, slice the ORIGINAL COLOR image to
    # it (not the grayscale one) so color info survives for later steps;
    # if no box was found, just use the whole uncropped image.
    cropped = image_bgr[box[1]:box[3], box[0]:box[2]] if box else image_bgr

    gray = cv2.cvtColor(cropped, cv2.COLOR_BGR2GRAY)

    # If the (now possibly cropped) image is small, upscale it first.
    # INTER_CUBIC gives smoother enlargement than nearest/linear, which
    # matters for thin printed strokes.
    if max(gray.shape) < ENHANCE_UPSCALE_TARGET:
        scale = ENHANCE_UPSCALE_TARGET / max(gray.shape)
        gray = cv2.resize(gray, None, fx=scale, fy=scale, interpolation=cv2.INTER_CUBIC)

    # Bilateral filter: like a blur, but it only smooths pixels that are
    # already similar in brightness to their neighbors, so it flattens
    # gradual shading (paper creases) without blurring sharp edges (text).
    # d=9: neighborhood diameter in pixels. sigmaColor/sigmaSpace=45:
    # how much brightness difference / spatial distance still counts as
    # "similar enough to smooth together".
    smooth = cv2.bilateralFilter(gray, d=9, sigmaColor=45, sigmaSpace=45)

    # Background flattening: estimate the slow-changing lighting/shadow
    # pattern by heavily blurring the smoothed image (a large kernel only
    # keeps the big, slow gradient, not individual characters), then divide
    # the image by that estimate. This cancels out a shadow that gradually
    # darkens one side of the receipt, which would otherwise look like
    # "darker ink" to a naive contrast step.
    k = max(smooth.shape) // 8     # kernel size scales with image size
    k = k if k % 2 == 1 else k + 1  # GaussianBlur requires an odd kernel size
    bg = cv2.GaussianBlur(smooth, (k, k), 0)
    flattened = cv2.divide(smooth, bg, scale=255)  # scale=255 keeps the result in normal 0-255 range

    # CLAHE = Contrast Limited Adaptive Histogram Equalization: boosts
    # local contrast so faded print becomes more readable, without
    # over-amplifying contrast in already-high-contrast areas (clipLimit
    # caps how much any one area can be stretched). tileGridSize=(8,8):
    # a coarse 8x8 grid of regions, so it reacts at "receipt section" scale
    # rather than zooming in on every individual wrinkle.
    clahe = cv2.createCLAHE(clipLimit=2.0, tileGridSize=(8, 8))
    contrast = clahe.apply(flattened)

    # Unsharp mask: blur the image, then subtract a weighted amount of that
    # blur from the original — this exaggerates edges (text strokes) to
    # make them crisper. addWeighted(contrast, 1.5, blur, -0.5, 0) means:
    # 1.5 * contrast - 0.5 * blur (a classic sharpening formula).
    blur = cv2.GaussianBlur(contrast, (0, 0), sigmaX=1.4)
    sharp = cv2.addWeighted(contrast, 1.5, blur, -0.5, 0)

    # Gamma correction: brightens midtones (gamma > 1 lifts darker values
    # more than bright ones) via a lookup table (LUT) — precomputing the
    # 256 possible output values once is much faster than doing the power
    # operation per-pixel.
    gamma = 1.25
    lut = np.array([((i / 255.0) ** (1.0 / gamma)) * 255 for i in range(256)]).astype("uint8")
    final_gray = cv2.LUT(sharp, lut)

    # PaddleOCR expects a 3-channel image, so convert the single-channel
    # grayscale result back to BGR (it'll just look grayscale, but the
    # array shape is right).
    return cv2.cvtColor(final_gray, cv2.COLOR_GRAY2BGR)


def prepare_for_ocr(image_bgr, crop=True, timings=None, box=None, enhance=True):
    """Enhance (auto-cropping when crop=True) and downscale one image for OCR.
    If a timings dict is given, the enhance/resize seconds are added to it."""
    t0 = time.perf_counter()
    if ENABLE_IMAGE_ENHANCEMENT and enhance:
        img = enhance_receipt_for_ocr(image_bgr, crop=crop, box=box)
    else:
        img = image_bgr
    t1 = time.perf_counter()
    h, w = img.shape[:2]
    if w > MAX_OCR_WIDTH:
        img = cv2.resize(img, (MAX_OCR_WIDTH, int(h * MAX_OCR_WIDTH / w)), interpolation=cv2.INTER_AREA)
    t2 = time.perf_counter()
    if timings is not None:
        timings["enhance_s"] += t1 - t0
        timings["resize_s"] += t2 - t1
    return img


def count_lines(result):
    """Number of recognized text lines in a PaddleOCR predict() result."""
    return sum(len(r.get("rec_texts", [])) for r in result)


LAST_CROP_INFO = {}   # filled by ocr_best_of(): {"box", "tried": [(mode, lines, clipped_sides)], "chosen"}


def read_score(result):
    """How much readable text an OCR result holds: characters weighted by confidence, ignoring junk (< 0.5)."""
    s = 0.0
    for r in result:
        for t, c in zip(r.get("rec_texts", []), r.get("rec_scores", [])):
            if c >= 0.5:
                s += len(t.strip()) * float(c)
    return s


def column_box(box, shape):
    """The crop's left/right edges (padded) but the full image height."""
    H, W = shape[:2]
    x0, _, x1, _ = box
    pad = int((x1 - x0) * COLUMN_PAD_FRACTION)
    return (max(0, x0 - pad), 0, min(W, x1 + pad), H)


def clipped_sides(result, img_shape, box, frame_shape):
    """
    Which sides of the OCR image have text running into them, counting only sides where the crop made up its own
    edge (the frame's own border can legitimately touch the receipt). Text touching such an edge means the crop
    cut through the receipt there. Returns e.g. ["right", "bottom"], or [] when clean / unknown.
    """
    if box is None:
        return []
    h, w = img_shape[:2]
    H, W = frame_shape[:2]
    tol_x, tol_y = max(6, EDGE_TOUCH_FRACTION * w), max(6, EDGE_TOUCH_FRACTION * h)
    inner = {"left": box[0] > 0.01 * W, "right": box[2] < 0.99 * W,
             "top": box[1] > 0.01 * H, "bottom": box[3] < 0.99 * H}
    hit = set()
    for r in result:
        polys = r.get("rec_polys")
        if polys is None:
            polys = r.get("dt_polys")
        if polys is None:
            continue
        for p in polys:
            p = np.asarray(p, dtype=float).reshape(-1, 2)
            if inner["left"] and p[:, 0].min() <= tol_x:
                hit.add("left")
            if inner["right"] and p[:, 0].max() >= w - tol_x:
                hit.add("right")
            if inner["top"] and p[:, 1].min() <= tol_y:
                hit.add("top")
            if inner["bottom"] and p[:, 1].max() >= h - tol_y:
                hit.add("bottom")
    return sorted(hit)


def ocr_best_of(ocr, original_bgr, timings=None):
    """
    Enhance + OCR the photo, trying the ways listed in CROP_LADDER until one reads cleanly: at least
    MIN_EXPECTED_LINES lines (and, only if CLIP_TRIGGERS_RETRY, no text running into an edge the crop invented).
    A receipt that reads well on the first try (the normal case) costs exactly one OCR pass and its result is
    identical to before. Otherwise every step is tried and the one with the most readable text wins.

    Returns (result, image_used, mode, n_lines). `mode` is the ladder step that won ("auto-crop", "column",
    "full frame", "raw frame") or "no enhancement"; image_used is exactly what the OCR saw.
    Details of every step land in LAST_CROP_INFO (used for the _cropbox.jpg debug picture).
    """
    def read(img):
        t0 = time.perf_counter()
        res = ocr.predict(img, text_det_limit_side_len=TEXT_DET_LIMIT_SIDE_LEN)
        if timings is not None:
            timings["ocr_s"] += time.perf_counter() - t0
        return res

    LAST_CROP_INFO.clear()
    if not ENABLE_IMAGE_ENHANCEMENT:
        img = prepare_for_ocr(original_bgr, crop=False, timings=timings, enhance=False)
        result = read(img)
        LAST_CROP_INFO.update(box=None, tried=[("no enhancement", count_lines(result), [])], chosen="no enhancement")
        return result, img, "no enhancement", count_lines(result)

    H, W = original_bgr.shape[:2]
    box = auto_crop_to_document(cv2.cvtColor(original_bgr, cv2.COLOR_BGR2GRAY))

    steps = []   # (mode, box handed to the enhancer, enhance?)
    for name in CROP_LADDER:
        if name == "auto-crop" and box:
            steps.append((name, box, True))
        elif name == "column" and box and (box[3] - box[1]) < 0.85 * H:
            steps.append((name, column_box(box, original_bgr.shape), True))
        elif name == "full frame":
            steps.append((name, None, True))
        elif name == "raw frame":
            steps.append((name, None, False))
    if not steps:
        steps = [("full frame", None, True)]

    best, tried = None, []
    for mode, bx, enh in steps:
        img = prepare_for_ocr(original_bgr, crop=False, timings=timings, box=bx, enhance=enh)
        result = read(img)
        n = count_lines(result)
        clip = clipped_sides(result, img.shape, bx, original_bgr.shape)
        tried.append((mode, n, clip))
        reject = bool(clip) and CLIP_TRIGGERS_RETRY
        value = read_score(result) * (0.7 if reject else 1.0)
        if best is None or value > best[0]:
            best = (value, result, img, mode, n)
        if n >= MIN_EXPECTED_LINES and not reject:
            best = (value, result, img, mode, n)   # good read: stop, don't pay for the rest of the ladder
            break

    if len(tried) > 1:
        trail = " -> ".join(f"{m}: {n} lines" + (f" (text cut at {'/'.join(c)})" if c else "") for m, n, c in tried)
        print(f"Crop ladder: {trail}. Kept: {best[3]}")
    LAST_CROP_INFO.update(box=box, tried=tried, chosen=best[3])
    return best[1], best[2], best[3], best[4]


def save_crop_debug(original_bgr, path):
    """Write the original photo with the detected receipt box (green) and what the crop ladder did."""
    img = original_bgr.copy()
    H, W = img.shape[:2]
    box = LAST_CROP_INFO.get("box")
    thick = max(3, min(H, W) // 200)
    if box:
        cv2.rectangle(img, (box[0], box[1]), (box[2], box[3]), (0, 200, 0), thick)
    scale = 1400 / max(H, W)
    if scale < 1:
        img = cv2.resize(img, None, fx=scale, fy=scale, interpolation=cv2.INTER_AREA)
    lines = [f"box: {box if box else 'none (full frame)'}  kept: {LAST_CROP_INFO.get('chosen')}"]
    for mode, n, clip in LAST_CROP_INFO.get("tried", []):
        lines.append(f"{mode}: {n} lines" + (f", text cut at {'/'.join(clip)}" if clip else ""))
    for i, text in enumerate(lines):
        cv2.putText(img, text, (10, 28 + 26 * i), cv2.FONT_HERSHEY_SIMPLEX, 0.7, (0, 0, 0), 4, cv2.LINE_AA)
        cv2.putText(img, text, (10, 28 + 26 * i), cv2.FONT_HERSHEY_SIMPLEX, 0.7, (0, 255, 255), 2, cv2.LINE_AA)
    cv2.imwrite(path, img)


def init_ocr():
    from paddleocr import PaddleOCR  # the actual OCR engine (imported here, see the note at the imports)
    print("Loading PaddleOCR model (this can take a moment on first run)...")
    t0 = time.perf_counter()
    # Speed tweaks:
    # - use_doc_orientation_classify / use_doc_unwarping: off, since we're not
    #   scanning crooked/warped document photos — skips 2 of the 5 sub-models.
    # - use_textline_orientation: off — this was the single biggest win
    #   (~17s -> ~6s), it's a whole extra model pass per line that's only
    #   needed if receipts might be rotated/upside-down.
    # - text_recognition_model_name: the generic "PP-OCRv5_mobile_rec".
    #   The English-only "en_PP-OCRv5_mobile_rec" was tested and discarded:
    #   ~5-10% faster, but it misread French vocabulary, and the receipts are
    #   majority French (Moroccan restaurant/retail). Accuracy wins here.
    # - mobile detection model: much faster than the "medium" default.
    # - enable_mkldnn / cpu_threads: see constants above.
    # - text_recognition_batch_size: batches recognition calls.
    ocr = PaddleOCR(
        use_doc_orientation_classify=False,
        use_doc_unwarping=False,
        use_textline_orientation=False,
        text_detection_model_name="PP-OCRv5_mobile_det",
        text_recognition_model_name="en_PP-OCRv5_mobile_rec",
        enable_mkldnn=ENABLE_MKLDNN,
        cpu_threads=CPU_THREADS,
        text_recognition_batch_size=16,
    )
    elapsed = time.perf_counter() - t0
    print(f"Model loaded in {elapsed:.2f}s (this only happens once per process, not per receipt).")

    # Warmup pass: PaddleOCR/paddlepaddle can do one-time graph optimization /
    # lazy compilation on the very first predict() call, separate from model
    # loading above. Eat that cost here, on a throwaway blank image, so it
    # doesn't get counted against your first real receipt's timing below.
    t0 = time.perf_counter()
    dummy = np.zeros((100, 100, 3), dtype=np.uint8)  # a 100x100 solid black image, content irrelevant
    ocr.predict(dummy, text_det_limit_side_len=TEXT_DET_LIMIT_SIDE_LEN)
    warmup_elapsed = time.perf_counter() - t0
    print(f"Warmup inference took {warmup_elapsed:.2f}s (one-time cost, absorbed here instead of on your first receipt).")

    return ocr


def init_timing_log():
    """Create the CSV log with a header row if it doesn't exist yet."""
    if not os.path.exists(TIMING_LOG):
        with open(TIMING_LOG, "w", encoding="utf-8") as f:
            f.write(TIMING_LOG_HEADER)
    # If the file already exists, do nothing — this only runs once, at
    # startup, so repeated runs keep appending to the same CSV.


def append_timing_log(row):
    # "a" = append mode: adds to the end of the file without erasing what's
    # already there. row is a list of values; join them with commas to make
    # one CSV line.
    with open(TIMING_LOG, "a", encoding="utf-8") as f:
        f.write(",".join(str(v) for v in row) + "\n")


def print_timing_summary(timings, image_path, line_count=None):
    """Print a clean per-stage breakdown plus percentage of total time."""
    total = timings["total_s"]  
    print(f"\n--- timing for {image_path} ---")
    # Fixed display order for the stages, independent of dict insertion order.
    stage_order = ["load_s", "enhance_s", "resize_s", "ocr_s", "parse_s", "file_io_s"]
    stage_labels = {
        "load_s": "image load (cv2.imread)",
        "enhance_s": "image enhancement (crop/flatten/contrast)",
        "resize_s": "resize (if applied)",
        "ocr_s": "OCR inference (ocr.predict)",
        "parse_s": "receipt field parsing",
        "file_io_s": "writing .txt/.json output",
    }
    for key in stage_order:
        val = timings[key]
        # Guard against divide-by-zero if total somehow came out as 0.
        pct = (val / total * 100) if total > 0 else 0
        # <44 / >9.6f: fixed-width formatting so all the rows line up in
        # a neat column when printed.
        print(f"  {stage_labels[key]:<44} {val:>9.6f}s  ({pct:5.1f}%)")
    print(f"  {'TOTAL':<44} {total:>9.6f}s")
    if line_count:
        # ms_per_line is computed again here (also computed separately in
        # run_ocr for the inline progress print) purely for this summary.
        ms_per_line = (timings["ocr_s"] / line_count) * 1000
        print(f"  ({line_count} lines detected, {ms_per_line:.1f} ms/line)")
    baseline = timings.get("baseline_s")  # .get(): tolerate a timings dict that doesn't have this key
    if baseline is not None:
        print(f"  machine baseline: {baseline:.3f}s (fixed CPU benchmark — if this rises, the machine is slower, not the code)")
    print(f"--- end timing ---\n")


def run_ocr(ocr, image_path, raw_dir, parsed_dir, enhanced_dir):
    # Machine baseline runs BEFORE the timed pipeline starts, so it doesn't
    # inflate total_s. It's logged alongside this run for comparison.
    baseline_s = machine_baseline()

    run_start = time.perf_counter()
    # One dict to accumulate every stage's elapsed time; each stage below
    # fills in its own key as it finishes.
    timings = {
        "load_s": 0.0, "enhance_s": 0.0, "resize_s": 0.0, "ocr_s": 0.0,
        "parse_s": 0.0, "file_io_s": 0.0, "baseline_s": baseline_s,
    }

    # ---- Stage 1: load the image from disk ----
    t0 = time.perf_counter()
    image = cv2.imread(image_path)
    timings["load_s"] = time.perf_counter() - t0

    if image is None:
        # cv2.imread returns None (rather than raising) on a bad/missing
        # file, so this check is required — otherwise the next line
        # (image.shape) would crash with a confusing error.
        print(f"Error: couldn't read image at {image_path}")
        return

    h, w = image.shape[:2]       # image.shape is (height, width, channels); we only need the first two
    orig_h, orig_w = h, w        # keep the ORIGINAL dimensions for the timing log, since h/w get
                                  # overwritten below once enhancement/resize change the image size
    print(f"Image dimensions: {orig_w}x{orig_h} ({orig_w * orig_h:,} pixels)")

    # ---- Stages 2-4: enhance (auto-crop) -> resize -> OCR ----
    # ocr_best_of() times each stage into `timings`. If the auto-crop leaves
    # too few text lines (i.e. it clipped the receipt), it re-runs on the
    # uncropped frame and keeps whichever read more text.
    original_photo = image
    result, image, crop_mode, n_found = ocr_best_of(ocr, image, timings)
    h, w = image.shape[:2]
    print(f"OCR image: {w}x{h} ({crop_mode}, {n_found} text lines)")
    if ENABLE_IMAGE_ENHANCEMENT and SAVE_ENHANCED_IMAGE:
        base_name = os.path.splitext(os.path.basename(image_path))[0]  # filename without extension
        enhanced_path = os.path.join(enhanced_dir, base_name + "_enhanced.png")
        cv2.imwrite(enhanced_path, image)
        print(f"Image fed to OCR saved to {enhanced_path}")
        if SAVE_CROP_DEBUG:
            debug_path = os.path.join(enhanced_dir, base_name + "_cropbox.jpg")
            save_crop_debug(original_photo, debug_path)
            print(f"Crop debug picture saved to {debug_path}")

    print(f"\n--- OCR results for {image_path} ---")
    if not result:
        # predict() can come back empty if nothing was detected at all.
        print("(no text detected)")
        timings["total_s"] = time.perf_counter() - run_start
        print_timing_summary(timings, image_path)
        return

    # PaddleOCR's result is a list (usually one entry per input image; here
    # always length 1 since we pass a single image). Each entry behaves
    # like a dict with parallel lists: rec_texts[i] is the i-th recognized
    # text, rec_scores[i] is that same line's confidence (0-1).
    lines = []
    line_confidences = []
    for res in result:
        texts = res.get("rec_texts", [])
        scores = res.get("rec_scores", [])
        for text, confidence in zip(texts, scores):  # zip pairs up text[i] with scores[i]
            lines.append(text)
            line_confidences.append(float(confidence))
            print(f"{text}  (confidence: {confidence:.2f})")

    # Line count vs OCR time — tells you whether cost scales with how much
    # text is on the receipt (many short lines -> recognition-bound) or is
    # mostly fixed overhead (detection pass, model dispatch) independent of
    # line count. If ms/line stays roughly constant across receipts of
    # different lengths, batching is doing its job and further gains have to
    # come from detection-side settings, not recognition batch size.
    if lines:
        ms_per_line = (timings["ocr_s"] / len(lines)) * 1000
        print(f"Line count: {len(lines)} lines  |  {ms_per_line:.1f} ms/line  |  ocr_s: {timings['ocr_s']:.3f}s  |  baseline: {baseline_s:.3f}s")

    if not lines:
        # Different from "result is falsy" above: here predict() DID return
        # something, but it contained zero recognized text lines.
        print("(no text detected)")
        timings["total_s"] = time.perf_counter() - run_start
        print_timing_summary(timings, image_path)
        return

    # Flatten every res's rec_scores into one list (in practice there's
    # only one res, so this is equivalent to line_confidences above, but
    # computed independently here for the confidence-warning check).
    all_scores = [s for res in result for s in res.get("rec_scores", [])]
    low_conf_count = sum(1 for s in all_scores if s < 0.85)
    # Warn if EITHER the single worst line is quite bad (<0.70) OR a large
    # chunk (>30%) of all lines are mediocre (<0.85) — either case suggests
    # the photo itself (lighting/angle/focus) is the problem, not just one
    # unlucky character.
    if all_scores and (min(all_scores) < 0.70 or low_conf_count / len(all_scores) > 0.3):
        print("Low confidence on some text — consider rescanning (better lighting/angle/focus).")

    base_name = os.path.splitext(os.path.basename(image_path))[0]  # e.g. "images/image1.jpg" -> "image1"

    # ---- Write the raw extracted text to a .txt file ----
    t0 = time.perf_counter()
    full_text = "\n".join(lines)
    txt_path = os.path.join(raw_dir, base_name + ".txt")
    with open(txt_path, "w", encoding="utf-8") as f:
        f.write(full_text)
    timings["file_io_s"] += time.perf_counter() - t0  # += because file_io_s also accumulates the
                                                        # json-write time below, into the same total
    print(f"Extracted text saved to {txt_path}")

    # ---- Parse the raw lines into structured receipt fields ----
    t0 = time.perf_counter()
    #receipt_fields = parse_receipt(lines, line_confidences)
    receipt_fields = parse_receipt(result)

    timings["parse_s"] = time.perf_counter() - t0

    print("Parsed receipt fields:")
    print(json.dumps(receipt_fields, indent=2, ensure_ascii=False))
    # ensure_ascii=False: print accented characters (é, à, etc.) as
    # themselves instead of escaped \uXXXX sequences.

    # Pull out the reconciliation sub-block (if present) to print a
    # human-readable "here's what got summed" breakdown.
    reconciliation = receipt_fields.get("reconciliation", {})
    line_items = reconciliation.get("line_items", [])
    if line_items:
        print("Line items included in sum:")
        for item in line_items:
            print(f"  {item['line']} -> {item['amount']:.2f}")
        print(f"Line items sum: {reconciliation['line_items_sum']:.2f}")

    # ---- Write the parsed fields to a .json file ----
    t0 = time.perf_counter()
    json_path = os.path.join(parsed_dir, base_name + ".json")
    with open(json_path, "w", encoding="utf-8") as f:
        json.dump(receipt_fields, f, indent=2, ensure_ascii=False)
    timings["file_io_s"] += time.perf_counter() - t0  # second accumulation into file_io_s (see above)
    print(f"Receipt fields saved to {json_path}")
    print("--- end OCR results ---\n")

    # ---- Final timing tally + log ----
    timings["total_s"] = time.perf_counter() - run_start
    print_timing_summary(timings, image_path, line_count=len(lines))

    ms_per_line = (timings["ocr_s"] / len(lines)) * 1000 if lines else 0
    # Order of values here MUST match TIMING_LOG_HEADER's column order.
    append_timing_log([
        time.strftime("%Y-%m-%d %H:%M:%S"),
        image_path,
        orig_w,
        orig_h,
        len(lines),
        f"{timings['load_s']:.4f}",
        f"{timings['enhance_s']:.4f}",
        f"{timings['resize_s']:.4f}",
        f"{timings['ocr_s']:.4f}",
        f"{ms_per_line:.2f}",
        f"{timings['parse_s']:.4f}",
        f"{timings['file_io_s']:.4f}",
        f"{timings['total_s']:.4f}",
        f"{baseline_s:.4f}",
    ])


def run_camera_mode(ocr):
    raw_dir, parsed_dir, enhanced_dir = ensure_output_dirs(CAPTURES_DIR)

    cap = cv2.VideoCapture(CAMERA_INDEX)  # opens a connection to the webcam
    if not cap.isOpened():
        print(f"Error: could not open camera index {CAMERA_INDEX}")
        sys.exit(1)  # non-zero exit code signals an error to the shell/caller

    print("Camera opened. Press '+' to capture and OCR a photo, 'q' or ESC to quit.")

    window_name = "Camera - press '+' to capture, 'q' to quit"

    try:
        while True:  # the live preview loop — runs until '+' capture or 'q'/ESC quit
            ret, frame = cap.read()  # grab one frame; ret is False if the read failed
            if not ret:
                print("Error: failed to grab frame from camera")
                break

            cv2.imshow(window_name, frame)         # show the live preview window
            key = cv2.waitKey(1) & 0xFF             # wait 1ms for a keypress (also lets the window
                                                     # redraw); & 0xFF masks to the key's low byte,
                                                     # which is what ord()-based comparisons expect

            if key in QUIT_KEYS:
                print("Quitting.")
                break

            if key in CAPTURE_KEYS:
                timestamp = time.strftime("%Y%m%d-%H%M%S")  # unique-ish filename per capture
                image_path = os.path.join(CAPTURES_DIR, f"capture_{timestamp}.png")
                cv2.imwrite(image_path, frame)  # save the full-resolution frame as-is
                print(f"Photo captured: {image_path}")
                run_ocr(ocr, image_path, raw_dir, parsed_dir, enhanced_dir)
                # loop continues after this — camera stays open for another capture

    finally:
        # Always release the camera and close windows, even if something
        # above raised an exception or broke out unexpectedly.
        cap.release()
        cv2.destroyAllWindows()


def run_file_mode(ocr):
    raw_dir, parsed_dir, enhanced_dir = ensure_output_dirs(IMAGES_DIR)

    while True:  # keep asking for files until the user says they're done
        name = input(
            f"Enter the image filename inside '{IMAGES_DIR}/' — extension optional "
            f"(e.g. 'receipt1' or 'receipt1.jpg'), or a full/relative path: "
        ).strip()

        if not name:
            print("Please enter a filename.")
            continue  # go back to the top of the while loop, ask again

        image_path = resolve_image_path(name, IMAGES_DIR)

        if image_path is None:
            print(
                f"Couldn't find '{name}' in '{IMAGES_DIR}/' (tried extensions "
                f"{', '.join(IMAGE_EXTENSIONS)}) or as a direct path. Try again."
            )
            continue

        run_ocr(ocr, image_path, raw_dir, parsed_dir, enhanced_dir)

        again = input("Parse another file? (y/n): ").strip().lower()
        if again != "y":
            break  # anything other than exactly "y" ends the loop


def run_batch_mode(ocr):
    """
    Runs OCR + parsing on image1 .. image15 (looked up in IMAGES_DIR, any
    extension in IMAGE_EXTENSIONS) in a single run, using run_ocr() as-is
    (so the normal per-image .txt/.json files are still written too).

    Every run is APPENDED to two debug files, never overwritten:
      - BATCH_RAW_FILE    (images/raw/batch_raw.txt): the extracted text of
                          each image, under a header with run time + image name
      - BATCH_PARSED_FILE (images/parsed/batch_parsed.json): a JSON list with
                          one entry per run, each holding every image's
                          parsed result (plus images not found / not read)
    """
    raw_dir, parsed_dir, enhanced_dir = ensure_output_dirs(IMAGES_DIR)

    run_stamp = time.strftime("%Y-%m-%d %H:%M:%S")
    batch_start = time.perf_counter()
    # This dict becomes one entry in the BATCH_PARSED_FILE history list.
    # "images" maps image name -> its parsed JSON; "not_found" lists names
    # that didn't resolve to a file at all; "no_output" lists images that
    # were found/read but produced no extracted text (e.g. blank/unreadable).
    run_entry = {"run_at": run_stamp, "images": {}, "not_found": [], "no_output": []}

    # Open the raw-text log once in append mode and write everything for
    # this whole batch run through it, so it stays open across all 15 images
    # rather than being reopened per image.
    with open(BATCH_RAW_FILE, "a", encoding="utf-8") as raw_out:
        # A clear visual separator + header so each batch run is easy to
        # find when scrolling through the accumulated file later.
        raw_out.write(f"\n{'=' * 70}\nBATCH RUN {run_stamp} "
                      f"({BATCH_IMAGE_PREFIX}{BATCH_FIRST}..{BATCH_IMAGE_PREFIX}{BATCH_LAST})\n"
                      f"{'=' * 70}\n")

        for i in range(BATCH_FIRST, BATCH_LAST + 1):  # +1 because range()'s upper bound is exclusive
            name = f"{BATCH_IMAGE_PREFIX}{i}"  # "image1", "image2", ... "image15"
            image_path = resolve_image_path(name, IMAGES_DIR)

            if image_path is None:
                print(f"[batch] {name}: not found in '{IMAGES_DIR}/'")
                run_entry["not_found"].append(name)
                raw_out.write(f"\n--- {name}: NOT FOUND ---\n")
                continue  # skip to the next image number

            base_name = os.path.splitext(os.path.basename(image_path))[0]
            txt_path = os.path.join(raw_dir, base_name + ".txt")
            json_path = os.path.join(parsed_dir, base_name + ".json")

            # Remove outputs from earlier runs so that "file exists after
            # run_ocr" really means "this run produced it" — without this,
            # a leftover .txt/.json from a PREVIOUS batch run (if this run's
            # OCR somehow produced nothing) would be mistaken for fresh output.
            for stale in (txt_path, json_path):
                if os.path.exists(stale):
                    os.remove(stale)

            print(f"[batch] {name}: reading {image_path}")
            run_ocr(ocr, image_path, raw_dir, parsed_dir, enhanced_dir)
            # run_ocr() already writes txt_path/json_path itself (same as
            # file mode) — batch mode doesn't duplicate that work, it just
            # reads those same files back afterward to also fold them into
            # the combined batch log below.

            raw_out.write(f"\n--- {name} ({image_path}) ---\n")
            if os.path.exists(txt_path):
                # Read back the .txt run_ocr just wrote, and copy it into
                # the combined batch log too.
                with open(txt_path, "r", encoding="utf-8") as f:
                    raw_out.write(f.read() + "\n")
            else:
                # run_ocr can return early (bad image, zero lines detected)
                # without ever writing txt_path — note that explicitly.
                raw_out.write("(no text extracted)\n")
                run_entry["no_output"].append(name)

            if os.path.exists(json_path):
                with open(json_path, "r", encoding="utf-8") as f:
                    run_entry["images"][base_name] = json.load(f)
            raw_out.flush()  # push to disk immediately, so if the script crashes partway
                              # through the batch, everything written so far is still saved

    run_entry["elapsed_s"] = round(time.perf_counter() - batch_start, 2)

    # ---- Append this run to the JSON history list (read existing, add, write back) ----
    history = []
    if os.path.exists(BATCH_PARSED_FILE):
        try:
            with open(BATCH_PARSED_FILE, "r", encoding="utf-8") as f:
                history = json.load(f)
            if not isinstance(history, list):
                # Defensive: if some earlier version of this file held a
                # single dict instead of a list, wrap it so appending still
                # works instead of crashing.
                history = [history]
        except (json.JSONDecodeError, OSError):
            # File exists but is empty/corrupted/unreadable — rather than
            # crash, just start a fresh history (losing only that broken file).
            history = []
    history.append(run_entry)
    with open(BATCH_PARSED_FILE, "w", encoding="utf-8") as f:
        # Note: "w" (overwrite) here is correct and NOT a contradiction of
        # "never overwritten" above — we're rewriting the whole file with
        # the OLD history PLUS the new entry, which is how you append to a
        # JSON array (you can't just add text to the end of a .json file
        # the way you can with a .txt log, since the file has to stay valid
        # JSON as a whole).
        json.dump(history, f, indent=2, ensure_ascii=False)

    print(f"\n[batch] done in {run_entry['elapsed_s']}s: "
          f"{len(run_entry['images'])} parsed, "
          f"{len(run_entry['not_found'])} not found, "
          f"{len(run_entry['no_output'])} with no text")
    print(f"[batch] raw text appended to    {BATCH_RAW_FILE}")
    print(f"[batch] parsed json appended to {BATCH_PARSED_FILE}")


def main():
    init_timing_log()
    ocr = init_ocr()  # loads the model once here, reused for every image in whichever mode runs

    startup_baseline = machine_baseline()
    print(f"Machine baseline at startup: {startup_baseline:.3f}s (compare against per-run baselines in {TIMING_LOG})")

    mode = input("Use camera or an existing file? (cam/file/batch): ").strip().lower()

    # Each mode accepts a couple of natural-language aliases, not just the
    # exact word, so a typo like "camera" or a shorthand like "c" still works.
    if mode in ("cam", "camera", "c"):
        run_camera_mode(ocr)
    elif mode in ("file", "directory", "dir", "f", "d"):
        run_file_mode(ocr)
    elif mode in ("batch", "b"):
        run_batch_mode(ocr)
    else:
        print("Didn't recognize that — please answer 'cam', 'file' or 'batch'.")
        sys.exit(1)


if __name__ == "__main__":
    # Only run main() if this file is executed directly (python capture_ocr.py),
    # not if it's imported as a module from somewhere else.
    main()