<script setup>
/**
 * Body copy on the Imprint type scale.
 *
 * - `lead`  standfirst under a heading
 * - `base`  default paragraph
 * - `small` supporting note
 * - `meta`  dateline / fine print
 */
const props = defineProps({
  size: {
    type: String,
    default: "base",
    validator: (v) => ["lead", "base", "small", "meta"].includes(v),
  },
  tone: {
    type: String,
    default: "ink",
    validator: (v) => ["ink", "muted", "faint"].includes(v),
  },
  align: {
    type: String,
    default: "left",
    validator: (v) => ["left", "center", "right"].includes(v),
  },
  /** Drop the bottom margin when this is the last thing in a block. */
  flush: {
    type: Boolean,
    default: false,
  },
});

const SIZE = {
  lead: "text-[17px] leading-[1.6]",
  base: "text-base leading-[1.65]",
  small: "text-[14px] leading-[1.6]",
  meta: "text-[12.5px] leading-[1.5]",
};

const SPACING = {
  lead: "mb-5",
  base: "mb-4",
  small: "mb-3",
  meta: "mb-2",
};

const TONE = {
  ink: "text-ink",
  muted: "text-ink-2",
  faint: "text-ink-3",
};

const ALIGN = {
  left: "text-left",
  center: "text-center",
  right: "text-right",
};

const classes = computed(() =>
  [
    "m-0 font-sans",
    SIZE[props.size],
    TONE[props.tone],
    ALIGN[props.align],
    props.flush ? "" : SPACING[props.size],
  ]
    .filter(Boolean)
    .join(" "),
);
</script>

<template>
  <Text :class="classes">
    <slot />
  </Text>
</template>
