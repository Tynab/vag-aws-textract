"use client";

import { ChangeEvent, FormEvent, useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  BookOpen,
  ExternalLink,
  FileText,
  LoaderCircle,
  LogOut,
  MessageSquareText,
  RotateCcw,
  Scale,
  Trash2,
  UploadCloud,
} from "lucide-react";
import {
  Answer,
  api,
  ApiError,
  Citation,
  DocumentItem,
  formatSize,
  Limits,
  PROCESSING,
  uploadDocument,
  User,
} from "@/lib/api";
import { PagePreview, Preview } from "./page-preview";
import { StatusBadge } from "./status-badge";

type Notice = { kind: "info" | "error"; text: string } | null;
/** Why the dashboard closed: the session ran out, or the user signed out (fully or not). */
export type SignOut = "expired" | "signed-out" | "signed-out-locally";
type Props = { user: User; limits: Limits; onSignedOut: (reason: SignOut) => void };

const ACCEPT = ".pdf,.png,.jpg,.jpeg,.tif,.tiff,application/pdf,image/png,image/jpeg,image/tiff";

/** Size limit for a file as the backend applies it (Textract caps PNG/JPEG at 10 MB). */
function fileLimitMb(file: File, limits: Limits): number {
  const isPhoto = /\.(png|jpe?g)$/i.test(file.name) || /image\/(png|jpeg)/.test(file.type);
  return isPhoto ? Math.min(limits.max_image_mb, limits.max_upload_mb) : limits.max_upload_mb;
}

export function Dashboard({ user, limits, onSignedOut }: Props) {
  const [documents, setDocuments] = useState<DocumentItem[]>([]);
  const [loaded, setLoaded] = useState(false);
  const [selected, setSelected] = useState<string[]>([]);
  const [notice, setNotice] = useState<Notice>(null);
  const [file, setFile] = useState<File | null>(null);
  const [progress, setProgress] = useState<number | null>(null);
  const [asking, setAsking] = useState(false);
  const [answer, setAnswer] = useState<Answer | null>(null);
  const [pending, setPending] = useState<Set<string>>(new Set());
  const [preview, setPreview] = useState<Preview | null>(null);

  const fail = useCallback(
    (error: unknown, fallback: string) => {
      if (error instanceof ApiError && error.status === 401) {
        onSignedOut("expired");
        return;
      }
      setNotice({ kind: "error", text: error instanceof Error ? error.message : fallback });
    },
    [onSignedOut],
  );

  // Each list request gets a number; only the newest one may update the screen, so a slow
  // poll that answers after an upload or a delete cannot bring back an older list.
  const loadCount = useRef(0);
  const load = useCallback(async () => {
    const mine = ++loadCount.current;
    try {
      const items = await api.documents();
      if (mine !== loadCount.current) return;
      setDocuments(items);
      // Drop selections that are gone or no longer ready.
      const ready = new Set(items.filter((item) => item.status === "ready").map((item) => item.id));
      setSelected((current) => current.filter((id) => ready.has(id)));
      setLoaded(true);
    } catch (error) {
      if (mine === loadCount.current) fail(error, "Không tải được danh sách tài liệu");
    }
  }, [fail]);

  useEffect(() => {
    const timer = window.setTimeout(() => void load(), 0);
    return () => window.clearTimeout(timer);
  }, [load]);

  // A running delete (locked) also ends with the document gone, so keep polling for it.
  const processing = documents.some(
    (item) => PROCESSING.has(item.status) || (item.status === "deleting" && item.locked),
  );
  useEffect(() => {
    if (!processing) return;
    const timer = window.setInterval(() => void load(), 5000);
    return () => window.clearInterval(timer);
  }, [processing, load]);

  const matterCodes = useMemo(
    () => [...new Set(documents.map((item) => item.matter_code).filter(Boolean))] as string[],
    [documents],
  );
  const titles = useMemo(
    () => new Map(documents.map((item) => [item.id, item.title])),
    [documents],
  );

  function chooseFile(event: ChangeEvent<HTMLInputElement>) {
    const chosen = event.target.files?.[0] ?? null;
    setNotice(null);
    if (chosen && chosen.size > fileLimitMb(chosen, limits) * 1024 * 1024) {
      setNotice({
        kind: "error",
        text: `Tệp ${chosen.name} vượt quá ${fileLimitMb(chosen, limits)} MB.`,
      });
      event.target.value = "";
      setFile(null);
      return;
    }
    setFile(chosen);
  }

  async function upload(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const form = event.currentTarget;
    if (!file) {
      setNotice({ kind: "error", text: "Hãy chọn tệp cần tải lên." });
      return;
    }
    const data = new FormData(form);
    setProgress(0);
    setNotice(null);
    try {
      await uploadDocument(data, setProgress);
      form.reset();
      setFile(null);
      await load();
      setNotice({ kind: "info", text: "Đã gửi tài liệu sang Textract. Hệ thống sẽ xử lý nền." });
    } catch (error) {
      fail(error, "Tải lên thất bại");
      await load();
    } finally {
      setProgress(null);
    }
  }

  async function act(id: string, action: () => Promise<unknown>, fallback: string) {
    setPending((current) => new Set(current).add(id));
    try {
      await action();
      await load();
    } catch (error) {
      fail(error, fallback);
    } finally {
      setPending((current) => {
        const next = new Set(current);
        next.delete(id);
        return next;
      });
    }
  }

  function remove(doc: DocumentItem) {
    if (!window.confirm(`Xoá "${doc.title}" cùng tệp gốc, ảnh trang và chỉ mục tìm kiếm?`)) return;
    void act(doc.id, () => api.remove(doc.id), "Không xoá được tài liệu");
  }

  function reprocess(doc: DocumentItem) {
    const pages = doc.page_count ? `${doc.page_count} trang` : "tài liệu";
    const question =
      `Lập chỉ mục lại ${pages}? Kết quả Textract cũ được dùng lại nếu còn hạn; ` +
      "nếu không, hệ thống chạy lại Textract và tính phí.";
    if (!window.confirm(question)) return;
    void act(doc.id, () => api.reprocess(doc.id), "Không xử lý lại được tài liệu");
  }

  async function openOriginal(doc: DocumentItem) {
    // Open the tab during the click; browsers block pop-ups opened after an await.
    const tab = window.open("", "_blank");
    try {
      const url = await api.download(doc.id);
      if (tab) {
        tab.opener = null;
        tab.location.href = url;
      } else {
        window.location.assign(url);
      }
    } catch (error) {
      tab?.close();
      fail(error, "Không mở được tệp gốc");
    }
  }

  async function showPage(citation: Citation) {
    setPreview({ ...citation, url: null, error: null });
    try {
      const url = await api.pageImage(citation.document_id, citation.page);
      setPreview((current) =>
        current?.document_id === citation.document_id && current.page === citation.page
          ? { ...current, url }
          : current,
      );
    } catch (error) {
      if (error instanceof ApiError && error.status === 401) return fail(error, "");
      const message = error instanceof Error ? error.message : "Không mở được ảnh trang";
      setPreview((current) =>
        current?.document_id === citation.document_id && current.page === citation.page
          ? { ...current, error: message }
          : current,
      );
    }
  }

  async function ask(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const form = new FormData(event.currentTarget);
    setAsking(true);
    setAnswer(null);
    setNotice(null);
    try {
      setAnswer(
        await api.ask(
          String(form.get("question") ?? "").trim(),
          String(form.get("matter_code") ?? "").trim(),
          selected,
        ),
      );
    } catch (error) {
      fail(error, "Không thể truy vấn");
    } finally {
      setAsking(false);
    }
  }

  async function logout() {
    // The browser is signed out either way; say so when the server could not end the
    // session on other devices.
    try {
      await api.logout();
      onSignedOut("signed-out");
    } catch {
      onSignedOut("signed-out-locally");
    }
  }

  const uploading = progress !== null;
  return (
    <main className="app-shell">
      <aside>
        <div className="brand">
          <Scale size={23} aria-hidden />
          <span>LegalSight</span>
        </div>
        <nav aria-label="Điều hướng">
          <a href="#documents">
            <BookOpen aria-hidden />
            Kho tri thức
          </a>
          <a href="#ask">
            <MessageSquareText aria-hidden />
            Tra cứu VAG
          </a>
        </nav>
        <div className="profile">
          <div className="avatar" aria-hidden>
            {user.full_name.charAt(0).toUpperCase()}
          </div>
          <div>
            <strong>{user.full_name}</strong>
            <small>{user.email}</small>
          </div>
          <button
            type="button"
            title="Đăng xuất trên mọi thiết bị"
            aria-label="Đăng xuất trên mọi thiết bị"
            onClick={logout}
          >
            <LogOut aria-hidden />
          </button>
        </div>
      </aside>
      <div className="workspace">
        <header>
          <div>
            <p className="eyebrow">LEGAL KNOWLEDGE WORKSPACE</p>
            <h1>Kho tài liệu pháp lý</h1>
          </div>
          <span className="secure">AWS · S3 · Textract</span>
        </header>
        {notice && (
          <div
            className={notice.kind === "error" ? "error banner" : "notice"}
            role={notice.kind === "error" ? "alert" : "status"}
          >
            {notice.text}
            <button
              type="button"
              className="dismiss"
              aria-label="Đóng thông báo"
              onClick={() => setNotice(null)}
            >
              ×
            </button>
          </div>
        )}
        <div className="grid">
          <section className="card upload-card" aria-labelledby="upload-title">
            <div className="section-title">
              <UploadCloud aria-hidden />
              <div>
                <h2 id="upload-title">Nạp tài liệu</h2>
                <p>PDF scan, PNG, JPEG hoặc TIFF</p>
              </div>
            </div>
            <form onSubmit={upload}>
              <label>
                Tiêu đề tài liệu
                <input
                  name="title"
                  required
                  minLength={2}
                  maxLength={255}
                  placeholder="Ví dụ: Nghị định 130/2025/NĐ-CP"
                />
              </label>
              <label>
                <span className="label-text">
                  Mã hồ sơ / vụ việc <span>(không bắt buộc)</span>
                </span>
                <input
                  name="matter_code"
                  maxLength={120}
                  list="matter-codes"
                  placeholder="Ví dụ: HS-2026-014"
                />
              </label>
              <label className={`drop${file ? " chosen" : ""}`}>
                <FileText aria-hidden />
                <span>{file ? file.name : "Chọn tài liệu từ máy"}</span>
                <small>
                  {file
                    ? formatSize(file.size)
                    : `PDF/TIFF tối đa ${limits.max_upload_mb} MB và ${limits.max_document_pages} trang; ảnh PNG/JPEG tối đa ${limits.max_image_mb} MB`}
                </small>
                <input name="file" type="file" accept={ACCEPT} required onChange={chooseFile} />
              </label>
              {uploading && (
                <progress
                  value={progress ?? 0}
                  max={1}
                  aria-label="Tiến độ tải lên"
                  className="upload-progress"
                />
              )}
              <button className="primary" disabled={uploading}>
                {uploading ? (
                  <LoaderCircle className="spin" aria-hidden />
                ) : (
                  <UploadCloud aria-hidden />
                )}
                {uploading && progress !== null && progress < 1
                  ? `Đang tải lên ${Math.round(progress * 100)}%`
                  : uploading
                    ? "Đang gửi sang Textract…"
                    : "Tải lên và xử lý"}
              </button>
            </form>
          </section>
          <section className="card documents-card" id="documents" aria-labelledby="docs-title">
            <div className="section-title">
              <BookOpen aria-hidden />
              <div>
                <h2 id="docs-title">Tài liệu đã nạp</h2>
                <p>
                  {documents.length} tài liệu · chọn tài liệu đã sẵn sàng để giới hạn phạm vi hỏi
                </p>
              </div>
            </div>
            <div className="document-list">
              {!loaded && <div className="empty">Đang tải…</div>}
              {loaded && documents.length === 0 && (
                <div className="empty">Chưa có tài liệu nào. Hãy nạp tài liệu đầu tiên.</div>
              )}
              {documents.map((doc) => {
                const busy = pending.has(doc.id);
                const checked = selected.includes(doc.id);
                return (
                  <article key={doc.id} className={checked ? "selected" : ""}>
                    <input
                      type="checkbox"
                      aria-label={`Chọn ${doc.title}`}
                      disabled={doc.status !== "ready"}
                      checked={checked}
                      onChange={(event) =>
                        setSelected((current) =>
                          event.target.checked
                            ? [...current, doc.id]
                            : current.filter((id) => id !== doc.id),
                        )
                      }
                    />
                    <FileText className="file-icon" aria-hidden />
                    <div className="doc-info">
                      <strong title={doc.title}>{doc.title}</strong>
                      <small>
                        {doc.matter_code || "Không mã hồ sơ"} · {formatSize(doc.size_bytes)}
                        {doc.page_count ? ` · ${doc.page_count} trang` : ""}
                      </small>
                      {doc.error_message && <em title={doc.error_message}>{doc.error_message}</em>}
                    </div>
                    <StatusBadge value={doc.status} />
                    <div className="row-actions">
                      <button
                        type="button"
                        className="icon-button"
                        title="Mở tệp gốc"
                        aria-label={`Mở tệp gốc ${doc.title}`}
                        disabled={doc.status === "uploaded"}
                        onClick={() => void openOriginal(doc)}
                      >
                        <ExternalLink aria-hidden />
                      </button>
                      {(doc.status === "failed" || doc.status === "ready") && (
                        <button
                          type="button"
                          className="icon-button"
                          title="Xử lý lại"
                          aria-label={`Xử lý lại ${doc.title}`}
                          disabled={busy || doc.locked}
                          onClick={() => reprocess(doc)}
                        >
                          <RotateCcw aria-hidden />
                        </button>
                      )}
                      <button
                        type="button"
                        className="icon-button danger"
                        title={doc.locked ? "Đang xử lý, chưa xoá được" : "Xoá"}
                        aria-label={`Xoá ${doc.title}`}
                        disabled={busy || doc.locked}
                        onClick={() => remove(doc)}
                      >
                        {busy ? (
                          <LoaderCircle className="spin" aria-hidden />
                        ) : (
                          <Trash2 aria-hidden />
                        )}
                      </button>
                    </div>
                  </article>
                );
              })}
            </div>
          </section>
        </div>
        <section className="card ask-card" id="ask" aria-labelledby="ask-title">
          <div className="section-title">
            <MessageSquareText aria-hidden />
            <div>
              <h2 id="ask-title">Tra cứu có đối chiếu ảnh gốc</h2>
              <p>
                {selected.length
                  ? `Chỉ hỏi trong ${selected.length} tài liệu đã chọn`
                  : "Hỏi trên toàn bộ tài liệu đã sẵn sàng"}{" "}
                · AI chỉ trả lời từ các nguồn đã lập chỉ mục
              </p>
            </div>
          </div>
          <form onSubmit={ask} className="ask-form">
            <label className="sr-only" htmlFor="question">
              Câu hỏi
            </label>
            <textarea
              id="question"
              name="question"
              required
              minLength={3}
              maxLength={4000}
              placeholder="Ví dụ: Nghị định này quy định thẩm quyền của cơ quan nào?"
            />
            <label className="sr-only" htmlFor="ask-matter">
              Mã hồ sơ
            </label>
            <input
              id="ask-matter"
              name="matter_code"
              maxLength={120}
              list="matter-codes"
              placeholder="Mã hồ sơ (tùy chọn)"
            />
            <button className="primary" disabled={asking}>
              {asking && <LoaderCircle className="spin" aria-hidden />}
              Phân tích
            </button>
          </form>
          <datalist id="matter-codes">
            {matterCodes.map((code) => (
              <option key={code} value={code} />
            ))}
          </datalist>
          {asking && (
            <p className="hint" role="status">
              Đang đọc các trang liên quan, việc này có thể mất khoảng một phút…
            </p>
          )}
          {answer && (
            <div className="answer" aria-live="polite">
              <p>{answer.answer}</p>
              {answer.citations.length > 0 && (
                <div className="citations">
                  {answer.citations.map((item) => (
                    <button
                      type="button"
                      key={`${item.document_id}-${item.page}`}
                      onClick={() => void showPage(item)}
                      title="Xem ảnh trang gốc"
                    >
                      {titles.get(item.document_id) ?? item.title} · trang {item.page}
                    </button>
                  ))}
                </div>
              )}
              <small>Kết quả hỗ trợ nghiên cứu, không thay thế tư vấn pháp lý.</small>
            </div>
          )}
        </section>
      </div>
      <PagePreview preview={preview} onClose={() => setPreview(null)} />
    </main>
  );
}
