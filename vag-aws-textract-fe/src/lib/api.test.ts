import { afterEach, describe, expect, it, vi } from "vitest";
import { api, ApiError, errorDetail, formatSize, request } from "./api";

function mockFetch(status = 200, body: unknown = {}) {
  const fetchMock = vi.fn(
    async () =>
      new Response(status === 204 ? null : JSON.stringify(body), {
        status,
        headers: { "Content-Type": "application/json" },
      }),
  );
  vi.stubGlobal("fetch", fetchMock);
  return fetchMock;
}

function sent(fetchMock: ReturnType<typeof mockFetch>): [string, RequestInit, Headers] {
  const [url, init] = fetchMock.mock.calls[0] as unknown as [string, RequestInit];
  return [url, init, new Headers(init.headers)];
}

afterEach(() => vi.unstubAllGlobals());

describe("request", () => {
  it("sends JSON bodies through the same-origin proxy with cookies", async () => {
    const fetchMock = mockFetch(200, { user: {} });
    await api.login("a@example.vn", "pw");
    const [url, init, headers] = sent(fetchMock);
    expect(url).toBe("/api/v1/auth/login");
    expect(init.credentials).toBe("same-origin");
    expect(headers.get("content-type")).toBe("application/json");
    expect(JSON.parse(String(init.body))).toEqual({ email: "a@example.vn", password: "pw" });
  });

  it("never sends a token header itself", async () => {
    const fetchMock = mockFetch(200, []);
    await api.documents();
    expect(sent(fetchMock)[2].has("authorization")).toBe(false);
  });

  it("returns undefined for 204 and throws the API message with its status", async () => {
    mockFetch(204);
    await expect(request("/x", { method: "DELETE" })).resolves.toBeUndefined();
    mockFetch(409, { detail: "Đang xử lý" });
    const error = await request("/x").catch((e: unknown) => e);
    expect(error).toBeInstanceOf(ApiError);
    expect((error as ApiError).status).toBe(409);
    expect((error as ApiError).message).toBe("Đang xử lý");
  });

  it("explains bodies without a detail", async () => {
    mockFetch(413, "too big");
    await expect(request("/documents")).rejects.toThrow("vượt quá dung lượng");
    mockFetch(502, null);
    await expect(request("/query")).rejects.toThrow("Máy chủ đang gặp sự cố");
  });

  it("asks the page-image and download endpoints", async () => {
    const fetchMock = mockFetch(200, { url: "https://s3.example/p" });
    await expect(api.pageImage("d1", 3)).resolves.toBe("https://s3.example/p");
    expect(sent(fetchMock)[0]).toBe("/api/v1/documents/d1/pages/3");
  });
});

describe("helpers", () => {
  it("joins FastAPI validation errors", () => {
    expect(errorDetail([{ msg: "Field required" }, { msg: "Too long" }])).toBe(
      "Field required; Too long",
    );
    expect(errorDetail("Plain")).toBe("Plain");
    expect(errorDetail({})).toBeUndefined();
  });

  it("formats sizes the Vietnamese way", () => {
    expect(formatSize(500)).toBe("1 KB");
    expect(formatSize(2.5 * 1024 * 1024)).toBe("2,5 MB");
  });
});
