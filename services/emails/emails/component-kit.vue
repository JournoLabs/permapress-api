<script setup>
// Reference sheet, not a sendable message. Every Press* component appears
// here once so the staff gallery doubles as a visual regression check:
// if a token or a variant drifts, it shows up at
// {ADMIN_URL}email-templates/component-kit/.
//
// Images point at permapress.xyz because email clients cannot resolve the
// Django static root.
const FEATURE = "https://permapress.xyz/og.png";
const AVATAR = "https://permapress.xyz/apple-touch-icon.png";
</script>

<template>
  <PressEmail
    preheader="Reference sheet for the PermaPress email components."
    aria-label="Email component kit"
    eyebrow="Reference"
  >
    <PressHeading :level="1">Component kit</PressHeading>
    <PressText size="lead" tone="muted">
      Every building block for PermaPress email, on the Imprint tokens the app
      uses. Authored in services/emails.
    </PressText>

    <PressDivider />

    <PressHeading :level="2">Type</PressHeading>
    <PressHeading :level="3">Heading level 3</PressHeading>
    <PressText>
      Base paragraph in ink. Inline links are
      <PressLink href="https://permapress.xyz">ink and underlined</PressLink>,
      never seal blue.
    </PressText>
    <PressText size="small" tone="muted">Small, muted: supporting notes.</PressText>
    <PressText size="meta" tone="faint">Meta, faint: datelines and fine print.</PressText>

    <PressDivider />

    <PressHeading :level="2">Buttons</PressHeading>
    <PressButton href="https://permapress.xyz">Primary press pill</PressButton>
    <PressText size="meta" tone="faint" class="mt-3">
      One filled press button per message.
    </PressText>
    <PressButton href="https://permapress.xyz" variant="quiet">Quiet action</PressButton>
    <Spacer class="h-4" />
    <PressButton href="https://permapress.xyz" variant="link">Link action</PressButton>

    <PressDivider />

    <PressHeading :level="2">Code</PressHeading>
    <PressCode code="AB12CD34" label="Invite code" />
    <PressCode code="AB12CD34" label="Press tone" tone="press" />

    <PressDivider />

    <PressHeading :level="2">Panels</PressHeading>
    <PressPanel>
      <PressText size="small" tone="muted" flush>Wash — grouped detail.</PressText>
    </PressPanel>
    <PressPanel tone="outline">
      <PressText size="small" tone="muted" flush>Outline — quieter still.</PressText>
    </PressPanel>
    <PressPanel tone="press">
      <PressText size="small" tone="muted" flush>Press — the thing to act on.</PressText>
    </PressPanel>
    <PressPanel tone="seal">
      <PressText size="small" tone="muted" flush>Seal — verifiable records only.</PressText>
    </PressPanel>
    <PressPanel tone="danger">
      <PressText size="small" tone="muted" flush>Danger — destructive or failed.</PressText>
    </PressPanel>

    <PressDivider />

    <PressHeading :level="2">Record</PressHeading>
    <PressSeal href="https://permapress.xyz">Permanent record</PressSeal>

    <PressDivider />

    <PressHeading :level="2">List</PressHeading>
    <PressList>
      <PressListItem title="Ruled row">
        Hairline separators instead of bullets, matching the app's row language.
      </PressListItem>
      <PressListItem title="Second row">
        The title is optional; the body is the default slot.
      </PressListItem>
    </PressList>

    <PressDivider />

    <PressHeading :level="2">People</PressHeading>
    <PressByline
      name="Jane Writer"
      meta="Published 18 September 2026"
      :avatar-src="AVATAR"
    />
    <PressByline name="No Avatar" meta="Falls back to initials" initials="NA" />

    <PressDivider />

    <PressHeading :level="2">Feature image</PressHeading>
    <PressFeatureImage
      :src="FEATURE"
      alt="PermaPress"
      aspect="2:1"
      caption="Cropped to a fixed ratio so the sheet does not reflow while loading."
    />
  </PressEmail>
</template>
