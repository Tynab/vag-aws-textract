/** Helpers for the session cookie that the API proxy manages. */

/** Seconds until the JWT's `exp`, used as the cookie lifetime; undefined if unknown or past. */
export function tokenMaxAge(token: string, now: number = Date.now()): number | undefined {
  try {
    const payload = JSON.parse(Buffer.from(token.split(".")[1], "base64url").toString("utf8"));
    const seconds = Math.floor(Number(payload.exp) - now / 1000);
    return Number.isFinite(seconds) && seconds > 0 ? seconds : undefined;
  } catch {
    return undefined;
  }
}

/**
 * Whether the browser reached us over HTTPS, directly or through a TLS-terminating proxy.
 * SESSION_COOKIE_SECURE ("true"/"false") overrides the detection.
 */
export function isHttpsRequest(
  forwardedProto: string | null,
  protocol: string,
  override: string | undefined,
): boolean {
  if (override) return override === "true";
  const forwarded = forwardedProto?.split(",")[0]?.trim();
  return (forwarded ?? protocol.replace(":", "")) === "https";
}
