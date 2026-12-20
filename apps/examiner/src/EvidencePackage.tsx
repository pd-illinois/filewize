import { useEffect, useRef, useState } from "react";
import { request } from "./api";
import type { Session } from "./auth";

type Recommendation = "recommend_release_review" | "recommend_retain_hold" | "needs_more_evidence";
type Action = "release_hold_simulated" | "retain_hold";

export interface PackageItem { check: string; status: string; reference: string | null }
export interface StoredPackage {
  package_id: string; package_version: number; status: "ready" | "incomplete";
  recommendation: Recommendation; assembled_at: string; current: boolean;
  content: {
    record_version: number; policy_version: string; outcome: string; reason_codes: string[];
    simulation: boolean; gaps: string[]; sections: Record<string, PackageItem[]>;
  };
}

const recommendations: Record<Recommendation, string> = {
  recommend_release_review: "Recommends release review",
  recommend_retain_hold: "Recommends keeping the hold",
  needs_more_evidence: "Needs more evidence",
};
const sectionTitles: Record<string, string> = {
  evidence: "Documents", risk: "Fraud risk", proofing: "Identity and return verification",
  policy: "Policy", counterevidence: "Mitigating results",
};
const words = (value: string) => value.replaceAll("_", " ").replaceAll(":", ": ");

export function EvidencePackagePanel({ session, caseId }: { session: Session; caseId: string }) {
  const [pack, setPack] = useState<StoredPackage | null>();
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const [done, setDone] = useState("");
  const [attempt, setAttempt] = useState(0);
  // One request id per intended decision so a retry after a lost response is a replay, not a second decision.
  const pending = useRef<{ key: string; id: string } | undefined>(undefined);
  const active = useRef(false);
  useEffect(() => {
    active.current = true; setError(""); setPack(undefined); setDone("");
    request<StoredPackage>(session, `/api/cases/${encodeURIComponent(caseId)}/evidence-package`)
      .then((value) => { if (active.current) setPack(value); })
      .catch((cause: unknown) => {
        if (!active.current) return;
        const text = cause instanceof Error ? cause.message : "The request failed.";
        if (text.includes("(404)") || text.includes("No evidence package")) setPack(null);
        else setError(text);
      });
    return () => { active.current = false; };
  }, [session, caseId, attempt]);

  async function decide(action: Action) {
    if (!pack) return;
    const key = `${pack.package_id}:${action}`;
    if (pending.current?.key !== key) pending.current = { key, id: crypto.randomUUID() };
    setBusy(true); setError("");
    try {
      await request(session, `/api/cases/${encodeURIComponent(caseId)}/package-decisions`, {
        request_id: pending.current.id, package_id: pack.package_id,
        expected_record_version: pack.content.record_version, action,
        rationale: action === "retain_hold" ? "additional_review_required" : "reviewed_synthetic_evidence",
      });
      pending.current = undefined;
      if (active.current) setDone(action === "retain_hold"
        ? "Hold retained. The decision is awaiting acknowledgment by the case ledger."
        : "Simulated hold release requested. The decision is awaiting acknowledgment by the case ledger.");
    } catch (cause) { if (active.current) setError(cause instanceof Error ? cause.message : "The request failed."); }
    finally { if (active.current) setBusy(false); }
  }

  const canRelease = Boolean(pack) && pack!.current && pack!.status === "ready"
    && pack!.recommendation === "recommend_release_review";
  return <section className="panel evidence-package" aria-label="Evidence package">
    <h2>Examiner Assistant evidence package</h2>
    <p className="hint">Assembled from fraud, verification and policy results. The recommendation is advice only:
      it never releases a hold. Your decision below is the only action that can.</p>
    {error && <p className="error" role="alert">{error}</p>}
    {pack === undefined && !error && <p role="status">Loading...</p>}
    {pack === null && <p>No evidence package yet. Ask the Examiner Assistant in Teams to build one for this claim.</p>}
    {pack && <>
      <p><strong>{recommendations[pack.recommendation]}</strong>
        {" "}&middot; {pack.status === "ready" ? "Complete" : "Incomplete"}
        {" "}&middot; version {pack.package_version}, assembled {new Date(pack.assembled_at).toLocaleString()}</p>
      {!pack.current && <p className="configuration" role="status">This package is out of date because the case changed.
        Ask the Examiner Assistant to rebuild it before deciding.</p>}
      {pack.content.simulation && <p className="hint">Simulation mode: results are synthetic.</p>}
      {Object.entries(pack.content.sections).map(([name, items]) => <div key={name}>
        <h3>{sectionTitles[name] || words(name)}</h3>
        {items.length ? <ul>{items.map((item) => <li key={`${name}:${item.check}`}>{words(item.check)}: {words(item.status)}</li>)}</ul>
          : <p className="hint">None.</p>}
      </div>)}
      {pack.content.gaps.length > 0 && <p>Gaps: {pack.content.gaps.map(words).join(", ")}. A gap is not a fraud finding.</p>}
      {done ? <p role="status">{done}</p> : <div className="form-actions">
        <button disabled={busy || !canRelease} onClick={() => void decide("release_hold_simulated")}>Request simulated hold release</button>
        <button className="secondary" disabled={busy || !pack.current} onClick={() => void decide("retain_hold")}>Retain hold for review</button>
      </div>}
      <button className="secondary" disabled={busy} onClick={() => setAttempt((value) => value + 1)}>Refresh package</button>
    </>}
  </section>;
}
