import { useEffect, useRef, useState } from "react";
import { VerificationApiError, type LivenessStatus } from "./VerificationFlow";
import type { FaceDraftApi, FaceDraftCheck } from "./verificationApi";

// The live camera check made before the claim is filed. It never blocks filing: whatever the
// outcome, the taxpayer can continue, and anything other than a completed check is attached to
// the claim for an examiner. None of the wording treats a failed check as a finding of fraud.
const errorText: Record<string, string> = {
  face_sdk_unavailable: "The live camera check could not load on this page. Nothing was decided. You can continue and file your claim; an examiner will review it.",
  camera_unavailable: "We could not use your camera. Check that it is connected and that this site may use it, then try again, or continue and file your claim.",
  liveness_not_completed: "The camera check did not finish. Nothing was decided. You can try again or continue and file your claim.",
  face_attempt_requires_review: "This camera check needs an examiner to look at it. Continue and file your claim. Nothing was decided against you.",
  face_attempt_limit_reached: "You have used all camera check attempts. Continue and file your claim; an examiner will review it.",
  identity_already_verified: "This camera check is already complete. Continue to file your claim.",
  face_draft_expired: "This camera check expired. Continue and file your claim; an examiner will review it.",
  dependency_unavailable: "The camera check is temporarily unavailable. Nothing was decided. Try again, or continue and file your claim.",
  request_failed: "Your browser could not complete this request, so it may not have reached the service. Nothing was decided. Check your connection and try again.",
  sign_in_expired: "Your sign-in has expired. Sign in again, then try this step again. Nothing was decided.",
};
const fallbackError = "That did not work and nothing was decided. Try again, or continue and file your claim.";

const statusText: Record<LivenessStatus, string> = {
  not_started: "Not started",
  pending: "In progress",
  passed: "Completed",
  failed: "Not completed",
  unavailable: "Not available right now",
};

export function FaceBeforeFiling({ api, onContinue, onBack }: {
  api: FaceDraftApi; onContinue: (check: FaceDraftCheck | undefined) => void; onBack: () => void;
}) {
  const [check, setCheck] = useState<FaceDraftCheck>();
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const host = useRef<HTMLDivElement>(null);
  const alive = useRef(true);
  useEffect(() => { alive.current = true; return () => { alive.current = false; }; }, []);

  async function act(action: () => Promise<FaceDraftCheck>) {
    setBusy(true); setError("");
    try {
      const next = await action();
      if (alive.current) setCheck(next);
    } catch (cause) {
      const code = cause instanceof VerificationApiError ? cause.code : "";
      if (alive.current) setError(errorText[code] ?? fallbackError);
    } finally { if (alive.current) setBusy(false); }
  }

  const liveness = check?.liveness ?? "not_started";
  const passed = liveness === "passed";
  const canStart = !passed && check?.attemptsRemaining !== 0;
  return <section aria-label="Live camera check" aria-busy={busy}>
    <h3>Live camera check</h3>
    <p><strong>Status:</strong> {statusText[liveness]}
      {check?.attemptsRemaining != null && !passed
        && ` (${check.attemptsRemaining} ${check.attemptsRemaining === 1 ? "attempt" : "attempts"} left)`}</p>
    {error && <p className="error" role="alert">{error}</p>}
    {passed && <p role="status">The live camera check is complete. Continue to file your claim.</p>}
    {liveness === "failed" && <p>The camera check could not be completed. This is not treated as a
      finding of wrongdoing. You can try again if attempts remain, or continue and file your claim;
      an examiner may look at it.</p>}
    {liveness === "pending" && <p>Your camera check is still being processed. If you continue now, it
      is attached to your claim as unfinished and an examiner will review the claim.</p>}
    {liveness === "unavailable" && <p className="configuration">The live camera check is not available
      in this demonstration right now. Nothing has gone wrong. You can continue and file your claim.</p>}
    {liveness === "not_started" && <p>You will need your camera. Nothing is recorded by this page.
      If you would rather not, you can continue and file your claim; an examiner will review it.</p>}
    <div ref={host} className="face-camera" />
    <div className="form-actions">
      {canStart && <button type="button" disabled={busy}
        onClick={() => void act(() => api.start(host.current!))}>
        {liveness === "not_started" ? "Start camera check" : "Try the camera check again"}</button>}
      {liveness === "pending" && check?.transactionRef && <button type="button" className="secondary" disabled={busy}
        onClick={() => void act(() => api.check(check.transactionRef!))}>Check the result</button>}
      <button type="button" className={passed ? undefined : "secondary"} disabled={busy}
        onClick={() => onContinue(check)}>
        {passed ? "Continue" : "Continue without a completed check"}</button>
      <button type="button" className="secondary" disabled={busy} onClick={onBack}>Back</button>
    </div>
  </section>;
}
