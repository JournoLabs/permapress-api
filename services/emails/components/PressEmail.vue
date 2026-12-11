<script setup>
/**
 * Standard PermaPress email: a paper sheet on wash, hairline-ruled into
 * masthead / body / footer. Mirrors the app chrome (TopBar + HostFooter).
 */
import { SHEET_WIDTH } from "../lib/layout";

const props = defineProps({
  /** Inbox preview line. Keep under ~90 characters. */
  preheader: {
    type: String,
    default: "",
  },
  /** Screen-reader label for the message. */
  ariaLabel: {
    type: String,
    default: undefined,
  },
  /** Small label on the right of the masthead, e.g. "Private beta". */
  eyebrow: {
    type: String,
    default: "",
  },
  /** Absolute URL to a hosted copy of this message. */
  viewInBrowserUrl: {
    type: String,
    default: "",
  },
  /** Only for opt-in mail. Transactional sends leave this empty. */
  unsubscribeUrl: {
    type: String,
    default: "",
  },
  masthead: {
    type: Boolean,
    default: true,
  },
  footer: {
    type: Boolean,
    default: true,
  },
});

if (props.preheader) {
  usePreheader(props.preheader);
}
</script>

<template>
  <PressLayout :aria-label="ariaLabel">
    <div class="px-2 py-8">
      <!--
        No border on the sheet: `max-width` is content-box in most clients, so
        a 1px hairline would make the paper 578px wide and push the masthead
        columns past their budget. Paper on wash carries the edge instead.
      -->
      <Container :width="SHEET_WIDTH" class="rounded-lg bg-paper">
        <PressHeader
          v-if="masthead"
          :eyebrow="eyebrow"
          :view-in-browser-url="viewInBrowserUrl"
        />
        <div class="px-8 py-10">
          <slot />
        </div>
        <PressFooter v-if="footer" :unsubscribe-url="unsubscribeUrl">
          <slot name="footer" />
        </PressFooter>
      </Container>
    </div>
  </PressLayout>
</template>
