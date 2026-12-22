import { useState, type FormEvent, type ReactNode } from "react";
import { getToken, installAuthFetch, login } from "../auth";
import { Icon } from "./ui";

installAuthFetch();

const FONT = "Inter, system-ui, sans-serif";

export function PasswordGate({ children }: { children: ReactNode }) {
  const [unlocked, setUnlocked] = useState(() => !!getToken());
  const [password, setPassword] = useState("");
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);

  if (unlocked) return <>{children}</>;

  async function submit(e: FormEvent) {
    e.preventDefault();
    if (!password || busy) return;
    setBusy(true);
    setError(null);
    try {
      await login(password);
      setUnlocked(true);
    } catch (err) {
      setError(err instanceof Error ? err.message : "Login failed.");
      setPassword("");
    } finally {
      setBusy(false);
    }
  }

  const disabled = busy || !password;

  return (
    <div
      style={{
        minHeight: "100vh",
        display: "grid",
        placeItems: "center",
        padding: 24,
        fontFamily: FONT,
        color: "#e8eaf0",
        position: "relative",
        overflow: "hidden",
        background: "radial-gradient(1200px 700px at 15% 0%, #1a1636 0%, transparent 55%), radial-gradient(1000px 600px at 100% 100%, #0f2a2a 0%, transparent 50%), #080a12",
      }}
    >
      {/* Ambient glow orbs */}
      <div aria-hidden style={{ position: "absolute", top: "-12%", left: "-6%", width: 520, height: 520, borderRadius: "50%", background: "radial-gradient(circle, rgba(99,76,235,0.35), transparent 65%)", filter: "blur(20px)", pointerEvents: "none" }} />
      <div aria-hidden style={{ position: "absolute", bottom: "-18%", right: "-8%", width: 560, height: 560, borderRadius: "50%", background: "radial-gradient(circle, rgba(18,160,113,0.28), transparent 65%)", filter: "blur(20px)", pointerEvents: "none" }} />

      <form
        onSubmit={submit}
        style={{
          position: "relative",
          width: "100%",
          maxWidth: 420,
          background: "rgba(20,22,32,0.72)",
          backdropFilter: "blur(18px)",
          WebkitBackdropFilter: "blur(18px)",
          border: "1px solid rgba(255,255,255,0.08)",
          borderRadius: 20,
          padding: "40px 36px 28px",
          display: "flex",
          flexDirection: "column",
          alignItems: "center",
          gap: 0,
          boxShadow: "0 30px 80px -20px rgba(0,0,0,0.7)",
        }}
      >
        {/* Logo tile */}
        <div
          style={{
            width: 72,
            height: 72,
            borderRadius: 18,
            display: "grid",
            placeItems: "center",
            background: "linear-gradient(145deg,#6a5cf0,#4f3fe0)",
            boxShadow: "0 12px 30px -6px rgba(99,76,235,0.6)",
            color: "#fff",
            marginBottom: 20,
          }}
        >
          <Icon name="database" size={34} />
        </div>

        <h1 style={{ margin: 0, fontSize: 30, fontWeight: 800, letterSpacing: "-0.01em" }}>CSG Multi Agents</h1>
        <p style={{ margin: "10px 0 28px", fontSize: 15, color: "#9aa3b2" }}>Enter the password to continue.</p>

        <div style={{ position: "relative", width: "100%" }}>
          <span style={{ position: "absolute", left: 16, top: "50%", transform: "translateY(-50%)", color: "#8089a0", display: "grid", placeItems: "center", pointerEvents: "none" }}>
            <Icon name="lock" size={18} />
          </span>
          <input
            type="password"
            autoFocus
            autoComplete="current-password"
            placeholder="Password"
            value={password}
            onChange={(e) => setPassword(e.target.value)}
            aria-invalid={!!error}
            onFocus={(e) => (e.currentTarget.style.borderColor = error ? "#e5484d" : "#6a5cf0")}
            onBlur={(e) => (e.currentTarget.style.borderColor = error ? "#e5484d" : "rgba(255,255,255,0.1)")}
            style={{
              width: "100%",
              padding: "15px 16px 15px 46px",
              borderRadius: 12,
              fontSize: 15,
              background: "rgba(10,12,20,0.6)",
              color: "inherit",
              border: `1px solid ${error ? "#e5484d" : "rgba(255,255,255,0.1)"}`,
              outline: "none",
              transition: "border-color 0.15s ease",
            }}
          />
        </div>

        {error && <div role="alert" style={{ alignSelf: "flex-start", color: "#ff6369", fontSize: 13, marginTop: 10 }}>{error}</div>}

        <button
          type="submit"
          disabled={disabled}
          style={{
            width: "100%",
            marginTop: 18,
            padding: "15px 16px",
            borderRadius: 12,
            border: "none",
            fontSize: 16,
            fontWeight: 700,
            display: "inline-flex",
            alignItems: "center",
            justifyContent: "center",
            gap: 10,
            background: "linear-gradient(145deg,#6a5cf0,#4f3fe0)",
            color: "#fff",
            cursor: disabled ? "not-allowed" : "pointer",
            opacity: disabled ? 0.55 : 1,
            boxShadow: disabled ? "none" : "0 12px 28px -8px rgba(99,76,235,0.7)",
            transition: "opacity 0.15s ease, box-shadow 0.15s ease",
          }}
        >
          {busy ? "Checking…" : "Unlock"}
          {!busy && <Icon name="arrowRight" size={18} />}
        </button>

        {/* Divider tagline */}
        <div style={{ display: "flex", alignItems: "center", gap: 14, width: "100%", marginTop: 26 }}>
          <span style={{ flex: 1, height: 1, background: "linear-gradient(90deg, transparent, rgba(255,255,255,0.14))" }} />
          <span style={{ fontSize: 13, fontWeight: 600, whiteSpace: "nowrap" }}>
            <span style={{ color: "#23c08b" }}>One dashboard.</span> <span style={{ color: "#8b7cf6" }}>Every agent.</span>
          </span>
          <span style={{ flex: 1, height: 1, background: "linear-gradient(90deg, rgba(255,255,255,0.14), transparent)" }} />
        </div>
      </form>
    </div>
  );
}
