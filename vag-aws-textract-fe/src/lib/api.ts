export type DocumentStatus =
  | "uploaded"
  | "textract_submitted"
  | "textract_processing"
  | "indexing"
  | "ready"
  | "failed"
  | "deleting";

export type DocumentItem = {
  id: string;
  matter_code: string | null;
  title: string;
  filename: string;
  content_type: string;
  size_bytes: number;
  status: DocumentStatus;
  page_count: number | null;
  chunk_count: number | null;
  error_message: string | null;
  created_at: string;
  updated_at: string;
  locked: boolean;
};
export type User = { id: string; email: string; full_name: string };
export type Citation = { document_id: string; title: string; page: number; score: number };
export type Answer = { answer: string; citations: Citation[] };
export type Limits = {
  max_upload_mb: number;
  max_image_mb: number;
  max_document_pages: number;
  allow_registration: boolean;
};

export const PROCESSING: ReadonlySet<DocumentStatus> = new Set([
  "uploaded",
  "textract_submitted",
  "textract_processing",
  "indexing",
]);

export class ApiError extends Error {
  constructor(
    message: string,
    readonly status: number,
  ) {
    super(message);
  }
}

/** FastAPI returns either a string or a list of validation errors in `detail`. */
export function errorDetail(detail: unknown): string | undefined {
  if (typeof detail === "string") return detail;
  if (Array.isArray(detail)) {
    const messages = detail
      .map((item) => (item && typeof item === "object" && "msg" in item ? String(item.msg) : ""))
      .filter(Boolean);
    return messages.length ? messages.join("; ") : undefined;
  }
  return undefined;
}

function failure(status: number, payload: unknown): ApiError {
  const detail =
    payload && typeof payload === "object" && "detail" in payload ? payload.detail : undefined;
  const fallback =
    status === 413
      ? "Tệp vượt quá dung lượng cho phép"
      : status >= 500
        ? "Máy chủ đang gặp sự cố, hãy thử lại sau"
        : `Yêu cầu thất bại (${status})`;
  return new ApiError(errorDetail(detail) ?? fallback, status);
}

/**
 * Calls the backend through the Next.js proxy. The session lives in an httpOnly cookie that
 * the proxy turns into an Authorization header, so no token is readable from JavaScript.
 */
export async function request<T>(path: string, init: RequestInit = {}): Promise<T> {
  const headers = new Headers(init.headers);
  if (typeof init.body === "string") headers.set("Content-Type", "application/json");
  const response = await fetch(`/api/v1${path}`, { ...init, headers, credentials: "same-origin" });
  if (!response.ok) throw failure(response.status, await response.json().catch(() => null));
  return response.status === 204 ? (undefined as T) : ((await response.json()) as T);
}

/** Upload with progress events, which fetch() cannot report for request bodies. */
export function uploadDocument(
  data: FormData,
  onProgress: (fraction: number) => void,
): Promise<DocumentItem> {
  return new Promise((resolve, reject) => {
    const xhr = new XMLHttpRequest();
    xhr.open("POST", "/api/v1/documents");
    xhr.responseType = "json";
    xhr.upload.onprogress = (event) => {
      if (event.lengthComputable) onProgress(event.loaded / event.total);
    };
    xhr.onload = () =>
      xhr.status >= 200 && xhr.status < 300
        ? resolve(xhr.response as DocumentItem)
        : reject(failure(xhr.status, xhr.response));
    xhr.onerror = () => reject(new ApiError("Mất kết nối khi tải tệp lên", 0));
    xhr.send(data);
  });
}

const json = (body: unknown): RequestInit => ({ method: "POST", body: JSON.stringify(body) });

export const api = {
  limits: () => request<Limits>("/config"),
  me: () => request<User>("/auth/me"),
  login: (email: string, password: string) =>
    request<{ user: User }>("/auth/login", json({ email, password })),
  register: (full_name: string, email: string, password: string) =>
    request<{ user: User }>("/auth/register", json({ full_name, email, password })),
  logout: () => request<void>("/auth/logout", { method: "POST" }),
  documents: () => request<DocumentItem[]>("/documents"),
  remove: (id: string) => request<void>(`/documents/${id}`, { method: "DELETE" }),
  reprocess: (id: string) =>
    request<DocumentItem>(`/documents/${id}/reprocess`, { method: "POST" }),
  download: (id: string) =>
    request<{ url: string }>(`/documents/${id}/download?inline=true`).then((r) => r.url),
  pageImage: (id: string, page: number) =>
    request<{ url: string }>(`/documents/${id}/pages/${page}`).then((r) => r.url),
  ask: (question: string, matterCode: string, documentIds: string[]) =>
    request<Answer>(
      "/query",
      json({ question, matter_code: matterCode || null, document_ids: documentIds, top_k: 6 }),
    ),
};

export function formatSize(bytes: number): string {
  if (bytes < 1024 * 1024) return `${Math.max(1, Math.round(bytes / 1024))} KB`;
  return `${(bytes / 1024 / 1024).toFixed(1).replace(".", ",")} MB`;
}
