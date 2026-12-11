<script setup>
/**
 * Boxed aside for grouped detail.
 *
 * `seal` is reserved for "there is a record you can verify" — never for
 * generic information (permapress decision 0008). `press` marks the thing the
 * reader is being asked to act on; use it at most once per message, and not
 * alongside a primary button competing for the same attention.
 */
const props = defineProps({
  tone: {
    type: String,
    default: "wash",
    validator: (v) => ["wash", "outline", "press", "seal", "danger"].includes(v),
  },
});

const TONE = {
  wash: "bg-wash border-rule",
  outline: "bg-paper border-rule",
  press: "bg-press-soft border-press-soft",
  seal: "bg-seal-soft border-seal-soft",
  danger: "bg-danger-soft border-danger-soft",
};

const classes = computed(
  () => `mb-6 rounded-lg border border-solid px-5 py-4 ${TONE[props.tone]}`,
);
</script>

<template>
  <div :class="classes">
    <slot />
  </div>
</template>
