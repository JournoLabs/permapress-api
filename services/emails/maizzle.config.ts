import { defineConfig } from "@maizzle/framework";

/**
 * Dev server config (`npm run dev` / `just emails`).
 * Django placeholder markers are swapped for fixture values so authors see
 * realistic previews. Production Django tags are applied in scripts/build.mjs.
 *
 * Marker format __DJANGO_name__ (not [[[ ]]]) — Maizzle replaceStrings keys
 * are RegExp patterns.
 */
export default defineConfig({
  content: ["emails/**/*.{vue,md}"],
  server: {
    port: 3000,
  },
  replaceStrings: {
    __DJANGO_code__: "AB12CD34",
    __DJANGO_deep_link__: "https://app.permapress.xyz/?invite=AB12CD34",
    __DJANGO_ended_on__: "24 Oct 2026",
    __DJANGO_count_phrase__: "14 Auto-publish feeds",
    __DJANGO_feed__: "Saltline Press · saltline.press/rss",
    __DJANGO_more_count__: "13",
    __DJANGO_auto_publish_url__: "https://app.permapress.xyz/auto-publish",
    __DJANGO_name__: "Saltline Press",
    __DJANGO_changed_on__: "24 Oct 2026",
    __DJANGO_changed_at__: "14:38",
    __DJANGO_change__: "The map",
    __DJANGO_state_sentence__: "It's still on.",
    __DJANGO_pipeline_url__: "https://app.permapress.xyz/auto-publish/12",
    __DJANGO_unsubscribe_url__: "https://api.permapress.xyz/notifications/off/Xq3vk9",
    __DJANGO_for_change__: "",
    __DJANGO_if_changes__: "",
    // The preview shows one row and the "more" row; Django loops for real.
    __DJANGO_for_feed__: "",
    __DJANGO_endfor__: "",
    __DJANGO_if_more__: "",
    __DJANGO_endif__: "",
  },
});
