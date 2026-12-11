<script setup>
/**
 * Headings on the Imprint scale, tightened one step for the 512px sheet
 * (the public post title is 40px / -0.035em at page width).
 *
 * Bottom margin is baked in; add top space with <PressDivider> or a Spacer.
 */
const props = defineProps({
  level: {
    type: [String, Number],
    default: 1,
    validator: (v) => [1, 2, 3].includes(Number(v)),
  },
  align: {
    type: String,
    default: "left",
    validator: (v) => ["left", "center", "right"].includes(v),
  },
});

const SCALE = {
  1: "mb-4 text-[30px] font-bold leading-[1.12] tracking-[-0.03em]",
  2: "mb-3 text-[21px] font-bold leading-[1.28] tracking-[-0.02em]",
  3: "mb-2 text-[17px] font-bold leading-[1.4] tracking-[-0.01em]",
};

const ALIGN = {
  left: "text-left",
  center: "text-center",
  right: "text-right",
};

const classes = computed(
  () => `m-0 font-sans text-ink ${SCALE[Number(props.level)]} ${ALIGN[props.align]}`,
);
</script>

<template>
  <Heading :level="level" :class="classes">
    <slot />
  </Heading>
</template>
