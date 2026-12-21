import { describe, expect, it } from "vitest";
import { contentSecurityPolicy } from "./csp";

describe("contentSecurityPolicy", () => {
  it("allows scripts only with the nonce", () => {
    const policy = contentSecurityPolicy("abc123");
    expect(policy).toContain("script-src 'self' 'nonce-abc123' 'strict-dynamic'");
    expect(policy).not.toMatch(/script-src[^;]*unsafe-inline/);
    expect(policy).not.toContain("unsafe-eval");
  });

  it("limits images to the configured origins", () => {
    const policy = contentSecurityPolicy("n", {
      imageOrigins: "https://bucket.s3.ap-southeast-1.amazonaws.com, javascript:alert(1) https:",
    });
    expect(policy).toContain(
      "img-src 'self' data: blob: https://bucket.s3.ap-southeast-1.amazonaws.com;",
    );
    expect(policy).not.toContain("javascript:");
  });

  it("keeps eval and websockets for the dev server only", () => {
    const policy = contentSecurityPolicy("n", { dev: true });
    expect(policy).toContain("'unsafe-eval'");
    expect(policy).toContain("connect-src 'self' ws:");
  });
});
