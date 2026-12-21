"use client";

import { useCallback, useEffect, useState } from "react";
import { LoaderCircle } from "lucide-react";
import { AuthScreen } from "@/components/auth-screen";
import { Dashboard, SignOut } from "@/components/dashboard";
import { api, Limits, User } from "@/lib/api";

const DEFAULT_LIMITS: Limits = {
  max_upload_mb: 200,
  max_image_mb: 10,
  max_document_pages: 500,
  allow_registration: true,
};

const SIGN_OUT_NOTICES: Record<SignOut, string | null> = {
  expired: "Phiên đăng nhập đã hết hạn. Hãy đăng nhập lại.",
  "signed-out": "Đã đăng xuất trên mọi thiết bị.",
  "signed-out-locally":
    "Đã đăng xuất trên trình duyệt này, nhưng máy chủ chưa kết thúc phiên trên các thiết bị " +
    "khác. Hãy đăng nhập rồi đăng xuất lại khi máy chủ hoạt động.",
};

export default function Home() {
  // undefined while the session is being checked, null when signed out.
  const [user, setUser] = useState<User | null | undefined>(undefined);
  const [limits, setLimits] = useState<Limits>(DEFAULT_LIMITS);
  const [notice, setNotice] = useState<string | null>(null);

  useEffect(() => {
    let active = true;
    api
      .me()
      .then((value) => active && setUser(value))
      .catch(() => active && setUser(null));
    api
      .limits()
      .then((value) => active && setLimits(value))
      .catch(() => undefined);
    return () => {
      active = false;
    };
  }, []);

  const signedIn = useCallback((value: User) => {
    setNotice(null);
    setUser(value);
  }, []);
  const signedOut = useCallback((reason: SignOut) => {
    setNotice(SIGN_OUT_NOTICES[reason]);
    setUser(null);
  }, []);

  if (user === undefined) {
    return (
      <main className="loading-screen" aria-busy="true">
        <LoaderCircle className="spin" aria-hidden />
        <span>Đang kiểm tra phiên đăng nhập…</span>
      </main>
    );
  }
  return user ? (
    <Dashboard user={user} limits={limits} onSignedOut={signedOut} />
  ) : (
    <AuthScreen
      allowRegistration={limits.allow_registration}
      notice={notice}
      onSuccess={signedIn}
    />
  );
}
