import { useEffect, useRef, useState } from "react";
import {
  attestationText, RepresentativeApiError,
  type RepresentativeApi, type RepresentativeStatus,
} from "./representativeApi";

export type PreparerDraft = { name: string; credential: string; code: string; attested: boolean };
export const emptyPreparer = (): PreparerDraft => ({ name: "", credential: "", code: "", attested: false });

const codeAlphabet = /^[A-Z2-7]{16}$/;
const normalizeCode = (value: string) => value.replace(/[\s-]/g, "").toUpperCase();

// Mirrors the backend limits so mistakes are caught before filing; the backend still decides.
export function preparerError(draft: PreparerDraft): string {
  if (draft.name.trim().length < 2 || draft.name.trim().length > 80)
    return "Enter the tax professional's full name (2 to 80 characters).";
  if (!/^[A-Za-z0-9-]{4,20}$/.test(draft.credential.trim()))
    return "Enter a professional credential or ID of 4 to 20 letters, numbers or dashes.";
  if (draft.code.trim() && !codeAlphabet.test(normalizeCode(draft.code)))
    return "The taxpayer's code has 16 characters, for example XXXX-XXXX-XXXX-XXXX. Check it or leave it blank.";
  if (!draft.attested) return "Confirm the tax professional's attestation to continue.";
  return "";
}

const codeResultText: Record<NonNullable<RepresentativeStatus["code_result"]>, string> = {
  accepted: "The taxpayer's authorization code was accepted.",
  not_provided: "No taxpayer authorization code was provided.",
  invalid: "The taxpayer's authorization code was not accepted.",
  expired: "The taxpayer's authorization code has expired.",
  locked: "The taxpayer's authorization code is locked after too many attempts.",
  unavailable: "The taxpayer's authorization code could not be checked right now.",
};

const errorText: Record<string, string> = {
  representative_already_recorded: "A different tax professional was already recorded for this filing.",
  attestation_version_mismatch: "The attestation wording changed. Reload this page to continue.",
  case_not_found: "We could not find this filing for your account.",
  authorization_issue_limit_reached: "No more codes can be created today. Try again tomorrow.",
  representative_authorization_unavailable: "Creating a code is not available in this demonstration right now.",
  dependency_unavailable: "This step is temporarily unavailable. Nothing was recorded. Try again.",
  representative_store_unavailable: "This step is temporarily unavailable. Nothing was recorded. Try again.",
};
const fallbackError = "That did not work and nothing was recorded. Try again.";
const describe = (cause: unknown) =>
  errorText[cause instanceof RepresentativeApiError ? cause.code : ""] ?? fallbackError;

export function PreparerFields({ value, onChange, disabled }: {
  value: PreparerDraft; onChange: (next: PreparerDraft) => void; disabled?: boolean;
}) {
  const set = (patch: Partial<PreparerDraft>) => onChange({ ...value, ...patch });
  return <fieldset disabled={disabled} className="preparer-fields">
    <legend>Tax professional details</legend>
    <p className="hint">Synthetic demonstration. Use a made-up name and ID, never real credentials.</p>
    <div className="form-grid">
      <label>Tax professional's full name
        <input value={value.name} maxLength={80} autoComplete="off" onChange={(e) => set({ name: e.target.value })} /></label>
      <label>Professional credential or ID
        <input value={value.credential} maxLength={20} autoComplete="off"
          onChange={(e) => set({ credential: e.target.value })} />
        <span className="hint">For example a CPA or preparer number. Demo values only.</span></label>
      <label className="full-width">Taxpayer's authorization code (optional)
        <input value={value.code} maxLength={24} autoComplete="off" spellCheck={false}
          onChange={(e) => set({ code: e.target.value })} />
        <span className="hint">The taxpayer can create this code below. Without it, the filing is recorded on the
          professional's attestation alone and an examiner reviews it.</span></label>
    </div>
    <label className="sample-confirmation"><input type="checkbox" checked={value.attested}
      onChange={(e) => set({ attested: e.target.checked })} />{attestationText}</label>
  </fieldset>;
}

// The code is held in component state only while it is on screen.
export function AuthorizeProfessional({ api }: { api: RepresentativeApi }) {
  const [code, setCode] = useState("");
  const [expires, setExpires] = useState("");
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const alive = useRef(true);
  useEffect(() => { alive.current = true; return () => { alive.current = false; }; }, []);

  async function create() {
    setBusy(true); setError("");
    try {
      const issued = await api.issueCode();
      if (!alive.current) return;
      setCode(issued.code); setExpires(new Date(issued.expires_at).toLocaleTimeString());
    } catch (cause) { if (alive.current) setError(describe(cause)); }
    finally { if (alive.current) setBusy(false); }
  }

  return <div className="authorize-professional">
    <h4>Taxpayer: authorize a tax professional</h4>
    <p className="hint">Create a one-time code and give it to your tax professional. It expires in 60 minutes,
      works once, and replaces any earlier code. It is not proof of your identity.</p>
    {error && <p className="error" role="alert">{error}</p>}
    {code && <div className="success" role="status">
      <p>Your code, shown once: <strong className="code">{code}</strong></p>
      <p className="hint">Expires at {expires}. Share it only with your tax professional.</p>
      <button type="button" className="secondary" onClick={() => setCode("")}>Hide code</button>
    </div>}
    <button type="button" className="secondary" disabled={busy} onClick={() => void create()}>
      {code ? "Create a new code" : "Create a code"}</button>
  </div>;
}

// Records the held preparer details once the case exists. A bad or unavailable code never
// blocks filing; it only leaves the filing on the attestation-only route.
export function RepresentativeResult({ api, caseId, draft }: {
  api: RepresentativeApi; caseId: string; draft: PreparerDraft;
}) {
  const [status, setStatus] = useState<RepresentativeStatus>();
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const [retryCode, setRetryCode] = useState("");
  const [codeError, setCodeError] = useState("");
  const alive = useRef(true);

  async function submit(code: string) {
    setBusy(true); setError("");
    try {
      const result = await api.record(caseId, {
        preparer_name: draft.name.trim(), credential_ref: draft.credential.trim(),
        authorization_code: code.trim() || undefined,
      });
      if (alive.current) setStatus(result);
    } catch (cause) { if (alive.current) setError(describe(cause)); }
    finally { if (alive.current) setBusy(false); }
  }

  useEffect(() => {
    alive.current = true;
    void submit(draft.code);
    return () => { alive.current = false; };
    // Recorded once per filed case; retries are explicit button presses.
  }, [api, caseId]);

  function retry() {
    if (retryCode.trim() && !codeAlphabet.test(normalizeCode(retryCode))) {
      setCodeError("The code has 16 characters, for example XXXX-XXXX-XXXX-XXXX."); return;
    }
    setCodeError(""); const next = retryCode; setRetryCode("");
    void submit(next);
  }

  const canRetryCode = status && status.route === "attested_only"
    && (status.code_result === "invalid" || status.code_result === "not_provided" || status.code_result === "expired")
    && status.code_attempts_remaining !== 0;

  return <section className="panel verification" aria-labelledby="representative-title">
    <div className="panel-title">
      <h2 id="representative-title">Filing through a tax professional</h2>
      <p>This is a different route from your own live camera check. It does not prove the taxpayer's identity.</p>
    </div>
    {busy && !status && <p role="status">Recording the tax professional&hellip;</p>}
    {error && <div className="error" role="alert">
      <p>{error}</p>
      <button type="button" disabled={busy} onClick={() => void submit(draft.code)}>Try again</button>
    </div>}
    {status && <div role="status">
      <p><strong>Tax professional:</strong> {status.preparer_name} ({status.credential_ref})</p>
      <p><strong>Route:</strong> {status.route === "taxpayer_authorized"
        ? "Filed with the taxpayer's authorization code"
        : "Filed on the tax professional's attestation"}</p>
      {status.code_result && <p>{codeResultText[status.code_result]}
        {status.code_attempts_remaining != null && status.route === "attested_only"
          && status.code_result === "invalid"
          && ` ${status.code_attempts_remaining} ${status.code_attempts_remaining === 1 ? "attempt" : "attempts"} left.`}</p>}
      <p>An examiner will review this filing before anything is decided. Nothing here is treated as a finding of wrongdoing.</p>
    </div>}
    {canRetryCode && <div className="retry-code">
      <label>Enter the taxpayer's authorization code
        <input value={retryCode} maxLength={24} autoComplete="off" spellCheck={false}
          onChange={(e) => setRetryCode(e.target.value)} /></label>
      {codeError && <p className="error" role="alert">{codeError}</p>}
      <button type="button" className="secondary" disabled={busy || !retryCode.trim()} onClick={retry}>Check the code</button>
    </div>}
    <p className="hint">The taxpayer can still complete their own live camera check from Your Cases.</p>
  </section>;
}
