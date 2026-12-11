<script setup>
// Sent once per batch of PermaPress support's changes to one Auto-publish (0221).
// Switchable: the closing line links to the page that turns it off (0223). The
// list is a Django loop; build.mjs turns __DJANGO_for_change__ / __DJANGO_endfor__
// and __DJANGO_if_changes__ / __DJANGO_endif__ into template tags.
const name = "__DJANGO_name__";
const feed = "__DJANGO_feed__";
const changedOn = "__DJANGO_changed_on__";
const changedAt = "__DJANGO_changed_at__";
const change = "__DJANGO_change__";
const stateSentence = "__DJANGO_state_sentence__";
const pipelineUrl = "__DJANGO_pipeline_url__";
const unsubscribeUrl = "__DJANGO_unsubscribe_url__";
</script>

<template>
  <PressEmail
    preheader="PermaPress support changed one of your Auto-publish feeds."
    aria-label="Support changed your Auto-publish"
    eyebrow="Auto-publish"
  >
    <PressHeading :level="1">PermaPress support changed {{ name }}</PressHeading>
    <PressText size="lead" tone="muted">
      PermaPress support changed your Auto-publish for {{ feed }} on
      {{ changedOn }} at {{ changedAt }} UTC.
    </PressText>

    __DJANGO_if_changes__<PressText>What changed:</PressText>
    <PressList>
      __DJANGO_for_change__<PressListItem>{{ change }}</PressListItem>__DJANGO_endfor__
    </PressList>__DJANGO_endif__

    <PressText>{{ stateSentence }}</PressText>

    <PressButton :href="pipelineUrl">See it in PermaPress</PressButton>

    <PressText size="small" tone="muted" class="mt-6">
      You can limit or turn off what support can do in Settings › Premium.
    </PressText>
    <PressText size="small" tone="muted" flush>
      Don't want these emails?
      <PressLink :href="unsubscribeUrl">Turn off Support changes emails</PressLink>,
      or change it in Settings › Notifications.
    </PressText>
  </PressEmail>
</template>
