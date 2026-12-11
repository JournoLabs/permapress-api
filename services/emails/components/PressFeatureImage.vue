<script setup>
/**
 * Lead image for a post or announcement, at the 16px prose radius.
 *
 * Cropping to `aspect` keeps the sheet from reflowing while the image loads,
 * and Maizzle emits a VML fallback so Outlook shows the crop too. Pass
 * `aspect=""` to keep the image's natural ratio (no Outlook fallback).
 *
 * `src` must be an absolute URL.
 */
import { CONTENT_WIDTH } from "../lib/layout";

defineProps({
  src: {
    type: String,
    required: true,
  },
  /** Leave empty only when the image is decorative. */
  alt: {
    type: String,
    default: "",
  },
  href: {
    type: String,
    default: "",
  },
  aspect: {
    type: String,
    default: "16:9",
  },
  width: {
    type: [String, Number],
    default: CONTENT_WIDTH,
  },
  caption: {
    type: String,
    default: "",
  },
});
</script>

<template>
  <div class="mb-6">
    <Img
      :src="src"
      :alt="alt"
      :href="href"
      :aspect="aspect"
      :width="width"
      class="rounded-2xl"
    />
    <p
      v-if="caption"
      class="m-0 mt-3 font-sans text-[12.5px] leading-[1.5] text-ink-3"
    >
      {{ caption }}
    </p>
  </div>
</template>
