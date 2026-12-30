/** Where the SPA reaches this proxy; the gateway sees paths without it. */
export const MOUNT_PATH = '/api/seed-gateway'
/**
 * Where the Reader's servers read from us (permapress 0356). They stand for all their readers, so
 * Traefik limits this path apart from the public one. Reads only, with READER_GATEWAY_SECRET.
 */
export const READER_MOUNT_PATH = '/api/reader-gateway'
