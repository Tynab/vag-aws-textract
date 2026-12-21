import { NextRequest, NextResponse } from "next/server";
import { isHttpsRequest, tokenMaxAge } from "@/lib/session";

export const dynamic = "force-dynamic";

/** httpOnly session cookie holding the backend access token. */
const SESSION_COOKIE = "legalsight_session";
const AUTH_ISSUING_PATHS = new Set(["auth/login", "auth/register"]);
// Upstream headers that only tell an attacker about the stack.
const HIDDEN_RESPONSE_HEADERS = new Set(["server", "x-powered-by"]);
const LOGOUT_PATH = "auth/logout";
// Mirrors the backend limit (MAX_UPLOAD_MB, default 200) plus room for multipart framing.
const MAX_BODY_BYTES = (Number(process.env.MAX_UPLOAD_MB ?? 200) + 1) * 1024 * 1024;

const HOP_BY_HOP_HEADERS = new Set([
  "connection",
  "expect",
  "content-encoding",
  "content-length",
  "cookie",
  "host",
  "keep-alive",
  "proxy-authenticate",
  "proxy-authorization",
  "te",
  "trailer",
  "transfer-encoding",
  "upgrade",
]);

type RouteContext = { params: Promise<{ path: string[] }> };

function withSessionCookie(response: NextResponse, request: NextRequest, token: string | null) {
  const secure = isHttpsRequest(
    request.headers.get("x-forwarded-proto"),
    request.nextUrl.protocol,
    process.env.SESSION_COOKIE_SECURE,
  );
  response.cookies.set(SESSION_COOKIE, token ?? "", {
    httpOnly: true,
    secure,
    sameSite: "lax",
    path: "/",
    maxAge: token ? tokenMaxAge(token) : 0,
  });
  return response;
}

function lastForwardedFor(value: string | null): string | null {
  const last = value?.split(",").at(-1)?.trim();
  return last ? last : null;
}

function logoutNotRevoked(): NextResponse {
  return NextResponse.json(
    { detail: "Đã đăng xuất trên trình duyệt này, nhưng chưa kết thúc được phiên trên máy chủ" },
    { status: 502 },
  );
}

async function proxy(request: NextRequest, context: RouteContext): Promise<Response> {
  const backendOrigin = process.env.BACKEND_INTERNAL_URL;
  if (!backendOrigin) {
    return Response.json({ detail: "BACKEND_INTERNAL_URL is not configured" }, { status: 503 });
  }
  // The cookie is SameSite=Lax, so browsers do not send it on cross-site POST/DELETE.
  const hasBody = request.method !== "GET" && request.method !== "HEAD";
  const declaredLength = Number(request.headers.get("content-length") ?? 0);
  if (declaredLength > MAX_BODY_BYTES) {
    return Response.json({ detail: "Tệp vượt quá dung lượng cho phép" }, { status: 413 });
  }

  const { path } = await context.params;
  const route = path.join("/");
  const session = request.cookies.get(SESSION_COOKIE)?.value;
  if (hasBody && !session && !AUTH_ISSUING_PATHS.has(route) && route !== LOGOUT_PATH) {
    // Refuse before reading anything: nobody can make the server stream a large body
    // to the API without signing in first.
    return Response.json(
      { detail: "Phiên đăng nhập không hợp lệ hoặc đã hết hạn" },
      { status: 401 },
    );
  }
  const base = backendOrigin.endsWith("/") ? backendOrigin : `${backendOrigin}/`;
  const target = new URL(`api/v1/${path.map(encodeURIComponent).join("/")}`, base);
  target.search = request.nextUrl.search;

  const requestHeaders = new Headers(request.headers);
  for (const header of HOP_BY_HOP_HEADERS) requestHeaders.delete(header);
  const contentLength = request.headers.get("content-length");
  if (contentLength) requestHeaders.set("content-length", contentLength);
  if (session) requestHeaders.set("authorization", `Bearer ${session}`);
  else requestHeaders.delete("authorization");
  // Next.js fills X-Forwarded-For with the socket address only when the header is missing.
  // Pass on just its last entry: the one added by the nearest proxy (or Next.js itself).
  const clientAddress = lastForwardedFor(request.headers.get("x-forwarded-for"));
  if (clientAddress) requestHeaders.set("x-forwarded-for", clientAddress);
  else requestHeaders.delete("x-forwarded-for");

  let upstream: Response;
  try {
    upstream = await fetch(target, {
      method: request.method,
      headers: requestHeaders,
      // Stream the body instead of buffering it: uploads can be hundreds of MB.
      body: hasBody ? request.body : undefined,
      redirect: "manual",
      cache: "no-store",
      ...(hasBody ? { duplex: "half" } : {}),
    } as RequestInit);
  } catch (error) {
    console.error("Backend request failed", { method: request.method, route, error });
    if (route === LOGOUT_PATH) {
      // Sign this browser out even when the API cannot be reached to revoke the token,
      // but tell the page that other devices are still signed in.
      return withSessionCookie(logoutNotRevoked(), request, null);
    }
    return Response.json({ detail: "Không kết nối được máy chủ API" }, { status: 502 });
  }

  if (route === LOGOUT_PATH) {
    // Drop the cookie in every case. An expired token (401) needs no revocation.
    const revoked = upstream.ok || upstream.status === 401;
    return withSessionCookie(
      revoked ? new NextResponse(null, { status: 204 }) : logoutNotRevoked(),
      request,
      null,
    );
  }

  if (AUTH_ISSUING_PATHS.has(route) && upstream.ok) {
    // The token stays in the httpOnly cookie; the page only gets the user.
    const { access_token: token, ...body } = await upstream.json();
    return withSessionCookie(
      NextResponse.json(body, { status: upstream.status }),
      request,
      typeof token === "string" ? token : null,
    );
  }

  const responseHeaders = new Headers(upstream.headers);
  for (const header of HOP_BY_HOP_HEADERS) responseHeaders.delete(header);
  for (const header of HIDDEN_RESPONSE_HEADERS) responseHeaders.delete(header);
  responseHeaders.set("cache-control", "no-store");
  const response = new NextResponse(upstream.body, {
    status: upstream.status,
    statusText: upstream.statusText,
    headers: responseHeaders,
  });
  return upstream.status === 401 && session ? withSessionCookie(response, request, null) : response;
}

export const GET = proxy;
export const POST = proxy;
export const DELETE = proxy;
