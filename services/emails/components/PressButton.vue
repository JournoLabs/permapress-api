<script setup>
/**
 * Call to action.
 *
 * `primary` is the filled press pill the app uses for Publish. Imprint allows
 * one of these per screen — every other action in the message is `quiet` or
 * `link`. Seal blue is never a button (permapress decision 0008).
 */
const props = defineProps({
  href: {
    type: String,
    required: true,
  },
  variant: {
    type: String,
    default: "primary",
    validator: (v) => ["primary", "quiet", "link"].includes(v),
  },
  align: {
    type: String,
    default: "left",
    validator: (v) => ["left", "center", "right"].includes(v),
  },
  /** Absolute URL of a small icon placed after the label. */
  icon: {
    type: String,
    default: null,
  },
});

const VARIANT = {
  primary:
    "rounded-full bg-press px-7 py-4 font-sans text-[15px] font-semibold leading-none text-white no-underline",
  quiet:
    "rounded-full border border-solid border-line bg-paper px-6 py-4 font-sans text-[13.5px] font-semibold leading-none text-ink no-underline",
  link: "font-sans text-[15px] font-semibold text-ink underline",
};

const baseVariant = computed(() => {
  if (props.variant === "link") return "link";
  return props.variant === "quiet" ? "outline" : "solid";
});
</script>

<template>
  <Button
    :href="href"
    :align="align"
    :icon="icon"
    :variant="baseVariant"
    :class="VARIANT[variant]"
  >
    <slot />
  </Button>
</template>
