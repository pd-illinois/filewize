import type { AccountInfo } from "@azure/msal-browser";
import { useEffect, useRef, useState } from "react";

export function SignedInIdentity({ account, onSignOut }: {
  account: AccountInfo | null; onSignOut?: () => Promise<void>;
}) {
  const menu = useRef<HTMLDetailsElement>(null);
  const [photo, setPhoto] = useState("");
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const [theme, setTheme] = useState(() => typeof document !== "undefined"
    && document.documentElement.dataset.theme === "dark" ? "dark" : "light");
  const active = useRef(true);
  const photoRequest = useRef(0);
  useEffect(() => {
    active.current = true;
    function dismiss(event: PointerEvent) {
      if (event.target instanceof Node && !menu.current?.contains(event.target) && menu.current)
        menu.current.open = false;
    }
    document.addEventListener("pointerdown", dismiss);
    return () => { active.current = false; document.removeEventListener("pointerdown", dismiss); };
  }, []);
  useEffect(() => () => { if (photo) URL.revokeObjectURL(photo); }, [photo]);
  if (!account) return null;
  const name = account.name?.trim();
  const username = account.username?.trim();
  const initials = (name || username || "?").split(/\s+/).slice(0, 2).map((part) => part[0]).join("").toUpperCase();
  async function uploadPhoto(file: File | undefined) {
    const request = ++photoRequest.current;
    setError("");
    if (!file) return;
    if (!["image/png", "image/jpeg"].includes(file.type) || !file.size || file.size > 2 * 1024 * 1024) {
      setError("Choose a PNG or JPG profile photo up to 2 MB.");
      return;
    }
    const url = URL.createObjectURL(file);
    const image = new Image();
    image.onload = () => {
      if (active.current && request === photoRequest.current) setPhoto(url);
      else URL.revokeObjectURL(url);
    };
    image.onerror = () => {
      URL.revokeObjectURL(url);
      if (active.current && request === photoRequest.current)
        setError("This image could not be opened. Choose a valid PNG or JPG.");
    };
    image.src = url;
  }
  async function logout() {
    setBusy(true); setError("");
    try {
      if (!onSignOut) throw new Error("Sign-out is not configured.");
      await onSignOut();
    }
    catch { if (active.current) setError("Sign-out could not complete. Please try again."); }
    finally { if (active.current) setBusy(false); }
  }
  return <details ref={menu} className="signed-in profile-menu" onKeyDown={(event) => {
    if (event.key === "Escape" && menu.current) {
      menu.current.open = false; menu.current.querySelector("summary")?.focus();
    }
  }}>
    <summary aria-label={`User menu for ${name || username || "signed-in user"}`}>
      <span className="sr-only">Signed in</span>
      <span className="avatar" aria-hidden="true">
        {photo ? <img src={photo} alt="" /> : initials}
      </span>
      <strong>{name || username || "Your profile"}</strong>
    </summary>
    <div className="profile-dropdown">
      <p className="profile-email">{username || "Email is unavailable."}</p>
      {!name && !username && <p className="hint">Profile name and email are unavailable.</p>}
      <label>Profile picture
        <input type="file" accept=".png,.jpg,.jpeg,image/png,image/jpeg" onChange={(event) => {
          void uploadPhoto(event.currentTarget.files?.[0]); event.currentTarget.value = "";
        }} />
      </label>
      <p className="hint">Photo is used only in this browser session; it does not change your Microsoft profile.</p>
      {photo && <button className="text-button" type="button" onClick={() => {
        photoRequest.current += 1; setPhoto("");
      }}>Remove photo</button>}
      <label>Appearance
        <select value={theme} onChange={(event) => {
          setTheme(event.target.value); document.documentElement.dataset.theme = event.target.value;
        }}>
          <option value="light">Light mode</option>
          <option value="dark">Dark mode</option>
        </select>
      </label>
      {error && <p className="error" role="alert">{error}</p>}
      <button type="button" className="secondary" disabled={busy || !onSignOut}
        title={!onSignOut ? "Sign-out is unavailable." : undefined} onClick={() => void logout()}>
        {busy ? "Signing out..." : "Log out"}
      </button>
    </div>
  </details>;
}
