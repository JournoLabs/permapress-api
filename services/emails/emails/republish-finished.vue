<script setup>
// Sent when a Re-publish finishes.
// Switchable: the closing line links to the page that turns Re-publish emails off
// (0223). The sentences are written in Python (notifications.republish_email_context)
// and looped here; build.mjs turns __DJANGO_for_sentence__ / __DJANGO_endfor__
// into template tags.
const site = "__DJANGO_site__";
const sentence = "__DJANGO_sentence__";
const pipelineUrl = "__DJANGO_pipeline_url__";
const unsubscribeUrl = "__DJANGO_unsubscribe_url__";
</script>

<template>
  <PressEmail
    preheader="Your Re-publish finished."
    aria-label="Re-publish finished"
    eyebrow="Re-publish"
  >
    <PressHeading :level="1">Re-publish from {{ site }} finished</PressHeading>

    __DJANGO_for_sentence__<PressText>{{ sentence }}</PressText>__DJANGO_endfor__

    <PressButton :href="pipelineUrl">See it in PermaPress</PressButton>

    <PressText size="small" tone="muted" flush class="mt-6">
      Don't want these emails?
      <PressLink :href="unsubscribeUrl">Turn off Re-publish emails</PressLink>,
      or change it in Settings › Notifications.
    </PressText>
  </PressEmail>
</template>
