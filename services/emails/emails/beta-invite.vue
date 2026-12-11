<script setup>
// Opaque markers survive Vue SSR; replaceStrings (serve) or build.mjs
// (Django) rewrite them after transformers run. Avoid [[[ ]]] — Maizzle
// treats replaceStrings keys as RegExp.
const code = "__DJANGO_code__";
const deepLink = "__DJANGO_deep_link__";
</script>

<template>
  <PressEmail
    preheader="Your invite code for the PermaPress private beta."
    aria-label="Private beta invite"
    eyebrow="Private beta"
  >
    <PressHeading :level="1">You're in</PressHeading>
    <PressText size="lead" tone="muted">
      PermaPress is a local-first writing app that publishes to Arweave, so
      what you post keeps its own record. It's early, and we'd like your read
      on it.
    </PressText>

    <PressCode :code="code" label="Invite code" />

    <PressButton :href="deepLink">Unlock PermaPress</PressButton>

    <PressText size="small" tone="muted" class="mt-6">
      The link opens the app with the code already filled in. You can also type
      it on the invite screen. It works once.
    </PressText>

    <PressDivider />

    <PressHeading :level="2">What to expect</PressHeading>
    <PressList>
      <PressListItem title="Connect a wallet">
        No account and no password. Your wallet is the identity.
      </PressListItem>
      <PressListItem title="Write locally">
        Drafts stay on your device until you decide to publish.
      </PressListItem>
      <PressListItem title="Publish to a record">
        Each post is written to Arweave and attested, so it can be verified
        without us.
      </PressListItem>
    </PressList>

    <PressText size="meta" tone="faint" flush>
      If you weren't expecting this, ignore it — the code does nothing until
      someone redeems it.
    </PressText>
  </PressEmail>
</template>
