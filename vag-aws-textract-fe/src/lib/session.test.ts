import { describe, expect, it } from "vitest";
import { isHttpsRequest, tokenMaxAge } from "./session";

const token = (payload: object) =>
  `x.${Buffer.from(JSON.stringify(payload)).toString("base64url")}.y`;

describe("tokenMaxAge", () => {
  it("is the time left until exp", () => {
    expect(tokenMaxAge(token({ exp: 1_000 }), 400_000)).toBe(600);
  });
  it("is undefined for expired or malformed tokens", () => {
    expect(tokenMaxAge(token({ exp: 1 }), 400_000)).toBeUndefined();
    expect(tokenMaxAge("garbage")).toBeUndefined();
  });
});

describe("isHttpsRequest", () => {
  it("trusts the proxy's forwarded protocol", () => {
    expect(isHttpsRequest("https", "http:", undefined)).toBe(true);
    expect(isHttpsRequest("http, https", "https:", undefined)).toBe(false);
  });
  it("falls back to the request protocol and honours the override", () => {
    expect(isHttpsRequest(null, "https:", undefined)).toBe(true);
    expect(isHttpsRequest(null, "http:", undefined)).toBe(false);
    expect(isHttpsRequest("https", "https:", "false")).toBe(false);
  });
});
