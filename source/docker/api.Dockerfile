# reçu × BeeSpace integration API.
# Build from the source/ folder:  docker build -f docker/api.Dockerfile -t recu-beespace-api:1.0 .
FROM node:22-alpine

ENV NODE_ENV=production \
    MUNISYS_HOST=0.0.0.0 \
    MUNISYS_PORT=4100 \
    MUNISYS_STORAGE_DIR=/data/receipts

WORKDIR /app/munisys
COPY munisys/package.json munisys/package-lock.json ./
RUN npm ci --omit=dev --no-fund --no-audit && npm cache clean --force
COPY munisys/src ./src
COPY munisys/keys.mjs ./
# the BeeSpace CSV format
COPY backend/src/export/beespace.js /app/backend/src/export/beespace.js

RUN mkdir -p /data/receipts && chown -R node:node /data
USER node
EXPOSE 4100
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
  CMD node -e "fetch('http://127.0.0.1:4100/beespace/v1/health').then(r=>process.exit(r.status<500?0:1),()=>process.exit(1))"
CMD ["node", "src/server.js"]
