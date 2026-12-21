import { LoaderCircle } from "lucide-react";
import { DocumentStatus, PROCESSING } from "@/lib/api";

export const STATUS_LABELS: Record<DocumentStatus, string> = {
  uploaded: "Đang tải lên",
  textract_submitted: "Chờ OCR",
  textract_processing: "Đang đọc OCR",
  indexing: "Đang lập chỉ mục",
  ready: "Sẵn sàng",
  failed: "Lỗi",
  deleting: "Đang xoá",
};

export function StatusBadge({ value }: { value: DocumentStatus }) {
  return (
    <span className={`status ${value}`}>
      {(PROCESSING.has(value) || value === "deleting") && (
        <LoaderCircle className="spin" aria-hidden />
      )}
      {STATUS_LABELS[value] ?? value}
    </span>
  );
}
