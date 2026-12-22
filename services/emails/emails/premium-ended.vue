<script setup>
// Sent when Premium ends and its Auto-publish feeds are turned off and its
// Re-publishes paused (0222). Always sent: no unsubscribe. The list is a Django loop; build.mjs turns the
// __DJANGO_for_feed__ / __DJANGO_endfor__ / __DJANGO_if_more__ / __DJANGO_endif__
// markers into template tags around the rows.
const endedOn = "__DJANGO_ended_on__";
const countPhrase = "__DJANGO_count_phrase__";
const feed = "__DJANGO_feed__";
const moreCount = "__DJANGO_more_count__";
const autoPublishUrl = "__DJANGO_auto_publish_url__";
const republish = "__DJANGO_republish__";
</script>

<template>
  <PressEmail
    preheader="Your Premium subscription ended, so your Auto-publish feeds are off."
    aria-label="Auto-publish feeds turned off"
    eyebrow="Auto-publish"
  >
    <PressHeading :level="1">Your Auto-publish feeds are off</PressHeading>
    <PressText size="lead" tone="muted">
      Your PermaPress Premium subscription ended on {{ endedOn }}, so we turned
      off {{ countPhrase }}:
    </PressText>

    <PressList>
      __DJANGO_for_feed__<PressListItem>{{ feed }}</PressListItem>__DJANGO_endfor__
      __DJANGO_if_more__<PressListItem>And {{ moreCount }} more</PressListItem>__DJANGO_endif__
      __DJANGO_for_republish__<PressListItem>{{ republish }}</PressListItem>__DJANGO_endfor__
    </PressList>

    <PressText>
      New items in these feeds won't be published. Turning a feed back on
      doesn't publish what arrived while it was off. Everything already
      published stays published.
    </PressText>
    __DJANGO_if_republishes__<PressText>
      A paused Re-publish publishes nothing more. Once you subscribe again,
      resume it and it carries on with the posts you approved.
    </PressText>__DJANGO_endif__
    <PressText>
      To turn them back on, subscribe again, then turn each one on in
      PermaPress.
    </PressText>

    <PressButton :href="autoPublishUrl">Open Auto-publish</PressButton>
  </PressEmail>
</template>
