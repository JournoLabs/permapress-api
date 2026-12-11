<script setup>
/**
 * Identity / publication mark.
 *
 * Radius follows the app: identities are circles, publication and post marks
 * are size/4, media is 16px. `src` must be an absolute URL — email clients
 * have no notion of the Django static root.
 *
 * Falls back to initials on wash when there is no image, so a missing avatar
 * degrades to something deliberate rather than a broken-image icon.
 */
const props = defineProps({
  src: {
    type: String,
    default: "",
  },
  alt: {
    type: String,
    default: "",
  },
  size: {
    type: [String, Number],
    default: 40,
  },
  shape: {
    type: String,
    default: "identity",
    validator: (v) => ["identity", "publication", "media"].includes(v),
  },
  /** Shown when `src` is empty. Two characters read best. */
  initials: {
    type: String,
    default: "",
  },
});

const px = computed(() => Number(props.size));

const radius = computed(() => {
  if (props.shape === "identity") return "9999px";
  if (props.shape === "media") return "16px";
  return `${Math.round(px.value / 4)}px`;
});

const box = computed(() => ({
  width: `${px.value}px`,
  height: `${px.value}px`,
  borderRadius: radius.value,
}));

const initialsStyle = computed(() => ({
  ...box.value,
  lineHeight: `${px.value}px`,
  fontSize: `${Math.round(px.value * 0.36)}px`,
}));
</script>

<template>
  <Img
    v-if="src"
    :src="src"
    :alt="alt"
    :width="px"
    :style="box"
    class="block border border-solid border-rule bg-wash"
  />
  <div
    v-else
    role="img"
    :aria-label="alt || undefined"
    :style="initialsStyle"
    class="border border-solid border-rule bg-wash text-center font-sans font-semibold tracking-[-0.01em] text-ink-2"
  >
    {{ initials }}
  </div>
</template>
