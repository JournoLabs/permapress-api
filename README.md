# permapress-api

Django API for [PermaPress](https://permapress.xyz): Stripe billing, premium entitlements, and
server-side work the local-first client cannot do alone.

The website, authoring SPA, and desktop app live in the sibling repo
[`../permapress`](../permapress). That client keeps drafts and publish runs local (wallet + Seed /
Arweave / EAS). This repo owns accounts that need a durable server, webhooks, polling, and email.

The [documentation](https://permapress.xyz/docs) covers
[running the API](https://permapress.xyz/docs/contribute/run-the-api) from a clone, its settings and its
endpoints.

## What this server is for

| Owns | Does not own |
| --- | --- |
| Stripe Checkout / Customer Portal / webhooks | Local drafts or the in-app editor |
| Premium entitlement for a wallet (and later a publication) | Sealing a post the author already published from the SPA |
| RSS feed maps → poll → applyMapping → session-key seal | Public page rendering (the Reader, `apps/reader`, in the client) |
| Long-running jobs (Celery): feed poll, ingest, newsletter send later | Mixed-content HTTP from the HTTPS SPA — serve TLS locally too |
| Seed gateway Hyper Path B proxy (`/api/seed-gateway`) for the hosted SPA | Operator Hyper tunnel serve / desktop Path A sidecar |
| Internal `feed-ingest` + `feed-publish` sidecars | Traefik-public exposure of those sidecars |

Product direction for premium is **RSS → Seed**, not a composing editor. See client decision
[`0089`](../permapress/docs/imprint/decisions/0089-compose-elsewhere-rss-is-premium.md) and
[`schema-gaps.md`](../permapress/docs/imprint/schema-gaps.md) (feed map + publication claim store).

A thin Bun prototype already implements wallet SIWE → JWT billing in
`../permapress/apps/billing-api` (kept as temporary reference). Production billing is
this Django app on **`api.permapress.xyz`**. The SPA calls same-origin `/api/auth/*` and
`/api/billing/*` on the app host; Vercel forwards to Django.

## Stack

- **Python 3.14** + **uv**, **Django 6**, **DRF** + **drf-spectacular**
- **Postgres**, **Redis**, **Celery** (+ beat, Flower)
- **django-allauth** (installed for auth backend compatibility; public account pages are not mounted — staff use Django admin login)
- **Docker Compose** + **just** for local orchestration
- **Traefik** (Docker labels): TLS + subdomain routing; staff ForwardAuth for Flower / dashboard
- Production: Traefik + Let’s Encrypt, Gunicorn/Uvicorn, Mailgun (Anymail), Sentry

Scaffolded from [cookiecutter-django](https://github.com/cookiecutter/cookiecutter-django/); the
domain apps above the `users` starter are still greenfield.

## Local development

Requires Docker and [just](https://github.com/casey/just).

```bash
mkdir -p .envs/.local
cp compose/local/django.env.example .envs/.local/.django
cp compose/local/postgres.env.example .envs/.local/.postgres
sudo ./add_local_hosts.sh   # local.api / local.flower / local.traefik → 127.0.0.1
# HTTPS: install mkcert once (brew install mkcert nss && mkcert -install)
just build
just up                     # mkcert → .local-ssl/; Traefik :80/:443 → django, flower, seed-gateway-proxy,
                            # plus stripe listen (billing) and the RSS feed fixture
just up --no-billing --no-fixtures  # flags compose: also --local-gateway, --twin (see justfile)
just logs django
just logs stripe-listen
just manage createsuperuser # staff user gates Flower + Traefik dashboard
just pytest
just down
```

Django runs the migrations when it starts, so `just manage migrate` is for a migration you add while
it is up. Don't run it straight after `just up`: two migrations of an empty database at once fail.

The files in `.envs/` are gitignored. The examples hold everything the stack needs to start.

### Local email (Mailgun)

By default Django prints mail to the console. To send real messages (e.g. beta invites),
add to `.envs/.local/.django` and restart Django:

```bash
MAILGUN_API_KEY=key-…
MAILGUN_DOMAIN=mg.permapress.xyz
# optional:
# DJANGO_DEFAULT_FROM_EMAIL=PermaPress <noreply@mg.permapress.xyz>
# MAILGUN_API_URL=https://api.mailgun.net/v3   # EU: https://api.eu.mailgun.net/v3
```

When `MAILGUN_API_KEY` is set, local uses Anymail’s Mailgun backend (same as production).

Without Docker, use `uv run` against your own Postgres/Redis (see `pyproject.toml` / Celery notes
below). Prefer Compose for a full worker stack.

### Local Stripe webhooks

`just up` starts a Compose `billing` profile sidecar (`stripe-listen`) that:

1. Runs `stripe listen` forwarding to `http://django:8000/api/webhooks/stripe`
2. Writes the ephemeral `whsec_…` to a shared volume
3. Django reads that file at request time (no paste into `.envs`, no Django restart)

Requires a Stripe key that can open a CLI listen session:

- Prefer `STRIPE_CLI_API_KEY` in `.envs/.local/.django` (e.g. `sk_test_…`, or an `rk_test_…`
  with **Debugging Tools Write** / `stripecli_session_write` enabled), **or**
- Reuse `STRIPE_API_KEY` if that key already has those permissions.

`just up --no-billing` runs the API without live Stripe webhook forwarding (and stops the sidecar).
Checkout return + billing status pull still work.

Restricted keys used only for Checkout/API often lack `stripecli_session_write`; without it the
sidecar soft-fails (`just logs stripe-listen` will show a 403) and webhooks will not arrive.

Events forwarded, and the only ones handled:

- `checkout.session.completed`: a subscription syncs Premium; a handle payment claims the handle or
  refunds it
- `customer.subscription.updated`, `customer.subscription.deleted`: Premium's status
- `charge.refunded` (full refunds only) and `charge.dispute.closed` (lost only): retire the handle
  the payment bought

`stripe trigger payment_intent.succeeded` will **not** change the billing UI — that event is not
listened for or handled. Prefer a real Checkout, or
`stripe trigger checkout.session.completed` / `customer.subscription.updated` once listen is up.

Local `STRIPE_WEBHOOK_SECRET` in `.envs` is optional while the sidecar runs. Production still
uses a stable Dashboard endpoint secret in env — this path is local-only.

**SPA handoff:** once this flow is verified, remove `startStripeListen` from
`../permapress/scripts/dev-web.mjs` (`bun run dev:web:billing`). Run `just up --no-billing` when
using SPA listen: two listeners mean two signing secrets.

### Local Traefik hosts

HTTPS uses [mkcert](https://github.com/FiloSottile/mkcert) certs in `.local-ssl/` (same idea as
`../permapress`). `just up` runs `scripts/ensure_local_ssl.sh` first
(regenerates if a required SAN is missing). Manual reset: `rm -rf .local-ssl`.

| Service | Local URL | Auth |
| --- | --- | --- |
| Django API | `https://api.local.permapress.xyz` (HTTP also on `:80`) | Public API; admin at `/admin/` |
| Seed gateway Path B | `https://api.local.permapress.xyz/api/seed-gateway/*` | CORS allowlist (`SEED_GATEWAY_CORS_ORIGINS`) |
| Flower | `https://flower.local.permapress.xyz` | Django **staff** session (ForwardAuth) |
| Traefik dashboard | `https://traefik.local.permapress.xyz/dashboard/` | Django **staff** session (ForwardAuth) |

Login at `https://api.local.permapress.xyz/admin/` (staff). Session cookies use domain
`.permapress.xyz` so Flower and the Traefik UI see the same session. Wallet SIWE JWT does **not**
unlock Flower/dashboard.

Smoke-test the gateway proxy after `just up`:

```bash
curl -sS https://api.local.permapress.xyz/api/seed-gateway/info
docker compose --profile gateway exec seed-gateway-proxy node -e "fetch('http://127.0.0.1:1985/health').then(r=>r.text()).then(console.log)"
```

Path B reaches the shared seed-protocol-server operator with `SEED_GATEWAY_HYPER_KEY` from
`.envs/.local/.django`, the same key as production. Docker Desktop drops the HyperDHT holepunch to
that operator from inside any container (`HOLEPUNCH_ABORTED`, host networking included), while the
same key connects from macOS in under a second. So on macOS `just up` starts a bridge in the
background, the same proxy dialling from the Mac on `127.0.0.1:1986`, and points the container at
it (`SEED_GATEWAY_LOCAL_UPSTREAM=http://host.docker.internal:1986/api/seed-gateway`). Elsewhere the
container dials the operator itself. Feed-publish uploads go through Path B too.

The operator serves an upload only until it settles, and the SPA asks Path B first for every body.
So when the operator answers `GET /raw/{id}` with 404, the proxy reads the same path from
`SEED_GATEWAY_PUBLIC_RAW_BASE` (default `https://arweave.net`, `off` to stop) and answers with that,
marked `X-Seed-Gateway-Fallback`. If that read fails too, the client gets the operator's 404.

Without a key Path B is off: `just up` says so and starts neither the bridge nor
`seed-gateway-proxy`.

The bridge restarts on every `just up`, so a changed key takes effect, and stops with `just down`.
It installs its own macOS `node_modules` on first run and keeps its pid and log in
`.gateway-bridge/`. `just gateway-bridge` shows its status; `just gateway-bridge logs` follows it.

| `just up` flag | Path B |
| --- | --- |
| *(none)* | Bridge on macOS, the container dialling HyperDHT elsewhere |
| `--hyper-key=Z32` | Bridge with this operator key instead of the env file's |
| `--gateway-port=N` | Bridge on port N |
| `--container-gateway` | No bridge: the container dials HyperDHT itself |
| `--local-gateway` | No bridge: forward to `../seed-protocol-server`'s operator on this Mac (`bun run dev:hyper`, tunnel entrypoint `:1980`), when working on the server itself |
| `--gateway-upstream=URL` | No bridge: forward to any other Path B upstream |

### Companion client

| Host | Production | Local |
| --- | --- | --- |
| Marketing / public records | `permapress.xyz` | `https://local.permapress.xyz:<port>` |
| Authoring SPA | `app.permapress.xyz` | `https://app.local.permapress.xyz:<port>` |
| This API | `api.permapress.xyz` | `https://api.local.permapress.xyz` (Vite proxies `/api/auth` + `/api/billing` + `/api/beta`) |
| Seed gateway Path B | `api.permapress.xyz/api/seed-gateway` | `https://api.local.permapress.xyz/api/seed-gateway` (absolute `VITE_SEED_GATEWAY_PROXY_BASE_URL`) |
| Flower | `flower.permapress.xyz` | `https://flower.local.permapress.xyz` |
| Traefik dashboard | `traefik.permapress.xyz` | `https://traefik.local.permapress.xyz/dashboard/` |

In the client repo `.env`, set:

```bash
PERMAPRESS_API_ORIGIN=https://api.local.permapress.xyz
VITE_SEED_GATEWAY_TRANSPORT=hybrid
VITE_SEED_GATEWAY_PROXY_BASE_URL=https://api.local.permapress.xyz/api/seed-gateway
```

The SPA calls same-origin `/api/auth/*`, `/api/billing/*`, and `/api/beta/*` on the app host;
Vercel Node routes forward to this service. Stripe webhooks hit Django directly at
`https://api.permapress.xyz/api/webhooks/stripe`.

Gateway Hyper Path B uses an **absolute** `VITE_SEED_GATEWAY_PROXY_BASE_URL` so the browser talks
to Traefik on this host (local and production), not a Vite rewrite or Vercel function.

Set billing env in `.envs/.local/.django` / `.envs/.production/.django`:
`THIRDWEB_CLIENT_ID`, `AUTH_DOMAIN` (SPA origin), `BILLING_JWT_SECRET`, `STRIPE_API_KEY`,
`STRIPE_PRICE_ID`, `BILLING_CORS_ORIGINS`. Production also needs `STRIPE_WEBHOOK_SECRET`
(Dashboard endpoint). Locally the `stripe-listen` sidecar (on in `just up`) beats pasting ephemeral `whsec_…` values.
`STRIPE_HANDLE_PRICE_ID` is the one-time Price of a handle (permapress 0303), bought in Checkout's
payment mode by any signed-in wallet. Unset or not a `price_` id, handles can't be bought and only Premium's included claim
is offered. The webhook endpoint needs the two `charge.*` events above as well as the three
subscription ones.

Also set for Path B: `SEED_GATEWAY_HYPER_KEY` (operator z32, server-only),
`SEED_GATEWAY_CORS_ORIGINS` (SPA origin(s), same idea as billing CORS) and `SEED_PUBLISH_API_KEY`.
The operator gives us that key from its `SEED_PUBLISH_API_KEYS` (the part after `permapress:`), and
the proxy sends it as `X-Seed-Publish-Authorization` on every upload, web and feed-publish alike.
Without it an operator with publish auth on answers uploads with 401. Staging and production each
need one in their `.django` env file, and a deploy stops before `compose up` without it
(`scripts/required-django-env`); local stacks whose operator runs `SEED_PUBLISH_AUTH=off` can
leave it unset. The desktop app uploads through its own sidecar, not this proxy.

Private beta invite unlock: set `BETA_JWT_SECRET` (dedicated HS256 secret for
`/api/beta/redeem` and `/api/beta/status`). Issue codes with
`just manage create_beta_invite --email=… --label=…` or Django admin. Codes are
8-character Crockford strings (also shown on the admin invite detail with a
Show/Hide control). When an invite is created (or first given an email), the
plaintext code is emailed using `AUTH_DOMAIN` for the `/?invite=` deep link.
`POST /api/beta/redeem` is per-IP rate limited (`BETA_REDEEM_THROTTLE_RATE`, default
`20/hour`).

Optional cookie / ForwardAuth envs: `SESSION_COOKIE_DOMAIN` (default `.permapress.xyz`),
`FORWARD_AUTH_DJANGO_HOST` (production default `api.permapress.xyz`).

The Bun prototype in `../permapress/apps/billing-api` remains as temporary reference.

## Common commands

```bash
just manage <args>                 # manage.py in the django container
just pytest [args]
just test-postgres                 # the tests that need Postgres's locks (stack must be up)
just emails                        # Maizzle preview → http://localhost:3000 (host Node 22.12+)
just emails-build                  # Compile Maizzle → Django templates (commit the output)

uv run pytest                      # host, on SQLite; needs no settings or containers
uv run coverage run -m pytest && uv run coverage html
uv run mypy permapress_api
```

### Email templates

Author HTML emails with Maizzle under `services/emails/` (`just emails` for live preview).
Compose them from the `Press*` components — `PressEmail`, `PressHeader`, `PressButton`,
`PressAvatar`, `PressFeatureImage` and friends — which carry the Imprint tokens from
`../permapress`. After editing `.vue` sources, run `just emails-build` and commit files under
`permapress_api/emails/templates/emails/`. Staff can review all templates (sample data) at
`{ADMIN_URL}email-templates/` after Django admin login (linked from the admin home as
**Email templates**); the **Component kit** entry there renders every component on one sheet.
See `services/emails/README.md`.

Celery (if not using Compose workers):

```bash
uv run celery -A config.celery_app worker -l info
uv run celery -A config.celery_app beat
```

Git hooks, once per clone: `git config core.hooksPath .githooks`. `pre-commit` runs
`.pre-commit-config.yaml` (Ruff, django-upgrade, djLint, …); `pre-push` refuses any update to
`main` that `scripts/promote` isn't making. Don't run `pre-commit install`: it refuses while
`core.hooksPath` is set, and the tracked hook replaces it.

## Layout

| Path | Role |
| --- | --- |
| `config/` | Settings, URLs, Celery, ASGI/WSGI |
| `permapress_api/users/` | Staff User model (no public account pages) |
| `permapress_api/billing/` | SIWE auth, Stripe checkout/portal/webhooks, entitlements |
| `permapress_api/emails/` | Built email templates + staff gallery |
| `permapress_api/ops_auth/` | Traefik ForwardAuth + admin login `next=` handling |
| `services/emails/` | Maizzle sources (`just emails` / `just emails-build`) |
| `services/seed-gateway-proxy/` | Node Path B Hyper gateway proxy for the hosted SPA |
| `compose/` | Dockerfiles and start scripts |
| `docs/` | Sphinx (cookiecutter leftover) |
| `AGENTS.md` | Guidance for coding agents |

New domain code belongs under `permapress_api/<app>/`, registered in `LOCAL_APPS`
(`config/settings/base.py`). Billing routes are wired from `config/urls.py` for path
parity with the Bun billing-api (`/api/auth/payload`, `/api/auth/login`, `/api/billing/*`,
`/api/webhooks/stripe`). Ops ForwardAuth lives at `/api/auth/internal/admin/` (staff session).

## Deployment

Production Compose + Traefik (Docker labels, Let’s Encrypt) serves:

- `api.permapress.xyz` — Django + Path B `/api/seed-gateway` (Node sidecar)
- `flower.permapress.xyz` — Flower (staff ForwardAuth)
- `traefik.permapress.xyz` — Traefik dashboard (staff ForwardAuth)

Point DNS for `flower` and `traefik` at the same host as `api`. Apex/www stay on the Vercel
marketing site. See `docker-compose.production.yml`.

Every hostname hangs off `PERMAPRESS_DOMAIN`. The deploy passes it in: the boot script and
`scripts/update.sh` write it to `.env` on the VPS for the Compose Host rules, and Django derives
its hosts and cookie domain from it.

### Staging

Staging runs the `staging` branch on its own VPS at `staging.permapress.xyz`, with its own secrets
and Stripe test keys. Promoting to production deploys the tested commit first and moves `main`
second, through `scripts/promote`.

## Licence

The code is MIT-licensed; see [`LICENSE`](./LICENSE). The PermaPress name and logo are covered by
[`TRADEMARK.md`](./TRADEMARK.md). Contributing is in
[`CONTRIBUTING.md`](./CONTRIBUTING.md); report vulnerabilities as [`SECURITY.md`](./SECURITY.md)
says.
