<script setup>
/**
 * Footer. Matches the host footer on permapress.xyz: top hairline, 13px
 * wordmark, ink links. No wash panel and no press accent
 * (permapress decision 0096).
 */
defineProps({
  /**
   * Sitemap links, rendered as one middot-separated line.
   * Pass an empty array to drop them.
   */
  links: {
    type: Array,
    default: () => [
      { label: "permapress.xyz", href: "https://permapress.xyz" },
      { label: "Privacy", href: "https://permapress.xyz/privacy" },
      { label: "Terms", href: "https://permapress.xyz/terms" },
    ],
  },
  /** Only for opt-in mail. Transactional sends leave this empty. */
  unsubscribeUrl: {
    type: String,
    default: "",
  },
});
</script>

<template>
  <div class="rule-t px-8 py-8">
    <p
      class="m-0 mb-2 font-sans text-[13px] font-bold leading-5 tracking-[-0.02em] text-ink"
    >
      PermaPress
    </p>
    <p class="m-0 mb-4 font-sans text-[13px] leading-5 text-ink-3">
      <slot>Write locally. Publish to a record that outlives the platform.</slot>
    </p>
    <p v-if="links.length" class="m-0 font-sans text-[13px] leading-6 text-ink-3">
      <template v-for="(link, index) in links" :key="link.href">
        <span v-if="index > 0" class="text-ink-3">&nbsp;&middot;&nbsp;</span>
        <a :href="link.href" class="text-ink-2 underline">{{ link.label }}</a>
      </template>
    </p>
    <p v-if="unsubscribeUrl" class="m-0 mt-4 font-sans text-[12.5px] leading-5 text-ink-3">
      <a :href="unsubscribeUrl" class="text-ink-3 underline">Unsubscribe</a>
      from these updates.
    </p>
  </div>
</template>
