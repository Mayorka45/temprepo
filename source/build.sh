#!/usr/bin/env bash
# Builds the reçu × BeeSpace images from this source folder (needs Docker and internet for the build).
#   bash build.sh             build recu-beespace-api:1.0 and recu-beespace-ocr:1.0
#   bash build.sh --package   + write ../1-install/recu-beespace-images.tar (with postgres:16-alpine),
#                               the file install.sh / install-windows.ps1 load
set -euo pipefail
cd "$(dirname "$0")"
VERSION=1.0

docker build -f docker/api.Dockerfile -t "recu-beespace-api:$VERSION" .
docker build -f docker/ocr.Dockerfile -t "recu-beespace-ocr:$VERSION" .
docker images --format "{{.Repository}}:{{.Tag}}  {{.Size}}" --filter "reference=recu-beespace-*"

if [ "${1:-}" = "--package" ]; then
  docker pull postgres:16-alpine
  docker save -o ../1-install/recu-beespace-images.tar "recu-beespace-api:$VERSION" "recu-beespace-ocr:$VERSION" postgres:16-alpine
  echo "Written: ../1-install/recu-beespace-images.tar  ->  now run the installer in ../1-install"
fi
