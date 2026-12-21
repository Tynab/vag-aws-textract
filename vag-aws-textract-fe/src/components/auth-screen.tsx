"use client";

import { FormEvent, useState } from "react";
import { Check, LoaderCircle, Scale } from "lucide-react";
import { api, User } from "@/lib/api";

type Props = {
  allowRegistration: boolean;
  expired: boolean;
  onSuccess: (user: User) => void;
};

export function AuthScreen({ allowRegistration, expired, onSuccess }: Props) {
  const [registering, setRegistering] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const register = registering && allowRegistration;

  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const form = new FormData(event.currentTarget);
    const email = String(form.get("email") ?? "").trim();
    const password = String(form.get("password") ?? "");
    setBusy(true);
    setError("");
    try {
      const result = register
        ? await api.register(String(form.get("full_name") ?? "").trim(), email, password)
        : await api.login(email, password);
      onSuccess(result.user);
    } catch (err) {
      setError(err instanceof Error ? err.message : "Có lỗi xảy ra");
    } finally {
      setBusy(false);
    }
  }

  return (
    <main className="auth-shell">
      <section className="auth-story">
        <div className="brand">
          <Scale size={24} aria-hidden />
          <span>LegalSight</span>
        </div>
        <p className="eyebrow">VISUAL AUGMENTED GENERATION</p>
        <h1>
          Đọc hồ sơ pháp lý
          <br />
          như một chuyên viên.
        </h1>
        <p>
          Textract nhận dạng tài liệu scan. OpenAI đối chiếu nội dung với ảnh gốc. Pinecone đưa đúng
          trang cần đọc.
        </p>
        <div className="trust">
          <Check size={16} aria-hidden /> Dữ liệu tách biệt theo từng tài khoản
        </div>
      </section>
      <section className="auth-panel">
        <form className="auth-card" onSubmit={submit}>
          <div className="mark">
            <Scale aria-hidden />
          </div>
          <h2>{register ? "Tạo không gian làm việc" : "Chào mừng trở lại"}</h2>
          <p>
            {register
              ? "Bắt đầu xây dựng kho tri thức pháp lý."
              : "Đăng nhập vào kho hồ sơ của bạn."}
          </p>
          {expired && !error && (
            <div className="notice" role="status">
              Phiên đăng nhập đã hết hạn. Hãy đăng nhập lại.
            </div>
          )}
          {register && (
            <label>
              Họ và tên
              <input name="full_name" required minLength={2} maxLength={160} autoComplete="name" />
            </label>
          )}
          <label>
            Email
            <input name="email" type="email" required autoComplete="email" />
          </label>
          <label>
            Mật khẩu
            <input
              name="password"
              type="password"
              required
              minLength={register ? 8 : 1}
              maxLength={128}
              autoComplete={register ? "new-password" : "current-password"}
            />
          </label>
          {error && (
            <div className="error" role="alert">
              {error}
            </div>
          )}
          <button className="primary" disabled={busy}>
            {busy && <LoaderCircle className="spin" aria-hidden />}
            {register ? "Tạo tài khoản" : "Đăng nhập"}
          </button>
          {allowRegistration && (
            <button
              type="button"
              className="link"
              onClick={() => {
                setRegistering(!registering);
                setError("");
              }}
            >
              {register ? "Đã có tài khoản? Đăng nhập" : "Chưa có tài khoản? Đăng ký"}
            </button>
          )}
        </form>
      </section>
    </main>
  );
}
