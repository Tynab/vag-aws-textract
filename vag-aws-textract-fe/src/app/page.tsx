"use client";

import { useCallback, useEffect, useState } from "react";
import { LoaderCircle } from "lucide-react";
import { AuthScreen } from "@/components/auth-screen";
import { Dashboard } from "@/components/dashboard";
import { api, Limits, User } from "@/lib/api";

const DEFAULT_LIMITS: Limits = {
  max_upload_mb: 200,
  max_image_mb: 10,
  max_document_pages: 500,
  allow_registration: true,
};

export default function Home() {
  // undefined while the session is being checked, null when signed out.
  const [user, setUser] = useState<User | null | undefined>(undefined);
  const [limits, setLimits] = useState<Limits>(DEFAULT_LIMITS);
  const [expired, setExpired] = useState(false);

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
    setExpired(false);
    setUser(value);
  }, []);
  const signedOut = useCallback((sessionExpired: boolean) => {
    setExpired(sessionExpired);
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
      expired={expired}
      onSuccess={signedIn}
    />
  );
}
