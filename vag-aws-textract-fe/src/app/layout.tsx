import type { Metadata } from "next";
import { connection } from "next/server";
import "./globals.css";

export const metadata: Metadata = {
  title: "LegalSight VAG",
  description: "Tra cứu tài liệu pháp lý dạng ảnh với AWS Textract và OpenAI",
};

export default async function RootLayout({ children }: Readonly<{ children: React.ReactNode }>) {
  // Render per request: the CSP nonce is new for every page view.
  await connection();
  return (
    <html lang="vi">
      <body>{children}</body>
    </html>
  );
}
