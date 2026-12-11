FROM docker.io/node:22-bookworm-slim

WORKDIR /app

COPY services/feed-ingest/package.json services/feed-ingest/package-lock.json ./
# Local Seed SDK tarballs from `just seed-sdk-link`; empty unless linked.
COPY services/feed-ingest/vendor ./vendor
RUN npm ci --omit=dev

COPY services/feed-ingest/src ./src

ENV FEED_INGEST_HOST=0.0.0.0 \
    FEED_INGEST_PORT=1986 \
    NODE_ENV=development

EXPOSE 1986

CMD ["node", "src/index.js"]
