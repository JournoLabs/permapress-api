FROM docker.io/node:22-bookworm-slim AS install

WORKDIR /app

# Native optional deps (e.g. bufferutil via ws/thirdweb) need node-gyp tooling.
RUN apt-get update \
  && apt-get install --no-install-recommends -y python3 make g++ \
  && rm -rf /var/lib/apt/lists/*

COPY services/feed-publish/package.json services/feed-publish/package-lock.json ./
# Local Seed SDK tarballs from `just seed-sdk-link`; empty unless linked.
COPY services/feed-publish/vendor ./vendor
COPY services/feed-publish/seedSchema.json ./seedSchema.json
RUN --mount=type=cache,target=/root/.npm npm ci --omit=dev

# The compilers above stay out of the image that runs.
FROM docker.io/node:22-bookworm-slim

WORKDIR /app

COPY --from=install /app ./
COPY services/feed-publish/src ./src

ENV FEED_PUBLISH_HOST=0.0.0.0 \
    FEED_PUBLISH_PORT=1987 \
    NODE_ENV=development

EXPOSE 1987

CMD ["node", "src/index.js"]
