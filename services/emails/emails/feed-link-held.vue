<script setup>
// Sent when a feed's first item is held because its site doesn't link back (0345).
// Switchable: the closing line links to the page that turns these emails off (0223).
// The sentences are written in Python (notifications.feed_link_held_context) and
// looped here; build.mjs turns __DJANGO_for_sentence__ / __DJANGO_endfor__ into
// template tags.
const site = "__DJANGO_site__";
const sentence = "__DJANGO_sentence__";
const pipelineUrl = "__DJANGO_pipeline_url__";
const unsubscribeUrl = "__DJANGO_unsubscribe_url__";
</script>

<template>
  <PressEmail
    preheader="New items wait until PermaPress finds the link to your page."
    aria-label="New items are held"
    eyebrow="Auto-publish"
  >
    <PressHeading :level="1">New items from {{ site }} are held</PressHeading>

    __DJANGO_for_sentence__<PressText>{{ sentence }}</PressText>__DJANGO_endfor__

    <PressButton :href="pipelineUrl">Open the feed</PressButton>

    <PressText size="small" tone="muted" flush class="mt-6">
      Don't want these emails?
      <PressLink :href="unsubscribeUrl">Turn off Held for a link emails</PressLink>,
      or change it in Settings › Notifications.
    </PressText>
  </PressEmail>
</template>
