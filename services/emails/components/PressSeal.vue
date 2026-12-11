<script setup>
/**
 * Seal chip: "there is a record you can verify."
 *
 * Seal blue means exactly that and nothing else (permapress decision 0008) —
 * not a CTA, not a status colour, not decoration. The octagon glyph the app
 * uses is inline SVG, which Gmail strips, so email states the claim in words
 * instead.
 */
defineProps({
  /** Absolute URL to the transaction or attestation. */
  href: {
    type: String,
    default: "",
  },
});
</script>

<template>
  <p class="m-0 mb-4 font-sans text-[13px] leading-5">
    <span
      class="inline-block rounded-full bg-seal-soft px-3 py-1 font-sans text-[12.5px] font-semibold leading-5 text-seal"
    >
      <slot>Permanent record</slot>
    </span>
    <a v-if="href" :href="href" class="ml-2 font-sans text-[13px] text-ink-2 underline">
      Verify
    </a>
  </p>
</template>
