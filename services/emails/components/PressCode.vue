<script setup>
/**
 * A code the reader has to read and retype: invite codes, one-time codes.
 *
 * Neutral by default so the filled press button stays the only press element
 * in the message. `tone="press"` is for messages with no button.
 */
const props = defineProps({
  code: {
    type: String,
    required: true,
  },
  label: {
    type: String,
    default: "",
  },
  tone: {
    type: String,
    default: "neutral",
    validator: (v) => ["neutral", "press"].includes(v),
  },
});

const box = computed(() =>
  props.tone === "press"
    ? "bg-press-soft border-press-soft"
    : "bg-wash border-rule",
);
const value = computed(() =>
  props.tone === "press" ? "text-press" : "text-ink",
);
</script>

<template>
  <div :class="`mb-6 rounded-lg border border-solid px-5 py-5 text-center ${box}`">
    <p
      v-if="label"
      class="m-0 mb-2 font-sans text-[11.5px] font-semibold uppercase leading-4 tracking-[0.1em] text-ink-3"
    >
      {{ label }}
    </p>
    <!-- indent offsets the trailing letter-space so the code stays optically centred -->
    <p
      :class="`m-0 indent-[0.16em] font-mono text-[26px] font-semibold leading-8 tracking-[0.16em] ${value}`"
    >
      {{ code }}
    </p>
  </div>
</template>
