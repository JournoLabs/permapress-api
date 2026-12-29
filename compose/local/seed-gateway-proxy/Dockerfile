FROM docker.io/node:22-bookworm-slim

WORKDIR /app

# Holepunch native addons may need build tools on first install.
RUN apt-get update \
  && apt-get install --no-install-recommends -y python3 make g++ \
  && rm -rf /var/lib/apt/lists/*

COPY services/seed-gateway-proxy/package.json services/seed-gateway-proxy/package-lock.json ./
# Local Seed SDK tarballs from `just seed-sdk-link`; empty unless linked.
COPY services/seed-gateway-proxy/vendor ./vendor
RUN npm ci --omit=dev

COPY services/seed-gateway-proxy/src ./src

ENV SEED_GATEWAY_PROXY_HOST=0.0.0.0 \
    SEED_GATEWAY_PROXY_PORT=1985 \
    SEED_GATEWAY_STORE_PATH=/var/lib/seed-gateway \
    NODE_ENV=development

RUN mkdir -p /var/lib/seed-gateway

EXPOSE 1985

CMD ["node", "src/index.js"]
