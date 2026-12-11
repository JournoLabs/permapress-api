<script setup>
/**
 * Document shell: Imprint tokens, brand fonts, light-only colour scheme.
 *
 * Tokens mirror ../permapress/packages/imprint/styles/tokens.css. They are
 * copied rather than imported because email CSS cannot reach the client build.
 * When a token changes there, change it here too.
 *
 * Most templates should use <PressEmail>, which wraps this with the standard
 * header/body/footer. Reach for <PressLayout> directly only for one-offs that
 * need a different chrome.
 */
useFont({
  family: "Geist",
  fallback: '"Helvetica Neue", Helvetica, Arial, sans-serif',
  weights: [400, 500, 600, 700],
});
useFont({
  family: "Geist Mono",
  fallback: "ui-monospace, SFMono-Regular, Menlo, Consolas, monospace",
  weights: [400, 600],
});

defineProps({
  /** Screen-reader label for the message, e.g. "Private beta invite". */
  ariaLabel: {
    type: String,
    default: undefined,
  },
});
</script>

<template>
  <Html>
    <Head>
      <!--
        Imprint ships light only (permapress decision 0078). Declare it so
        clients tone-map instead of inverting into a palette we do not own.
      -->
      <meta name="color-scheme" content="light">
      <meta name="supported-color-schemes" content="light">
      <style>
        @import "@maizzle/tailwindcss";

        @theme {
          --color-paper: #ffffff;
          --color-wash: #f7f9f9;
          --color-rule: #eff3f4;
          --color-field: #c5cdd3;
          --color-line: #7f8d9a;
          --color-ink: #0f1419;
          --color-ink-2: #536471;
          --color-ink-3: #6a7783;
          --color-seal: #0f6fde;
          --color-seal-soft: #e9f1fd;
          --color-press: #c026d3;
          --color-press-2: #a21caf;
          --color-press-soft: #f9e9fb;
          --color-danger: #b3261e;
          --color-danger-soft: #fbedeb;
          --font-sans: Geist, "Helvetica Neue", Helvetica, Arial, sans-serif;
          --font-mono: "Geist Mono", ui-monospace, SFMono-Regular, Menlo,
            Consolas, monospace;

          /*
            Below this the sheet is narrower than its 512px content box and
            multi-column rows stack. Use `max-sheet:` to say what the stacked
            state should look like — and `!` with it, since the widths Maizzle
            computes for columns end up inlined.
          */
          --breakpoint-sheet: 544px;
        }

        /*
          One-sided hairlines. `border-b border-solid` cannot be used here:
          the inlined CSS reaches clients without Tailwind's preflight
          `border-width: 0` reset, so the three sides that only got a style
          fall back to the `medium` (3px) initial width and steal layout
          width. The shorthand sets width, style and colour together.
        */
        @utility rule-t {
          border-top: 1px solid var(--color-rule);
        }

        @utility rule-b {
          border-bottom: 1px solid var(--color-rule);
        }
      </style>
    </Head>
    <Body :aria-label="ariaLabel" class="m-0 bg-wash p-0 font-sans text-ink">
      <Tailwind>
        <slot />
      </Tailwind>
    </Body>
  </Html>
</template>
