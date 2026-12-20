import { useEffect, useId, useRef, useState, type FormEvent } from "react";

// The portal never receives images, extracted values or provider data. The return
// challenge code is held in component state only while it is on screen.
export type LivenessStatus = "not_started" | "pending" | "passed" | "failed" | "unavailable";
export type ChallengeStatus =
  "not_issued" | "incomplete" | "passed" | "failed" | "expired" | "cancelled" | "assisted_required";
export type VerificationStatus = {
  consent_recorded: boolean;
  liveness: LivenessStatus;
  liveness_attempts_remaining?: number | null;
  challenge: ChallengeStatus;
  attempts_remaining: number | null;
  assisted_requested: boolean;
  // Set only on the response to a code attempt that did not match.
  last_attempt_mismatched?: boolean;
};
export type VerificationApi = {
  getStatus(): Promise<VerificationStatus>;
  recordConsent(): Promise<VerificationStatus>;
  // `host` receives the camera widget. Results come from the backend, not the browser.
  startLiveness(host: HTMLElement): Promise<VerificationStatus>;
  issueChallenge(): Promise<{ status: VerificationStatus; code: string | null; sentTo?: string | null }>;
  submitChallenge(token: string): Promise<VerificationStatus>;
  requestAssisted(): Promise<VerificationStatus>;
};
export class VerificationApiError extends Error {
  constructor(readonly code: string) { super(code); }
}

const errorText: Record<string, string> = {
  face_sdk_unavailable: "The live camera check could not load on this page. Nothing was decided. You can ask for assisted verification below.",
  camera_unavailable: "We could not use your camera. Check that it is connected and that this site may use it, then try again, or ask for assisted verification below.",
  liveness_not_completed: "The camera check did not finish. Nothing was decided. You can try again or ask for assisted verification below.",
  biometric_consent_required: "Save your consent in step 1 before starting the camera check.",
  face_attempt_requires_review: "This camera check needs an examiner to look at it. Ask for assisted verification below. Nothing was decided against you.",
  face_attempt_limit_reached: "You have used all camera check attempts. Ask for assisted verification below.",
  face_liveness_not_applicable: "The camera check is not needed for your filing right now.",
  consent_version_mismatch: "The consent wording changed. Reload this page to continue.",
  stale_evidence_version: "Your filing changed while you were here. Reload this page to continue.",
  invalid_challenge_token: "That code is not in the expected format. Enter the 16 characters from your code, for example XXXX-XXXX-XXXX-XXXX.",
  challenge_delivery_failed: "We could not send your code just now. Nothing was decided. Try again in a moment, or ask for assisted verification below.",
  rate_limited: "Please wait a few seconds before trying again. This did not use up an attempt.",
  challenge_expired: "That code has expired. You can ask for assisted verification below.",
  challenge_already_used: "That code has already been used.",
  attempt_limit_reached: "You have used all attempts for this code. You can ask for assisted verification below.",
  challenge_not_found: "We could not match that code to your filing. Check it and try again, or ask for assisted verification.",
  challenge_not_active: "This step is not open right now.",
  stale_case_version: "Your filing changed while you were here. Reload this page to continue.",
  dependency_unavailable: "This step is temporarily unavailable. Nothing was decided. Try again later or ask for assisted verification.",
  request_failed: "Your browser could not complete this request, so it may not have reached the service. Nothing was decided. Check your connection and try again.",
  sign_in_expired: "Your sign-in has expired. Sign in again, then try this step again. Nothing was decided.",
  challenge_issue_limit_reached: "No more codes can be issued for this filing online. Ask for assisted verification below.",
  return_challenge_already_passed: "This step is already complete for your filing.",
  return_challenge_not_applicable: "This step is not needed for your filing right now.",
};
const fallbackError = "That did not work and nothing was decided. Try again, or ask for assisted verification.";

const livenessText: Record<LivenessStatus, string> = {
  not_started: "Not started",
  pending: "In progress",
  passed: "Completed",
  failed: "Not completed",
  unavailable: "Not available right now",
};
const challengeText: Record<ChallengeStatus, string> = {
  not_issued: "Code not requested yet",
  incomplete: "Waiting for your code",
  passed: "Completed",
  failed: "Not completed",
  expired: "Code expired",
  cancelled: "Cancelled",
  assisted_required: "Assisted verification needed",
};

function describe(cause: unknown) {
  const code = cause instanceof VerificationApiError ? cause.code : "";
  return errorText[code] ?? fallbackError;
}

export const cameraConsentText = "We will check that the person using this account is present with a short live camera check, and compare your face with the demonstration reference photo on file for this account. The camera images are processed by the Azure AI Vision Face service. This portal does not keep them, and nothing is shared with the assistant that helps coordinate your case. This is a demonstration-grade check and is not government ID proofing.";

export function VerificationFlow({ api, heldConsent = false }: { api: VerificationApi; heldConsent?: boolean }) {
  const [status, setStatus] = useState<VerificationStatus>();
  const [loadError, setLoadError] = useState("");
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const [announcement, setAnnouncement] = useState("");
  const [token, setToken] = useState("");
  const [consent, setConsent] = useState(false);
  const [issuedCode, setIssuedCode] = useState("");
  const [sentTo, setSentTo] = useState("");
  const heading = useRef<HTMLHeadingElement>(null);
  const errorBox = useRef<HTMLDivElement>(null);
  const cameraHost = useRef<HTMLDivElement>(null);
  const alive = useRef(true);
  const ids = { consent: useId(), token: useId(), tokenHelp: useId() };

  const held = useRef(heldConsent);

  useEffect(() => {
    alive.current = true;
    // Consent was given in the filing flow; it can only be saved now that the case exists.
    // The camera check itself still starts from the user's own click.
    api.getStatus().then(
      async (loaded) => {
        let next = loaded;
        if (held.current && !loaded.consent_recorded) {
          try {
            next = await api.recordConsent();
            if (alive.current) setAnnouncement("Your consent was saved. You can start the camera check.");
          } catch (cause) {
            if (alive.current) setError(describe(cause));
          }
        }
        if (alive.current) setStatus(next);
      },
      () => { if (alive.current) setLoadError("We could not load your verification status. Nothing was decided. Try again later."); },
    );
    return () => { alive.current = false; };
  }, [api]);

  useEffect(() => { heading.current?.focus(); }, [status !== undefined]);
  useEffect(() => { if (error) errorBox.current?.focus(); }, [error]);

  async function run(action: () => Promise<VerificationStatus>, done: string) {
    setBusy(true);
    setError("");
    try {
      const next = await action();
      if (!alive.current) return;
      setStatus(next);
      setAnnouncement(done);
      if (next.last_attempt_mismatched && next.challenge === "incomplete") {
        setError("That code did not match. Check it and try again.");
      } else if (next.challenge !== "incomplete") {
        setIssuedCode("");
      }
    } catch (cause) {
      if (alive.current) setError(describe(cause));
    } finally {
      if (alive.current) setBusy(false);
    }
  }

  function submitConsent(event: FormEvent) {
    event.preventDefault();
    if (!consent) { setError("Select the consent box to continue, or ask for assisted verification below."); return; }
    void run(() => api.recordConsent(), "Consent recorded.");
  }

  async function startCamera() {
    setBusy(true);
    setError("");
    setAnnouncement("Starting the camera check.");
    try {
      const next = await api.startLiveness(cameraHost.current!);
      if (!alive.current) return;
      setStatus(next);
      setAnnouncement(next.liveness === "passed" ? "Camera check completed." : "Camera check finished.");
    } catch (cause) {
      if (!alive.current) return;
      setError(describe(cause));
      await api.getStatus().then((fresh) => { if (alive.current) setStatus(fresh); }, () => undefined);
    } finally {
      if (alive.current) setBusy(false);
    }
  }

  async function issueCode() {
    setBusy(true);
    setError("");
    try {
      const next = await api.issueChallenge();
      if (!alive.current) return;
      setStatus(next.status);
      setIssuedCode(next.code ?? "");
      if (next.sentTo) setSentTo(next.sentTo);
      setAnnouncement(next.sentTo ? "Your code was sent by email."
        : next.code ? "Your code is shown below." : "Your code was already issued.");
    } catch (cause) {
      if (alive.current) setError(describe(cause));
    } finally {
      if (alive.current) setBusy(false);
    }
  }

  function submitToken(event: FormEvent) {
    event.preventDefault();
    const entered = token.trim();
    setToken("");
    if (!entered) { setError("Enter your code."); return; }
    void run(() => api.submitChallenge(entered), "Code checked.");
  }

  if (loadError) return <section className="panel" aria-labelledby="verify-title">
    <h2 id="verify-title" ref={heading} tabIndex={-1}>Verify your identity</h2>
    <p className="error" role="alert">{loadError}</p>
  </section>;
  if (!status) return <section className="panel" aria-labelledby="verify-title" aria-busy="true">
    <h2 id="verify-title" ref={heading} tabIndex={-1}>Verify your identity</h2>
    <p role="status">Loading your verification status&hellip;</p>
  </section>;

  const cameraOffered = status.liveness !== "unavailable";
  const cameraBlocked = status.liveness === "not_started" || status.liveness === "pending";
  const cameraAttemptsLeft = status.liveness_attempts_remaining ?? null;
  const canStartCamera = status.consent_recorded && !status.assisted_requested
    && (status.liveness === "not_started" || status.liveness === "pending"
      || (status.liveness === "failed" && cameraAttemptsLeft !== 0));
  const challengeOpen = status.consent_recorded
    && (status.challenge === "incomplete");
  const canIssue = status.consent_recorded && !status.assisted_requested && !cameraBlocked
    && ["not_issued", "expired", "cancelled", "failed"].includes(status.challenge);
  const complete = status.challenge === "passed" && status.liveness === "passed";
  const needsAssistance = !complete && !status.assisted_requested
    && (status.challenge !== "incomplete" || status.liveness === "unavailable" || status.liveness === "failed");

  return <section className="panel verification" aria-labelledby="verify-title">
    <div className="panel-title">
      <h2 id="verify-title" ref={heading} tabIndex={-1}>Verify your identity</h2>
      <p>Three short steps. There is no time limit on this page, and a step that does not work
        is never treated as a finding of wrongdoing.</p>
    </div>
    <p className="hint">Synthetic demonstration. Never enter real tax information.</p>

    <div className="sr-only" role="status" aria-live="polite">{announcement}</div>
    {error && <div ref={errorBox} className="error" role="alert" tabIndex={-1}>
      <strong>There is a problem.</strong> {error}
    </div>}

    <ol className="verification-steps" aria-label="Verification steps">
      <li>
        <h3>Step 1: Consent</h3>
        <p><strong>Status:</strong> {status.consent_recorded ? "Completed" : "Waiting for you"}</p>
        {!status.consent_recorded && held.current && <div>
          <p>You agreed to the live camera check before filing, but we could not save that choice
            yet. Nothing was decided.</p>
          <button type="button" disabled={busy}
            onClick={() => void run(() => api.recordConsent(), "Your consent was saved. You can start the camera check.")}>
            Try saving my consent again</button>
        </div>}
        {!status.consent_recorded && !held.current && <form onSubmit={submitConsent} noValidate>
          <p>{cameraOffered
            ? cameraConsentText
            : "The live camera check is not available in this demonstration right now. You can still save your choice and continue with step 3, or ask for assisted verification below."}</p>
          <label htmlFor={ids.consent} className="checkbox-row">
            <input id={ids.consent} type="checkbox" checked={consent}
              onChange={(event) => setConsent(event.target.checked)} />
            {cameraOffered ? "I agree to the live camera check." : "I understand."}
          </label>
          <button type="submit" disabled={busy}>Save my choice</button>
        </form>}
      </li>
      <li>
        <h3>Step 2: Live camera check</h3>
        <p><strong>Status:</strong> {livenessText[status.liveness]}
          {cameraAttemptsLeft !== null && status.liveness !== "passed" && cameraOffered
            && ` (${cameraAttemptsLeft} ${cameraAttemptsLeft === 1 ? "attempt" : "attempts"} left)`}</p>
        {status.consent_recorded && !cameraOffered && <p className="configuration">
          The live camera check is not available in this demonstration right now. Nothing has gone
          wrong with your filing. You can still enter your code in step 3 or ask for assisted
          verification below.</p>}
        {!status.consent_recorded && cameraOffered && <p className="hint">Available after step 1.</p>}
        {status.liveness === "pending" && !busy && <p>Your camera check is still being processed, or
          was interrupted. You can check the result again or start it again.</p>}
        {status.liveness === "failed" && <p>The camera check could not be completed. This is not
          treated as a finding of wrongdoing. You can try again if attempts remain, or ask for
          assisted verification below.</p>}
        <div ref={cameraHost} className="face-camera" />
        {canStartCamera && <p>
          <button type="button" disabled={busy} onClick={() => void startCamera()}>
            {status.liveness === "not_started" ? "Start camera check" : "Try the camera check again"}</button>
          {status.liveness === "pending" && <>
            {" "}<button type="button" className="secondary" disabled={busy}
              onClick={() => void run(() => api.getStatus(), "Status refreshed.")}>Check the result</button>
          </>}
        </p>}
      </li>
      <li>
        <h3>Step 3: Confirm this is your return</h3>
        <p><strong>Status:</strong> {challengeText[status.challenge]}
          {status.attempts_remaining !== null && status.challenge === "incomplete"
            && ` (${status.attempts_remaining} ${status.attempts_remaining === 1 ? "attempt" : "attempts"} left)`}</p>
        {status.consent_recorded && cameraBlocked && !status.assisted_requested && <p className="hint">
          Available after the camera check in step 2.</p>}
        {canIssue && <button type="button" disabled={busy} onClick={() => void issueCode()}>
          {status.challenge === "not_issued" ? "Get my code" : "Get a new code"}</button>}
        {issuedCode && <p className="notice" role="status">
          <strong>Your code:</strong> <code>{issuedCode}</code>. This demonstration has no message
          channel, so the code is shown here once and is not shown again if you reload.
          It expires in 30 minutes.</p>}
        {!issuedCode && sentTo && challengeOpen && <p className="notice" role="status">
          We emailed a code to <strong>{sentTo}</strong>. It expires in 30 minutes and works once.
          This demonstration sends every code to one shared demo mailbox, so it is not
          your own inbox.{" "}
          <button type="button" className="secondary" disabled={busy}
            onClick={() => void issueCode()}>Resend code</button></p>}
        {challengeOpen && <form onSubmit={submitToken} noValidate>
          <label htmlFor={ids.token}>Enter your code
            <input id={ids.token} name="challenge-code" value={token} aria-describedby={ids.tokenHelp}
              autoComplete="off" autoCapitalize="characters" spellCheck={false}
              onChange={(event) => setToken(event.target.value)} />
          </label>
          <p id={ids.tokenHelp} className="hint">
            16 characters, for example XXXX-XXXX-XXXX-XXXX. This confirms you are responding about
            this specific return. It is not a question about your personal history.</p>
          <button type="submit" disabled={busy}>Check my code</button>
        </form>}
        {!status.consent_recorded && <p className="hint">Available after step 1.</p>}
      </li>
    </ol>

    {complete && <p className="success" role="status">Your verification steps are complete. An
      examiner still reviews the case before any hold is released.</p>}
    {status.assisted_requested && <p className="notice" role="status">Assisted verification was
      requested. An examiner will review your case and contact you. Nothing was decided against you.</p>}

    {!status.assisted_requested && !complete && <div className="verification-alternate">
      <h3>Cannot verify online?</h3>
      <p>You can ask for assisted verification. An examiner will help with another route.
        This is not treated as a finding of wrongdoing.{needsAssistance
          ? " Based on the status above, we suggest this route." : ""}</p>
      <button type="button" className="secondary" disabled={busy}
        onClick={() => void run(() => api.requestAssisted(), "Assisted verification requested.")}>
        I cannot verify online
      </button>
    </div>}
  </section>;
}
