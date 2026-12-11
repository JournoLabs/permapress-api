<script setup>
/** One row in a <PressList>: bold lead-in, then supporting copy. */
defineProps({
  title: {
    type: String,
    default: "",
  },
});
</script>

<template>
  <div class="rule-t py-3">
    <p
      v-if="title"
      class="m-0 font-sans text-[15px] font-semibold leading-6 tracking-[-0.01em] text-ink"
    >
      {{ title }}
    </p>
    <p class="m-0 font-sans text-[14px] leading-[1.55] text-ink-2">
      <slot />
    </p>
  </div>
</template>
