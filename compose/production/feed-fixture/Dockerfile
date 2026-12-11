FROM docker.io/node:22-bookworm-slim

WORKDIR /app

COPY services/feed-fixture/package.json ./
COPY services/feed-fixture/src ./src

ENV FEED_FIXTURE_HOST=0.0.0.0 \
    FEED_FIXTURE_PORT=1988 \
    FEED_FIXTURE_BASE_URL=https://fixtures.permapress.xyz \
    FEED_FIXTURE_STATE=/var/lib/feed-fixture/state.json \
    FEED_FIXTURE_AUTOCREATE=false \
    NODE_ENV=production

EXPOSE 1988

CMD ["node", "src/index.js"]
