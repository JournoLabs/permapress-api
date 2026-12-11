<script setup>
// Sent once when PermaPress support asks the owner to take named actions in the app
// (0261). Switchable: the closing line links to the page that turns it off (0223).
// It names the actions and links to the app, where the owner reads what each does and
// presses once. It never carries staff's reason, and never asks for anything here.
const askedOn = "__DJANGO_asked_on__";
const action = "__DJANGO_action__";
const requestUrl = "__DJANGO_request_url__";
const unsubscribeUrl = "__DJANGO_unsubscribe_url__";
</script>

<template>
  <PressEmail
    preheader="PermaPress support asked you to do something in the app."
    aria-label="PermaPress support needs your OK"
    eyebrow="Support"
  >
    <PressHeading :level="1">PermaPress support needs your OK</PressHeading>
    <PressText size="lead" tone="muted">
      On {{ askedOn }}, PermaPress support asked you to do this in the app:
    </PressText>

    <PressList>
      __DJANGO_for_action__<PressListItem>{{ action }}</PressListItem>__DJANGO_endfor__
    </PressList>

    <PressText>
      Open PermaPress, signed in as you, and it says what each one does. One press does
      them all. Nothing changes until you press.
    </PressText>

    <PressButton :href="requestUrl">Open PermaPress</PressButton>

    <PressText size="small" tone="muted" class="mt-6">
      Support can't do this for you: it needs your account. Questions? Reply to this
      email.
    </PressText>
    <PressText size="small" tone="muted" flush>
      Don't want these emails?
      <PressLink :href="unsubscribeUrl">Turn off Support requests emails</PressLink>,
      or change it in Settings › Notifications.
    </PressText>
  </PressEmail>
</template>
