/** Page images come from short-lived S3 links; nothing else is loaded from other hosts. */
export const DEFAULT_IMAGE_ORIGINS = "https://*.amazonaws.com";

/**
 * Content Security Policy for pages. Scripts need this request's nonce ('strict-dynamic'
 * lets the scripts Next.js loads with it load their own chunks), so injected markup cannot
 * run code. Images may only come from this site and the listed origins.
 */
export function contentSecurityPolicy(
  nonce: string,
  { dev = false, imageOrigins = DEFAULT_IMAGE_ORIGINS } = {},
): string {
  const images = imageOrigins
    .split(/[\s,]+/)
    .filter((origin) => /^https:\/\/[a-z0-9*.-]+(:\d+)?$/i.test(origin));
  return [
    "default-src 'self'",
    `script-src 'self' 'nonce-${nonce}' 'strict-dynamic'${dev ? " 'unsafe-eval'" : ""}`,
    // React sets style attributes, which nonces do not cover.
    "style-src 'self' 'unsafe-inline'",
    ["img-src 'self' data: blob:", ...images].join(" "),
    "font-src 'self'",
    `connect-src 'self'${dev ? " ws:" : ""}`,
    "object-src 'none'",
    "base-uri 'self'",
    "form-action 'self'",
    "frame-ancestors 'none'",
  ].join("; ");
}

/** For JSON API responses, which never need to load anything. */
export const API_CSP = "default-src 'none'; frame-ancestors 'none'";
