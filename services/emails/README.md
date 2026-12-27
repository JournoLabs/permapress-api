# PermaPress email templates (Maizzle)

Author transactional and marketing HTML emails with Tailwind via
[Maizzle](https://maizzle.com). Built output is committed under
`permapress_api/emails/templates/emails/` for Django `send_mail` and the
staff gallery.

Requires **Node 22.12+**.

## Commands

From the repo root:

```bash
just emails          # Maizzle preview server → http://localhost:3000
just emails-build    # Compile → Django templates (+ plaintext)
just emails-install  # npm install only
```

Or from this directory:

```bash
npm run dev
npm run build
```

## Authoring

1. Add a Vue SFC under `emails/`, built from the `Press*` components below.
2. Use `__DJANGO_var_name__` markers for values Django will fill at send time
   (Maizzle `replaceStrings` keys are RegExp — avoid `[[[ ]]]`).
3. Preview with `just emails` (markers become fixture sample data).
4. Add a plaintext sibling to `PLAINTEXT` in `scripts/build.mjs`. It is
   hand-written, not derived: the masthead, ruled lists and footer sitemap
   have no plaintext equivalent.
5. Run `just emails-build` and commit the regenerated HTML/txt under
   `permapress_api/emails/templates/emails/`.
6. Register the template in `permapress_api/emails/registry.py` so it appears
   in the staff gallery.

## Components

Everything lives flat in `components/`, `Press`-prefixed so it never shadows a
Maizzle built-in (`Container`, `Button`, `Text`, `Img`…). Maizzle auto-imports
them; no import statement needed in a template.

| Component | What it is |
| --- | --- |
| `PressEmail` | **Start here.** Paper sheet on wash: masthead, body, footer |
| `PressLayout` | Document shell only — tokens, fonts, `<Body>`. Rarely used direct |
| `PressHeader` | Masthead: wordmark, optional right-hand label or "View in browser" |
| `PressFooter` | Top hairline, wordmark, credit line, sitemap links, unsubscribe |
| `PressHeading` | `level` 1–3 on the Imprint type scale |
| `PressText` | `size` lead / base / small / meta, `tone` ink / muted / faint |
| `PressLink` | Inline link — ink and underlined |
| `PressButton` | `variant` primary / quiet / link |
| `PressCode` | Invite or one-time code in Geist Mono |
| `PressPanel` | Boxed aside, `tone` wash / outline / press / seal / danger |
| `PressList` + `PressListItem` | Hairline-ruled rows instead of bullets |
| `PressSeal` | "There is a record you can verify" chip, with optional Verify link |
| `PressAvatar` | Identity / publication / media mark, initials fallback |
| `PressByline` | Avatar plus name and dateline |
| `PressFeatureImage` | Lead image at the 16px prose radius, cropped to an aspect |

`emails/component-kit.vue` renders all of them on one sheet. It is a reference
sheet rather than a sendable message, and it ships to the staff gallery so
token drift shows up there first.

## Design rules carried over from Imprint

These come from `../permapress/docs/imprint/`; the decision numbers are in the
component comments.

- Tokens are **copied** into the `@theme` block in `PressLayout.vue` from
  `../permapress/packages/imprint/styles/tokens.css`. Email CSS cannot reach
  the client build, so changing a token there means changing it here too.
- **Press fuchsia `#c026d3` is the verb.** One filled press button per message.
- **Seal blue `#0f6fde` only means "verifiable record."** Never a button,
  never a link, never decoration.
- **Links are ink and underlined**, not blue.
- The **wordmark is Geist type**, never an image and never recoloured.
- Imprint ships light only, so the layout declares `color-scheme: light`
  rather than maintaining a second palette for forced dark mode.
- Do not add newsletter signup to anything rendered on a published page.
  Author-facing email is fine; email capture on public pages is refused.

## Email-specific constraints worth knowing

- **Fonts.** Geist and Geist Mono load from Google Fonts, so Apple Mail and
  iOS get the app's type and Gmail/Outlook fall back to Helvetica/Arial. The
  fallback stack is part of `--font-sans`, not an afterthought.
- **One-sided hairlines use the `rule-t` / `rule-b` utilities**, not
  `border-b border-solid`. Inlined CSS reaches clients without Tailwind's
  preflight `border-width: 0` reset, so a side that only got a *style* falls
  back to the `medium` (3px) initial width and silently eats layout width.
- **Multi-column rows need an explicit pixel width.** Maizzle derives column
  widths from the nearest sized ancestor and does not subtract padding. Import
  `CONTENT_WIDTH` from `lib/layout.ts` instead of guessing.
- **The sheet has no border.** `max-width` is content-box in most clients, so
  a 1px hairline would make the paper 578px wide and overflow the column
  budget. Paper on wash carries the edge.
- **Image `src` must be absolute.** Email clients cannot resolve the Django
  static root. Brand assets are hosted at `https://permapress.xyz`.

## Staff preview (local + production)

After Django admin login, open **Email templates** on the admin index, or go to
`{ADMIN_URL}email-templates/` (local: `/admin/email-templates/`).
