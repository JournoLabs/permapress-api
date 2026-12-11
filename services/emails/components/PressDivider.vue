<script setup>
/** Hairline rule in `--rule`. The only separator Imprint uses. */
const props = defineProps({
  space: {
    type: String,
    default: "normal",
    validator: (v) => ["tight", "normal", "loose"].includes(v),
  },
});

const SPACE = {
  tight: "my-5",
  normal: "my-8",
  loose: "my-12",
};

const classes = computed(() => `h-px bg-rule ${SPACE[props.space]}`);
</script>

<template>
  <Hr :class="classes" />
</template>
