import { useEffect, useRef, useState } from "react";
import type { Claim } from "./api";
import { request, response } from "./api";
import type { Session } from "./auth";

export const supervisorViews = [
  ["supervisor", "Overview"], ["supervisor-cases", "All cases"],
  ["supervisor-escalations", "Escalations"], ["supervisor-workload", "Team workload"],
  ["supervisor-governance", "Outcomes & governance"],
] as const;
export type SupervisorView = typeof supervisorViews[number][0];
interface Escalation {
  escalation_id: string; version: number; status: string; reason_code: string;
  question: string; guidance: string; created_at: string;
}
interface CaseRow {
  case_id: string; claim_reference: string; state: string; record_version: number;
  examiner_id: string; examiner_name: string; updated_at: string;
  assignment_follow_up: boolean; open_escalations: number; handoff_pending: boolean;
}
interface CasePage {
  cases: CaseRow[]; next: string | null;
  last_successful_sync: string; replication_stale: boolean;
}
interface Workspace {
  scope: string; case_count: number; states: Record<string, number>;
  open_escalations: number; attention: Record<string, number>; metrics: Record<string, string>;
  workload: { examiner_id: string; name: string; active: number; total: number; escalations: number }[];
  observed_at: string; last_successful_sync: string; replication_stale: boolean;
}
interface Detail extends Claim {
  examiner_id: string; examiner_name: string; assignment_follow_up: boolean;
  operational_deadline: string; escalations: Escalation[];
  intervention_pending: boolean;
  reassignment_enabled: boolean;
  assessments: { role: string; status: string; reason: string; authority: string }[];
  history: { event_id: string; action: string; reason: string; occurred_at: string; actor_role: string; actor_id: string | null }[];
}
interface Action {
  request_id: string; expected_record_version: number;
  action: "escalate" | "review" | "return" | "resolve" | "reassign";
  reason_code: string; reason: string; target_examiner_id?: string;
  escalation_id?: string; expected_escalation_version?: number;
}
interface Acknowledgment { request_id: string; status: string; code: string }
const date = (value: string) => new Date(value).toLocaleString();
const words = (value: string) => value.replace(/([a-z])([A-Z])/g, "$1 $2").replaceAll("_", " ");
const message = (error: unknown) => error instanceof Error ? error.message : "The request failed.";
const activeState = (state: string) => ["Submitted", "Assessing", "AwaitingTaxpayer", "NeedsExaminerReview"].includes(state);

export function SupervisorWorkspace({ session, view, refreshKey }: {
  session: Session; view: SupervisorView; refreshKey: number;
}) {
  const [workspace, setWorkspace] = useState<Workspace>();
  const [page, setPage] = useState<CasePage>();
  const [error, setError] = useState("");
  const [selected, setSelected] = useState<string>();
  const [reference, setReference] = useState("");
  const [state, setState] = useState("");
  const [examiner, setExaminer] = useState("");
  const [query, setQuery] = useState("");
  const [loading, setLoading] = useState(true);
  const [localRefresh, setLocalRefresh] = useState(0);
  useEffect(() => {
    let active = true;
    setLoading(true); setError(""); setPage(undefined); setWorkspace(undefined);
    const parameters = new URLSearchParams(query);
    if (view === "supervisor-escalations") parameters.set("escalated", "true");
    void Promise.all([
      request<Workspace>(session, "/api/supervisor/workspace"),
      request<CasePage>(session, `/api/supervisor/cases?${parameters}`),
    ]).then(([summary, cases]) => {
      if (active) { setWorkspace(summary); setPage(cases); }
    }).catch((cause: unknown) => { if (active) setError(message(cause)); })
      .finally(() => { if (active) setLoading(false); });
    return () => { active = false; };
  }, [session, refreshKey, localRefresh, query, view]);
  function filter() {
    const parameters = new URLSearchParams();
    if (reference.trim()) parameters.set("reference", reference.trim());
    if (state) parameters.set("state", state);
    if (examiner) parameters.set("examiner_id", examiner);
    setQuery(`?${parameters}`);
  }
  if (selected) return <SupervisorCase key={selected} session={session} caseId={selected}
    refreshKey={refreshKey}
    onBack={() => { setSelected(undefined); setLocalRefresh((value) => value + 1); }} />;
  return <div className="supervisor-workspace">
    {loading && <p role="status">Loading authorized project oversight...</p>}
    {error && <section className="panel"><h2>Oversight unavailable</h2>
      <p className="error" role="alert">{error}</p>
      <p>No case counts or actions are inferred while the service is unavailable.</p></section>}
    {workspace && <>
      <div className="supervisor-scope"><span className="case-state">Project-scoped oversight</span>
        <p className="hint">Observed {date(workspace.observed_at)}. Last successful ledger replication:
          {" "}{date(workspace.last_successful_sync)}. Observation alone does not establish freshness.</p>
        {workspace.replication_stale && <p className="configuration" role="status">
          Replication is stale. Actions are unavailable until synchronization recovers.</p>}
      </div>
      {view === "supervisor" && <>
        <div className="supervisor-stats">
          {[["Cases in scope", workspace.case_count], ["Open escalations", workspace.open_escalations],
            ...Object.entries(workspace.attention).map(([key, count]) => [words(key), count])].map(([title, count]) =>
            <section className="panel supervisor-stat" key={title}><span>{title}</span><strong>{count}</strong></section>)}
        </div>
        <section className="panel"><h2>Queue health</h2><dl className="supervisor-measures">
          {Object.entries(workspace.states).map(([key, count]) => <div key={key}><dt>{words(key)}</dt><dd>{count}</dd></div>)}
        </dl><p className="hint">Expired windows are workflow-command windows, not statutory tax deadlines.
          Attention flags do not automatically escalate or adjudicate cases.</p></section>
      </>}
      {view === "supervisor-workload" && <section className="panel"><h2>Examiner workload</h2>
        <div className="supervisor-table"><table><thead><tr><th>Examiner</th><th>Active</th><th>Escalations</th><th>Total</th></tr></thead>
          <tbody>{workspace.workload.map((member) => <tr key={member.examiner_id}><td>{member.name}</td>
            <td>{member.active}</td><td>{member.escalations}</td><td>{member.total}</td></tr>)}</tbody></table></div>
        {!workspace.workload.length && <p>No assigned cases are present in this scope.</p>}
        <p className="hint">Counts describe assignments, not productivity, fairness or quality scores.
          Use All cases to make a reasoned reassignment.</p></section>}
      {view === "supervisor-governance" && <section className="panel"><h2>Outcomes & governance</h2>
        <p>Recorded case states are not proof of refunds paid. All executions in this project are synthetic.</p>
        <dl className="supervisor-measures">{Object.keys(workspace.metrics).map((metric) =>
          <div key={metric}><dt>{words(metric)}</dt><dd>Unavailable: no admitted measured data.</dd></div>)}</dl>
        <p>Appeals and reversals are not implemented. Policy and model changes require controlled versioned releases.
          This workspace does not grant hold-release, refund or decision-override authority.</p></section>}
      {(view === "supervisor-cases" || view === "supervisor-escalations") && <>
        <form className="panel supervisor-filters" onSubmit={(event) => { event.preventDefault(); filter(); }}>
          <label>Claim reference<input value={reference} onChange={(event) => setReference(event.target.value)} placeholder="Exact claim reference" /></label>
          <label>State<select value={state} onChange={(event) => setState(event.target.value)}><option value="">All states</option>
            {Object.keys(workspace.states).map((value) => <option key={value} value={value}>{words(value)}</option>)}</select></label>
          <label>Examiner<select value={examiner} onChange={(event) => setExaminer(event.target.value)}>
            <option value="">All examiners</option>{workspace.workload.map((member) =>
              <option value={member.examiner_id} key={member.examiner_id}>{member.name}</option>)}</select></label>
          <button type="submit">Apply filters</button>
        </form>
        {page && <section className="case-list" aria-label="Scoped cases">
          {page.cases.filter((item) => view !== "supervisor-escalations" || item.open_escalations > 0).map((item) =>
            <article className="panel" key={item.case_id}><div className="section-heading">
              <div><h2><button className="case-open" onClick={() => setSelected(item.case_id)}>{item.claim_reference}</button></h2>
                <p className="hint">Assigned to {item.examiner_name}</p></div><span className="case-state">{words(item.state)}</span></div>
              <p>{item.open_escalations} open escalation(s). Updated {date(item.updated_at)}.</p>
              {item.handoff_pending && <p className="configuration">Ownership handoff pending; old-owner access is paused.</p>}
              {item.assignment_follow_up && <p className="hint">Transferred assignment: controlled follow-up is required before assessment resumes.</p>}
              <button className="secondary" onClick={() => setSelected(item.case_id)}>Review case</button></article>)}
          {!page.cases.some((item) => view !== "supervisor-escalations" || item.open_escalations > 0) &&
            <section className="panel"><h2>No matching cases on this page</h2><p>Continue to the next page if available.</p></section>}
          {page.next && <button className="secondary" onClick={() => {
            const parameters = new URLSearchParams(query);
            parameters.set("after", page.next!); setQuery(`?${parameters}`);
          }}>Next page</button>}
        </section>}
      </>}
    </>}
  </div>;
}

export function SupervisorActionForm({ session, path, initial, targets, onDone }: {
  session: Session; path: string; initial: Omit<Action, "request_id" | "reason" | "reason_code">;
  targets?: { examiner_id: string; name: string }[]; onDone: () => void;
}) {
  const [reason, setReason] = useState("");
  const [code, setCode] = useState("follow_up");
  const [target, setTarget] = useState("");
  const [confirm, setConfirm] = useState(false);
  const [pending, setPending] = useState<Action>();
  const [result, setResult] = useState<Acknowledgment>();
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const mounted = useRef(true);
  useEffect(() => { mounted.current = true; return () => { mounted.current = false; }; }, []);
  async function submit(check = false) {
    const intent = pending || { ...initial, request_id: crypto.randomUUID(), reason, reason_code: code,
      ...(initial.action === "reassign" ? { target_examiner_id: target } : {}) };
    setPending(intent); setBusy(true); setError("");
    try {
      const acknowledgment = await request<Acknowledgment>(session, check
        ? `/api/workspace/requests/${intent.request_id}` : path, check ? undefined : intent);
      if (mounted.current) setResult(acknowledgment);
    } catch (cause) { if (mounted.current) setError(message(cause)); }
    finally { if (mounted.current) setBusy(false); }
  }
  const completed = result?.status === "recorded" || result?.status === "rejected";
  return <form className="supervisor-action" onSubmit={(event) => {
    event.preventDefault();
    if (reason.trim().length < 5) { setError("Enter a meaningful reason of at least five characters."); return; }
    if (!confirm) setConfirm(true); else void submit();
  }}>
    <h3>{words(initial.action)} {initial.action === "reassign" ? "case" : "escalation"}</h3>
    {!pending && <fieldset disabled={busy || confirm}>
      {initial.action === "reassign" && <label>New examiner<select required value={target} onChange={(event) => setTarget(event.target.value)}>
        <option value="">Select a verified examiner</option>{targets?.map((member) =>
          <option value={member.examiner_id} key={member.examiner_id}>{member.name}</option>)}</select></label>}
      <label>Reason category<select value={code} onChange={(event) => setCode(event.target.value)}>
        {["follow_up", "workload_balance", "examiner_unavailable", "assessment_exception", "evidence_question", "policy_question"].map((value) =>
          <option key={value} value={value}>{words(value)}</option>)}</select></label>
      <label>Reason / guidance<textarea required minLength={5} maxLength={1000} value={reason} onChange={(event) => setReason(event.target.value)} /></label>
    </fieldset>}
    {confirm && !pending && <div className="configuration"><strong>Confirm {words(initial.action)}</strong>
      <p>{reason}</p>{target && <p>New examiner: {targets?.find((member) => member.examiner_id === target)?.name}</p>}
      <p>Case version {initial.expected_record_version}. No hold/release decision or automatic reassessment is requested.</p>
      <button className="text-button" type="button" onClick={() => setConfirm(false)}>Edit</button></div>}
    {pending && !completed && <p role="status">Awaiting authoritative local acknowledgment. No action is confirmed.
      Keep this page open to check or retry the same request.</p>}
    {error && <p className="error" role="alert">{error}</p>}
    {result && <p role="status">{result.status === "recorded" ? "Action recorded by the authoritative ledger."
      : result.status === "rejected" ? `Action rejected: ${words(result.code)}.` : "Request saved; ledger acknowledgment pending."}</p>}
    <div className="form-actions">
      {!completed && <button disabled={busy} type="submit">{busy ? "Working..." : pending
        ? "Retry same request" : confirm ? "Confirm request" : "Review request"}</button>}
      {pending && !completed && <button type="button" className="secondary" disabled={busy} onClick={() => void submit(true)}>Check acknowledgment</button>}
      {(!pending || completed) && <button type="button" className="secondary" onClick={onDone}>{completed ? "Close and refresh" : "Cancel"}</button>}
    </div>
  </form>;
}

function SupervisorCase({ session, caseId, onBack, refreshKey }: {
  session: Session; caseId: string; onBack: () => void; refreshKey: number;
}) {
  const mounted = useRef(true);
  useEffect(() => { mounted.current = true; return () => { mounted.current = false; }; }, []);
  const [detail, setDetail] = useState<Detail>();
  const [targets, setTargets] = useState<{ examiner_id: string; name: string }[]>([]);
  const [error, setError] = useState("");
  const [action, setAction] = useState<Omit<Action, "request_id" | "reason" | "reason_code">>();
  const [refresh, setRefresh] = useState(0);
  useEffect(() => {
    let active = true;
    setDetail(undefined); setError("");
    void request<Detail>(session, `/api/supervisor/cases/${caseId}`).then((item) => {
      if (active) setDetail(item);
    }).catch((cause: unknown) => { if (active) setError(message(cause)); });
    return () => { active = false; };
  }, [session, caseId, refresh, refreshKey]);
  async function reassign() {
    setError("");
    try {
      const roster = await request<{ examiners: typeof targets }>(session, "/api/supervisor/examiners");
      if (!mounted.current) return;
      setTargets(roster.examiners.filter((member) => member.examiner_id !== detail?.examiner_id));
      setAction({ action: "reassign", expected_record_version: detail!.record_version });
    } catch (cause) { setError(message(cause)); }
  }
  async function download(document: Claim["documents"][number]) {
    setError("");
    try {
      const result = await response(session, `/api/supervisor/cases/${caseId}/documents/${document.document_id}`);
      const blob = await result.blob();
      if (!mounted.current) return;
      const url = URL.createObjectURL(blob);
      const anchor = window.document.createElement("a");
      anchor.href = url; anchor.download = `${document.document_type}.${document.content_type === "application/pdf" ? "pdf" : document.content_type === "image/png" ? "png" : "jpg"}`;
      anchor.click(); setTimeout(() => URL.revokeObjectURL(url), 1000);
    } catch (cause) { setError(message(cause)); }
  }
  return <section className="panel supervisor-case"><button className="text-button" onClick={onBack} disabled={Boolean(action)}>Back to oversight</button>
    {error && <p className="error" role="alert">{error}</p>}
    {!detail && !error && <p role="status">Loading protected case details...</p>}
    {detail && <>
      <div className="section-heading"><h2>{detail.claim_reference}</h2><span className="case-state">{words(detail.state)}</span></div>
      <p>Assigned to {detail.examiner_name}. Record version {detail.record_version}.</p>
      <p>{detail.next_step}</p>
      <p className="hint">Workflow window ends {date(detail.operational_deadline)}. This is not a statutory tax deadline.</p>
      <dl className="claim-summary"><div><dt>Taxpayer</dt><dd>{detail.confirmed_information?.full_name || "Not recorded"}</dd></div>
        <div><dt>Address</dt><dd>{detail.confirmed_information?.address || "Not recorded"}</dd></div>
        <div><dt>Tax year</dt><dd>{detail.tax_year}</dd></div><div><dt>Refund requested</dt><dd>
          {new Intl.NumberFormat("en-US", { style: "currency", currency: "USD" }).format(detail.requested_refund_cents / 100)}</dd></div></dl>
      <h3>Submitted evidence</h3><ul className="workbench-notices">{detail.documents.map((document) =>
        <li key={document.document_id}><span>{words(document.document_type)} &middot; Sample document, not independently verified</span>
          <button className="secondary" onClick={() => void download(document)}>Download {words(document.document_type)}</button></li>)}</ul>
      {!detail.documents.length && <p>No submitted documents are present in this admitted snapshot.</p>}
      <h3>Assessment status</h3>
      {!detail.assessments.length && <p>No admitted assessment report is available. Missing results do not imply low risk or verified identity.</p>}
      {detail.assessments.map((report, index) => <p key={`${report.role}:${index}`}><strong>{report.role}:</strong> {report.status}
        {" "}&middot; {words(report.reason)} &middot; {words(report.authority)}. Report metadata is not an independent verification or fraud conclusion.</p>)}
      {detail.assignment_follow_up && <p className="configuration">Ownership transferred. Prior assessments and agent work remain immutable history.
        Controlled versioned recovery is required before decisions or new assessment work; no work has automatically restarted.</p>}
      {!activeState(detail.state) && <p className="configuration">This case is read-only for supervisory actions.</p>}
      {detail.intervention_pending && <p className="configuration" role="status">A supervisory request is pending ledger acknowledgment.
        Refresh after synchronization completes; a second intervention is blocked.</p>}
      {!detail.reassignment_enabled && <p className="hint">Reassignment awaits scoped activation and verification of current runtime authority guards.</p>}
      {activeState(detail.state) && !action && <button className="secondary" disabled={detail.intervention_pending || !detail.reassignment_enabled}
        onClick={() => void reassign()}>Reassign case</button>}
      <h3>Examiner-requested escalations</h3>
      {!detail.escalations.length && <p>No examiner escalation has been requested.</p>}
      {detail.escalations.map((item) => <article className="supervisor-escalation" key={item.escalation_id}>
        <h4>{words(item.status)} &middot; {words(item.reason_code)}</h4><p>{item.question}</p>
        {item.guidance && <p><strong>Supervisor guidance:</strong> {item.guidance}</p>}
        {!action && !detail.intervention_pending && activeState(detail.state) && ["requested", "under_review"].includes(item.status) && <div className="form-actions">
          {(["review", "return", "resolve"] as const).map((value) => <button className="secondary" key={value} onClick={() =>
            setAction({ action: value, expected_record_version: detail.record_version,
              escalation_id: item.escalation_id, expected_escalation_version: item.version })}>
            {value === "return" ? "Return for follow-up" : value === "review" ? "Review escalation" : "Resolve escalation"}</button>)}</div>}
      </article>)}
      {action && <SupervisorActionForm key={`${action.action}:${action.escalation_id || ""}`} session={session}
        path={`/api/supervisor/cases/${caseId}/actions`} initial={action} targets={targets}
        onDone={() => { setAction(undefined); setRefresh((value) => value + 1); }} />}
      <h3>Case and supervisory history</h3>{!detail.history.length && <p>No case history recorded.</p>}
      <ol className="supervisor-history">{detail.history.map((item) => <li key={item.event_id}>
        <strong>{words(item.action)}</strong> &middot; {item.actor_role} &middot; {date(item.occurred_at)}
        {item.actor_id && <p className="hint">Actor {item.actor_id}</p>}<p>{item.reason}</p></li>)}</ol>
    </>}
  </section>;
}

export function ExaminerEscalation({ session, item }: { session: Session; item: { case_id: string; record_version: number } }) {
  const [open, setOpen] = useState(false);
  const [items, setItems] = useState<Escalation[]>([]);
  const [error, setError] = useState("");
  const [refresh, setRefresh] = useState(0);
  useEffect(() => {
    let active = true;
    void request<{ escalations: Escalation[] }>(session, `/api/cases/${item.case_id}/escalations`)
      .then((result) => { if (active) setItems(result.escalations); })
      .catch((cause: unknown) => { if (active) setError(message(cause)); });
    return () => { active = false; };
  }, [session, item.case_id, refresh]);
  return <section className="panel examiner-assessment"><h2>Supervisor follow-up</h2>
    {error && <p className="error" role="alert">{error}</p>}
    {items.map((escalation) => <p key={escalation.escalation_id}><strong>{words(escalation.status)}:</strong> {escalation.question}
      {escalation.guidance && <> &mdash; Supervisor guidance: {escalation.guidance}</>}</p>)}
    {!open && <button className="secondary" disabled={items.some((entry) => ["requested", "under_review"].includes(entry.status))}
      onClick={() => setOpen(true)}>Request supervisor review</button>}
    {open && <SupervisorActionForm session={session} path={`/api/cases/${item.case_id}/escalations`}
      initial={{ action: "escalate", expected_record_version: item.record_version }}
      onDone={() => { setOpen(false); setRefresh((value) => value + 1); }} />}
  </section>;
}
