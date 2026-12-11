<script setup>
/**
 * Hairline-ruled stack of <PressListItem>. Imprint separates rows with a rule
 * rather than bullets, and bullet indentation is unreliable across clients
 * anyway.
 */
</script>

<template>
  <div class="rule-b mb-6">
    <slot />
  </div>
</template>
