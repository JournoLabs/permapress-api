<script setup>
// Sent once to the owner of feeds that were already on when the link back became
// required (0345). Always sent: no unsubscribe. The list is a Django loop; build.mjs
// turns __DJANGO_for_feed__ / __DJANGO_endfor__ into template tags.
const date = "__DJANGO_date__";
const these = "__DJANGO_these__";
const feed = "__DJANGO_feed__";
const autoPublishUrl = "__DJANGO_auto_publish_url__";
</script>

<template>
  <PressEmail
    preheader="Auto-publish now needs each feed's site to link to your PermaPress page."
    aria-label="Your feeds need a link"
    eyebrow="Auto-publish"
  >
    <PressHeading :level="1">Link your site to PermaPress by {{ date }}</PressHeading>
    <PressText size="lead" tone="muted">
      Auto-publish now needs each feed's site to link to your PermaPress page.
      After {{ date }}, new items in {{ these }} are held until it does:
    </PressText>

    <PressList>
      __DJANGO_for_feed__<PressListItem>{{ feed }}</PressListItem>__DJANGO_endfor__
    </PressList>

    <PressText>
      Open each feed in PermaPress to see which pages to link to.
    </PressText>

    <PressButton :href="autoPublishUrl">Open Auto-publish</PressButton>
  </PressEmail>
</template>
