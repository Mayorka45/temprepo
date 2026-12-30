# reçu OCR service for the BeeSpace integration (ONNX OCR -> receipt parser -> category classifier).
# Build from the source/ folder:  docker build -f docker/ocr.Dockerfile -t recu-beespace-ocr:1.0 .
# The OCR models are in models/rapidocr/. The MiniLM category model (470 MB, too big for git) is downloaded
# once DURING THE BUILD (needs internet). The running container
# needs no internet access.
FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    HF_HOME=/opt/models/hf \
    RECU_ROOT=/app \
    OCR_HOST=0.0.0.0 \
    OCR_PORT=8000

RUN apt-get update && apt-get install -y --no-install-recommends libgomp1 libglib2.0-0 \
    && rm -rf /var/lib/apt/lists/*

# PyTorch CPU build only (the default Linux build adds ~2 GB of NVIDIA libraries that are never used here)
RUN pip install torch==2.14.1 --index-url https://download.pytorch.org/whl/cpu
RUN pip install numpy==2.3.5 scipy==1.17.1 scikit-learn==1.9.1 onnxruntime==1.32.0 \
        opencv-python-headless==4.10.0.84 omegaconf==2.4.0 sentence-transformers==6.2.0 \
        pyclipper shapely six PyYAML Pillow tqdm requests colorlog \
    && pip install --no-deps rapidocr==3.10.1

# the OCR models (PP-OCRv5 mobile det + en rec + cls, ONNX)
COPY models/rapidocr/ /usr/local/lib/python3.11/site-packages/rapidocr/models/
# the multilingual MiniLM embedding model, downloaded the same way the service loads it (so it is found offline)
RUN python -c "from sentence_transformers import SentenceTransformer; SentenceTransformer('paraphrase-multilingual-MiniLM-L12-v2')" \
    && rm -rf /opt/models/hf/xet
ENV HF_HUB_OFFLINE=1 TRANSFORMERS_OFFLINE=1

WORKDIR /app
COPY capture_ocr.py ocr_engine.py receipt_geometry.py receipt_vocab.py receipt_classifier.py ./
COPY munisys/ocr_service.py ./munisys/

# check at build time that everything loads offline (fails the build otherwise)
RUN python -c "import sys; sys.path.insert(0, '/app'); \
from ocr_engine import OnnxEngine; OnnxEngine(); \
from receipt_classifier import ReceiptClassifier; c = ReceiptClassifier(memory_path=None); c.classify('warm up', [{'line': 'cafe'}]); \
assert c._embedder is not None, 'embedding model not loaded'; print('models OK')"

RUN useradd --system --uid 10001 --no-create-home recu && chown -R recu /app /opt/models
USER recu
EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=5s --start-period=90s --retries=3 \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/health', timeout=4)" || exit 1
CMD ["python", "munisys/ocr_service.py"]
