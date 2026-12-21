"use client";

import { useEffect, useRef } from "react";
import { LoaderCircle, X } from "lucide-react";
import type { Citation } from "@/lib/api";

export type Preview = Citation & { url: string | null; error: string | null };

/** Shows the page image behind a citation in a modal dialog (Esc or the button closes it). */
export function PagePreview({
  preview,
  onClose,
}: {
  preview: Preview | null;
  onClose: () => void;
}) {
  const dialog = useRef<HTMLDialogElement>(null);

  useEffect(() => {
    const element = dialog.current;
    if (!element) return;
    if (preview && !element.open) element.showModal();
    if (!preview && element.open) element.close();
  }, [preview]);

  return (
    <dialog
      ref={dialog}
      className="page-preview"
      aria-labelledby="preview-title"
      onClose={onClose}
      onClick={(event) => event.target === dialog.current && onClose()}
    >
      {preview && (
        <div className="preview-body">
          <div className="preview-head">
            <h2 id="preview-title">
              {preview.title} · trang {preview.page}
            </h2>
            <button type="button" className="icon-button" aria-label="Đóng" onClick={onClose}>
              <X aria-hidden />
            </button>
          </div>
          {preview.error ? (
            <div className="error" role="alert">
              {preview.error}
            </div>
          ) : preview.url ? (
            // The image comes from a short-lived S3 link, so next/image optimisation does not apply.
            // eslint-disable-next-line @next/next/no-img-element
            <img src={preview.url} alt={`Ảnh trang ${preview.page} của ${preview.title}`} />
          ) : (
            <div className="preview-loading">
              <LoaderCircle className="spin" aria-hidden /> Đang mở ảnh trang…
            </div>
          )}
        </div>
      )}
    </dialog>
  );
}
