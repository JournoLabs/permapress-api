<script setup>
/**
 * Masthead. Matches the app TopBar: hairline rule, Geist wordmark at 15px /
 * -0.02em, quiet action on the right.
 *
 * The wordmark is type, never an image, and is never recoloured
 * (permapress decision 0106).
 */
import { CONTENT_WIDTH } from "../lib/layout";

const props = defineProps({
  href: {
    type: String,
    default: "https://permapress.xyz",
  },
  /** Right-hand label, e.g. "Private beta". Ignored when viewInBrowserUrl is set. */
  eyebrow: {
    type: String,
    default: "",
  },
  viewInBrowserUrl: {
    type: String,
    default: "",
  },
});

const hasAction = computed(() => Boolean(props.eyebrow || props.viewInBrowserUrl));
const wordmarkWidth = computed(() =>
  hasAction.value ? Math.round(CONTENT_WIDTH * 0.55) : CONTENT_WIDTH,
);
const actionWidth = CONTENT_WIDTH - Math.round(CONTENT_WIDTH * 0.55);
</script>

<template>
  <div class="rule-b px-8 py-4">
    <Row :width="CONTENT_WIDTH">
      <Column :width="wordmarkWidth" class="align-middle">
        <Link
          :href="href"
          class="font-sans text-[15px] font-bold leading-6 tracking-[-0.02em] text-ink no-underline"
        >
          PermaPress
        </Link>
      </Column>
      <Column
        v-if="hasAction"
        :width="actionWidth"
        class="max-sheet:mt-1! max-sheet:min-w-full! max-sheet:text-left! text-right align-middle"
      >
        <Link
          v-if="viewInBrowserUrl"
          :href="viewInBrowserUrl"
          class="font-sans text-[12.5px] font-semibold leading-6 text-ink-2 underline"
        >
          View in browser
        </Link>
        <span
          v-else
          class="font-sans text-[12.5px] font-semibold leading-6 text-ink-3"
        >
          {{ eyebrow }}
        </span>
      </Column>
    </Row>
  </div>
</template>
