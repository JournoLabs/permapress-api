<script setup>
/**
 * Inline link. Ink and underlined — links are never seal blue on PermaPress
 * surfaces (permapress decision 0100).
 */
const props = defineProps({
  href: {
    type: String,
    required: true,
  },
  tone: {
    type: String,
    default: "ink",
    validator: (v) => ["ink", "muted"].includes(v),
  },
});

const classes = computed(
  () => `font-sans underline ${props.tone === "muted" ? "text-ink-2" : "text-ink"}`,
);
</script>

<template>
  <Link :href="href" :class="classes">
    <slot />
  </Link>
</template>
