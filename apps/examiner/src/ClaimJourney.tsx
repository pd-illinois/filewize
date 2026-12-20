import { useEffect, useState } from "react";
import { request } from "./api";
import type { Session } from "./auth";

export type StageStatus = "completed" | "in_progress" | "waiting" | "blocked" | "not_yet" | "not_applicable" | "unknown";
export interface JourneyRow {
  seq: number; at: string | null; stage: string; status: StageStatus; service: string;
  source: "recorded" | "inferred" | null; step_seconds: number | null; since_filing_seconds: number | null;
}
export interface ClaimJourneyView {
  claim_reference: string; filed_by: string; filed_at: string; as_of: string;
  finished: boolean; finish_basis: "hold_released" | "hold_retained" | null; finished_at: string | null;
  total_seconds: number;
  phases: { automated_seconds: number | null; examiner_wait_seconds: number | null; execution_seconds: number | null };
  rows: JourneyRow[];
}
export interface ClaimJourneyListItem {
  claim_reference: string; filed_by: string; filed_at: string; current_stage: string;
  stage_status: StageStatus; finished: boolean; total_seconds: number;
}

const REFRESH_MS = 15_000;
const statusLabels: Record<StageStatus, string> = {
  completed: "Completed", in_progress: "In progress", waiting: "Waiting", blocked: "Blocked",
  not_yet: "Not yet", not_applicable: "Not applicable", unknown: "Not recorded",
};
const finishLabels = { hold_released: "Hold released (simulator receipt)", hold_retained: "Hold retained (examiner decision)" };

export function formatDuration(seconds: number | null | undefined): string {
  if (seconds === null || seconds === undefined) return "\u2014";
  const whole = Math.max(0, Math.round(seconds));
  if (whole < 60) return `${whole}s`;
  const minutes = Math.floor(whole / 60), rest = whole % 60;
  if (minutes < 60) return `${minutes}m ${rest}s`;
  const hours = Math.floor(minutes / 60);
  if (hours < 24) return `${hours}h ${minutes % 60}m`;
  return `${Math.floor(hours / 24)}d ${hours % 24}h`;
}

const stamp = (value: string | null, part: "date" | "time") => {
  if (!value) return "\u2014";
  const when = new Date(value);
  return part === "date" ? when.toLocaleDateString() : when.toLocaleTimeString();
};

function failure(cause: unknown) {
  return cause instanceof Error ? cause.message : "The request failed.";
}

export function ClaimJourneyPanel({ session }: { session: Session }) {
  const [items, setItems] = useState<ClaimJourneyListItem[]>();
  const [selected, setSelected] = useState("");
  const [view, setView] = useState<ClaimJourneyView>();
  const [error, setError] = useState("");

  useEffect(() => {
    let active = true;
    request<ClaimJourneyListItem[]>(session, "/api/journey")
      .then((result) => { if (active) { setItems(result); setSelected((current) => current || result[0]?.claim_reference || ""); } })
      .catch((cause: unknown) => { if (active) setError(failure(cause)); });
    return () => { active = false; };
  }, [session]);

  useEffect(() => {
    if (!selected) return;
    let active = true;
    let timer: ReturnType<typeof setTimeout> | undefined;
    const load = () => request<ClaimJourneyView>(session, `/api/journey/${encodeURIComponent(selected)}`)
      .then((result) => {
        if (!active) return;
        setView(result); setError("");
        if (!result.finished) timer = setTimeout(() => { void load(); }, REFRESH_MS);
      })
      .catch((cause: unknown) => { if (active) setError(failure(cause)); });
    setView(undefined);
    void load();
    return () => { active = false; clearTimeout(timer); };
  }, [session, selected]);

  const shown = view?.claim_reference === selected ? view : undefined;
  return <section className="panel claim-journey" aria-label="Claim journey">
    <h2>Claim journey</h2>
    <p className="hint">A time-ordered log of where a claim has been and which Azure service handled each step.
      Times come from records the system stored. A step with no stored record is shown as not recorded.</p>
    {error && <p className="error" role="alert">{error}</p>}
    {!error && !items && <p role="status">Loading...</p>}
    {items && !items.length && <p>No claims are assigned to you.</p>}
    {items && items.length > 0 && <label>Claim
      <select value={selected} onChange={(event) => setSelected(event.target.value)}>
        {items.map((item) => <option key={item.claim_reference} value={item.claim_reference}>
          {item.claim_reference} · {item.filed_by} · {item.finished ? "Finished" : "In progress"} · {item.current_stage}
        </option>)}
      </select></label>}
    {selected && !shown && !error && <p role="status">Loading journey...</p>}
    {shown && <>
      <div className={`journey-total ${shown.finished ? "finished" : "open"}`} role="status">
        <strong>{shown.finished ? "Finished" : "In progress"}</strong>
        <span>{shown.finished
          ? `Total time ${formatDuration(shown.total_seconds)} \u00b7 ${shown.finish_basis ? finishLabels[shown.finish_basis] : ""}`
          : `Elapsed so far ${formatDuration(shown.total_seconds)} \u00b7 not finished`}</span>
        <span className="hint">Automated {formatDuration(shown.phases.automated_seconds)}
          {" \u00b7 "}Examiner wait {formatDuration(shown.phases.examiner_wait_seconds)}
          {" \u00b7 "}Execution {formatDuration(shown.phases.execution_seconds)}</span>
      </div>
      <div className="supervisor-table">
        <table>
          <caption>{shown.claim_reference} filed by {shown.filed_by}</caption>
          <thead><tr>
            <th scope="col">Claim number</th><th scope="col">Filed by</th><th scope="col">Date</th>
            <th scope="col">Time</th><th scope="col">Current stage</th><th scope="col">Stage status</th>
            <th scope="col">Azure service</th><th scope="col">Step</th><th scope="col">Since filing</th>
          </tr></thead>
          <tbody>{shown.rows.map((row) => <tr key={row.seq} className={`journey-${row.status}`}>
            <td>{shown.claim_reference}</td><td>{shown.filed_by}</td>
            <td>{stamp(row.at, "date")}</td><td>{stamp(row.at, "time")}</td>
            <td>{row.stage}{row.source === "inferred" ? " (inferred)" : ""}</td>
            <td>{statusLabels[row.status]}</td><td>{row.service}</td>
            <td>{formatDuration(row.step_seconds)}</td><td>{formatDuration(row.since_filing_seconds)}</td>
          </tr>)}</tbody>
        </table>
      </div>
    </>}
  </section>;
}
