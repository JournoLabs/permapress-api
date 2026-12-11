/**
 * Fixed measures for the standard email sheet.
 *
 * Multi-column rows need an explicit pixel width: Maizzle derives column
 * widths from the nearest sized ancestor and does not subtract padding, so a
 * row inside the 32px gutters would otherwise size itself to the full sheet
 * and overflow in Outlook.
 */

/** Paper sheet width — matches `max-w-xl` on the layout Container. */
export const SHEET_WIDTH = 576;

/** Horizontal gutter on the sheet — matches `px-8`. */
export const SHEET_GUTTER = 32;

/** Usable width between the gutters. */
export const CONTENT_WIDTH = SHEET_WIDTH - SHEET_GUTTER * 2;
