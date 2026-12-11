<script setup>
/** Avatar plus name and dateline, on the app's 62px row rhythm. */
import { CONTENT_WIDTH } from "../lib/layout";

const props = defineProps({
  name: {
    type: String,
    required: true,
  },
  /** Dateline or handle under the name. */
  meta: {
    type: String,
    default: "",
  },
  avatarSrc: {
    type: String,
    default: "",
  },
  initials: {
    type: String,
    default: "",
  },
  shape: {
    type: String,
    default: "identity",
  },
  width: {
    type: Number,
    default: CONTENT_WIDTH,
  },
});

const AVATAR = 40;
const GUTTER = 12;

const textWidth = computed(() => props.width - AVATAR - GUTTER);
</script>

<template>
  <Row :width="width" class="mb-6">
    <Column :width="AVATAR + GUTTER" class="align-middle">
      <PressAvatar
        :src="avatarSrc"
        :initials="initials"
        :shape="shape"
        :alt="name"
        :size="AVATAR"
      />
    </Column>
    <!--
      Keep the name beside the avatar when the sheet narrows: without this the
      512px-derived column width forces it onto its own line.
    -->
    <Column
      :width="textWidth"
      class="max-sheet:min-w-[calc(100%-52px)]! align-middle"
    >
      <p class="m-0 font-sans text-[15px] font-semibold leading-5 tracking-[-0.01em] text-ink">
        {{ name }}
      </p>
      <p v-if="meta" class="m-0 mt-0.5 font-sans text-[12.5px] leading-4 text-ink-3">
        {{ meta }}
      </p>
    </Column>
  </Row>
</template>
