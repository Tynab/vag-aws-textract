import { NextRequest } from "next/server";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { GET, POST } from "./route";

const context = (path: string) => ({ params: Promise.resolve({ path: path.split("/") }) });

type Init = { method?: string; body?: string; headers?: Record<string, string>; cookie?: string };

function request(path: string, { cookie, ...init }: Init = {}) {
  const headers = new Headers(init.headers);
  if (cookie) headers.set("cookie", `legalsight_session=${cookie}`);
  return new NextRequest(`http://app.test/api/v1/${path}`, { ...init, headers });
}

describe("API proxy", () => {
  const upstream = vi.fn<typeof fetch>();
  beforeEach(() => {
    vi.stubEnv("BACKEND_INTERNAL_URL", "http://api.internal:8000");
    vi.stubGlobal("fetch", upstream);
  });
  afterEach(() => {
    upstream.mockReset();
    vi.unstubAllEnvs();
    vi.unstubAllGlobals();
  });

  it("refuses a body without a session before contacting the API", async () => {
    const response = await POST(
      request("documents", { method: "POST", body: "x".repeat(1024) }),
      context("documents"),
    );
    expect(response.status).toBe(401);
    expect(upstream).not.toHaveBeenCalled();
  });

  it("passes on only the last forwarded address and hides the server header", async () => {
    upstream.mockResolvedValue(
      new Response("[]", { headers: { server: "uvicorn", "content-type": "application/json" } }),
    );
    const response = await GET(
      request("documents", {
        cookie: "token",
        headers: { "x-forwarded-for": "6.6.6.6, 203.0.113.4" },
      }),
      context("documents"),
    );
    const sent = new Headers(upstream.mock.calls[0][1]?.headers);
    expect(sent.get("x-forwarded-for")).toBe("203.0.113.4");
    expect(sent.get("authorization")).toBe("Bearer token");
    expect(response.headers.get("server")).toBeNull();
  });

  it("clears the cookie but reports a logout the API could not record", async () => {
    upstream.mockResolvedValue(new Response("{}", { status: 503 }));
    const failed = await POST(
      request("auth/logout", { method: "POST", cookie: "token" }),
      context("auth/logout"),
    );
    expect(failed.status).toBe(502);
    expect(failed.headers.get("set-cookie")).toContain("legalsight_session=;");

    upstream.mockResolvedValue(new Response(null, { status: 204 }));
    const done = await POST(
      request("auth/logout", { method: "POST", cookie: "token" }),
      context("auth/logout"),
    );
    expect(done.status).toBe(204);
  });
});
