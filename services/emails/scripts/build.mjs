/**
 * Build Maizzle templates into Django template paths with {{ var }} tags.
 *
 * Source markers: __DJANGO_var__
 * Output: {{ var }} for Django render_to_string.
 *
 * Use __DJANGO_*__ (not [[[ ]]]) — Maizzle replaceStrings keys are RegExp.
 */
import { mkdir, writeFile } from "node:fs/promises";
import path from "node:path";
import { fileURLToPath } from "node:url";

import { build, defineConfig } from "@maizzle/framework";

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const root = path.resolve(__dirname, "..");
const djangoEmailsDir = path.resolve(
  root,
  "../../permapress_api/emails/templates/emails",
);

const DJANGO_PLACEHOLDERS = {
  __DJANGO_code__: "{{ code }}",
  __DJANGO_deep_link__: "{{ deep_link }}",
  __DJANGO_ended_on__: "{{ ended_on }}",
  __DJANGO_count_phrase__: "{{ count_phrase }}",
  __DJANGO_feed__: "{{ feed }}",
  __DJANGO_more_count__: "{{ more_count }}",
  __DJANGO_auto_publish_url__: "{{ auto_publish_url }}",
  __DJANGO_for_feed__: "{% for feed in feeds %}",
  __DJANGO_endfor__: "{% endfor %}",
  __DJANGO_if_more__: "{% if more_count %}",
  __DJANGO_endif__: "{% endif %}",
  __DJANGO_name__: "{{ name }}",
  __DJANGO_changed_on__: "{{ changed_on }}",
  __DJANGO_changed_at__: "{{ changed_at }}",
  __DJANGO_change__: "{{ change }}",
  __DJANGO_state_sentence__: "{{ state_sentence }}",
  __DJANGO_pipeline_url__: "{{ pipeline_url }}",
  __DJANGO_asked_on__: "{{ asked_on }}",
  __DJANGO_for_action__: "{% for action in actions %}",
  __DJANGO_action__: "{{ action }}",
  __DJANGO_request_url__: "{{ request_url }}",
  __DJANGO_unsubscribe_url__: "{{ unsubscribe_url }}",
  __DJANGO_for_change__: "{% for change in changes %}",
  __DJANGO_if_changes__: "{% if changes %}",
  __DJANGO_for_republish__: "{% for republish in republishes %}",
  __DJANGO_republish__: "{{ republish }}",
  __DJANGO_if_republishes__: "{% if republishes %}",
  __DJANGO_site__: "{{ site }}",
  __DJANGO_for_sentence__: "{% for sentence in sentences %}",
  __DJANGO_sentence__: "{{ sentence }}",
  __DJANGO_date__: "{{ date }}",
  __DJANGO_these__: "{{ these }}",
};

/**
 * Plaintext siblings, keyed by template slug. Hand-written rather than
 * derived from the HTML: the text part is its own piece of writing, and the
 * chrome (masthead, ruled lists, footer sitemap) has no plaintext equivalent.
 *
 * Keep each one in sync with its .vue counterpart, and register it in
 * permapress_api/emails/registry.py. Templates with no entry here are
 * HTML-only — fine for reference sheets, not for anything sendable.
 */
const PLAINTEXT = {
  "beta-invite": `You're in.

PermaPress is a local-first writing app that publishes to Arweave, so what
you post keeps its own record. It's early, and we'd like your read on it.

Your invite code: {{ code }}

Open this link to unlock (or type the code on the invite screen):
{{ deep_link }}

The code works once.

What to expect
- Connect a wallet. No account and no password.
- Write locally. Drafts stay on your device until you decide to publish.
- Publish to a record. Each post is written to Arweave and attested, so it
  can be verified without us.

If you weren't expecting this, ignore it — the code does nothing until
someone redeems it.

PermaPress — https://permapress.xyz
`,
  // A text email: autoescape off, or a publication called "Salt & Pepper"
  // arrives as "Salt &amp; Pepper".
  "premium-ended": `{% autoescape off %}Your Auto-publish feeds are off

Your PermaPress Premium subscription ended on {{ ended_on }}, so we turned
off {{ count_phrase }}:

{% for feed in feeds %}- {{ feed }}
{% endfor %}{% if more_count %}- And {{ more_count }} more
{% endif %}{% for republish in republishes %}- {{ republish }}
{% endfor %}
New items in these feeds won't be published. Turning a feed back on doesn't
publish what arrived while it was off. Everything already published stays
published.
{% if republishes %}
A paused Re-publish publishes nothing more. Once you subscribe again, resume it
and it carries on with the posts you approved.
{% endif %}
To turn them back on, subscribe again, then turn each one on in PermaPress:
{{ auto_publish_url }}

PermaPress — https://permapress.xyz
{% endautoescape %}`,
  // Autoescape off for the same reason as premium-ended.
  "republish-finished": `{% autoescape off %}Re-publish from {{ site }} finished

{% for sentence in sentences %}{{ sentence }}
{% endfor %}
See it in PermaPress: {{ pipeline_url }}

Don't want these emails? Turn off Re-publish emails:
{{ unsubscribe_url }}
or change it in Settings › Notifications.

PermaPress — https://permapress.xyz
{% endautoescape %}`,
  // Autoescape off for the same reason as premium-ended.
  "republish-paused": `{% autoescape off %}Re-publish from {{ site }} paused

{% for sentence in sentences %}{{ sentence }}
{% endfor %}
Open the Re-publish: {{ pipeline_url }}

Don't want these emails? Turn off Re-publish emails:
{{ unsubscribe_url }}
or change it in Settings › Notifications.

PermaPress — https://permapress.xyz
{% endautoescape %}`,
  // Autoescape off for the same reason as premium-ended.
  "feed-link-held": `{% autoescape off %}New items from {{ site }} are held

{% for sentence in sentences %}{{ sentence }}
{% endfor %}
Open the feed: {{ pipeline_url }}

Don't want these emails? Turn off Held for a link emails:
{{ unsubscribe_url }}
or change it in Settings › Notifications.

PermaPress — https://permapress.xyz
{% endautoescape %}`,
  // Autoescape off for the same reason as premium-ended.
  "feed-link-needed": `{% autoescape off %}Link your site to PermaPress by {{ date }}

Auto-publish now needs each feed's site to link to your PermaPress page. After
{{ date }}, new items in {{ these }} are held until it does:

{% for feed in feeds %}- {{ feed }}
{% endfor %}
Open each feed in PermaPress to see which pages to link to:
{{ auto_publish_url }}

PermaPress — https://permapress.xyz
{% endautoescape %}`,
  // Autoescape off for the same reason as premium-ended.
  "support-changed": `{% autoescape off %}PermaPress support changed {{ name }}

PermaPress support changed your Auto-publish for {{ feed }} on {{ changed_on }}
at {{ changed_at }} UTC.
{% if changes %}
What changed:
{% for change in changes %}- {{ change }}
{% endfor %}{% endif %}
{{ state_sentence }}

See it in PermaPress: {{ pipeline_url }}

You can limit or turn off what support can do in Settings › Premium.

Don't want these emails? Turn off Support changes emails:
{{ unsubscribe_url }}
or change it in Settings › Notifications.

PermaPress — https://permapress.xyz
{% endautoescape %}`,
  // Autoescape off for the same reason as premium-ended.
  "support-request": `{% autoescape off %}PermaPress support needs your OK

On {{ asked_on }}, PermaPress support asked you to do this in the app:
{% for action in actions %}- {{ action }}
{% endfor %}
Open PermaPress, signed in as you, and it says what each one does. One press does
them all. Nothing changes until you press.

Open PermaPress: {{ request_url }}

Support can't do this for you: it needs your account. Questions? Reply to this
email.

Don't want these emails? Turn off Support requests emails:
{{ unsubscribe_url }}
or change it in Settings › Notifications.

PermaPress — https://permapress.xyz
{% endautoescape %}`,
};

await mkdir(djangoEmailsDir, { recursive: true });

await build(
  defineConfig({
    content: ["emails/**/*.{vue,md}"],
    output: {
      path: djangoEmailsDir,
      extension: "html",
    },
    replaceStrings: DJANGO_PLACEHOLDERS,
  }),
);

await Promise.all(
  Object.entries(PLAINTEXT).map(([slug, body]) =>
    writeFile(path.join(djangoEmailsDir, `${slug}.txt`), body, "utf8"),
  ),
);

console.log(`Wrote Django email templates to ${djangoEmailsDir}`);
