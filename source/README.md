# Source: build the images yourself

Only what the two Docker images need. Use it instead of downloading `recu-beespace-images.tar`.

| Path | Goes into |
|---|---|
| `munisys/` (`src/`, `keys.mjs`, `package*.json`), `backend/src/export/beespace.js` | `recu-beespace-api` (Node 22 API) |
| `*.py`, `munisys/ocr_service.py`, `models/rapidocr/` | `recu-beespace-ocr` (RapidOCR / ONNX + receipt parser + classifier) |
| `docker/` | the two Dockerfiles |

**Build** (Docker 24+, internet during the build: Python/Node packages and the MiniLM model, about 2.5 GB to download):

```bash
bash build.sh             # the two images
bash build.sh --package   # + ../1-install/recu-beespace-images.tar, then install as usual from ../1-install
```

On a server that builds the images itself, `build.sh` (without `--package`) followed by
`docker compose up -d` in `1-install/` also works, but the install scripts expect the `.tar`: use `--package`.
