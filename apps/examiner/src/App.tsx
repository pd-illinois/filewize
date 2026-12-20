import type { AccountInfo } from "@azure/msal-browser";
import { useEffect, useRef, useState } from "react";
import { Brand } from "../../portal/src/Brand";
import { SignedInIdentity } from "../../portal/src/SignedInIdentity";
import { Icon } from "../../portal/src/Icon";
import { FilingProgress } from "../../portal/src/FilingProgress";
import type { TaxpayerCase } from "../../portal/src/api";
import { ClaimJourneyPanel } from "./ClaimJourney";
import { createSession, signIn, signOut, type Configuration, type Session } from "./auth";
import { request, response, streamNotices, type Claim, type Notice } from "./api";
import { canDecide, decisionStatus, type Queue, type QueueItem } from "./queue";
import { SupervisorOverview, type SupervisorSummary } from "./SupervisorOverview";
import { ExaminerEscalation, SupervisorWorkspace, supervisorViews, type SupervisorView } from "./SupervisorWorkspace";
import { HelpInquiriesPanel } from "./HelpInquiries";
import { EvidencePackagePanel } from "./EvidencePackage";

type View = "incoming" | "assigned" | "notifications" | "journey" | "help" | SupervisorView;
const emptyQueue: Queue = { cases: [], decisions: [], publisher: "unavailable" };
const message = (error: unknown) => error instanceof Error ? error.message : "The request failed.";
const money = (value: number | undefined) => value === undefined ? "Not recorded"
  : new Intl.NumberFormat("en-US", { style: "currency", currency: "USD" }).format(value / 100);
const states: TaxpayerCase["state"][] = ["Submitted", "Assessing", "AwaitingTaxpayer",
  "NeedsExaminerReview", "DecisionRecorded", "ExecutionPending", "HoldReleased", "Held"];
const knownState = (value: string): value is TaxpayerCase["state"] => states.some((state) => state === value);
const label = (state: string) => ({
  Assessing: "Under review", AwaitingTaxpayer: "Action needed", NeedsExaminerReview: "Examiner review",
  DecisionRecorded: "Decision recorded", ExecutionPending: "Processing", HoldReleased: "Hold released",
  Held: "On hold", Submitted: "Submitted", local_ack_pending: "Acknowledgment pending",
  recovery_required: "Recovery required",
}[state] || "Update pending");

function routeClaim() {
  const match = /^#\/claims\/([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})$/i.exec(location.hash);
  return match?.[1];
}

export function App() {
  const [session, setSession] = useState<Session>();
  const [account, setAccount] = useState<AccountInfo | null>(null);
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  useEffect(() => {
    let active = true;
    let current: Session | undefined;
    void fetch("/configuration").then(async (result) => {
      if (!result.ok) throw new Error("Workbench configuration is unavailable.");
      const configuration = await result.json() as Configuration;
      if (!active) return;
      if (!configuration.configured) throw new Error("Workforce sign-in is not configured.");
      current = await createSession(configuration, (next) => { if (active) setAccount(next); });
      if (active) setSession(current); else current.dispose();
    }).catch((cause: unknown) => { if (active) setError(message(cause)); });
    return () => { active = false; current?.dispose(); };
  }, []);
  async function login() {
    if (!session || busy) return;
    setBusy(true); setError("");
    try { await signIn(session); } catch (cause) { setError(message(cause)); }
    finally { setBusy(false); }
  }
  if (account && session) return <Workbench
    key={`${account.homeAccountId}:${account.localAccountId}:${account.tenantId}`}
    account={account} session={session} />;
  return <div className="login-screen">
    <header className="login-header"><Brand subtitle="Examiner workbench" /></header>
    <main className="login-main">
      <section className="login-panel">
        <div className="login-brand-panel">
          <img className="primary-logo" src="/brand/primary-logo.png" alt="Filewize. Your identity. Your return. Protected." />
          <p className="brand-panel-caption">Clarity for every claim.</p>
        </div>
        <div className="login-card"><p className="eyebrow">Your review workspace</p>
          <h1>Welcome to Filewize</h1><p className="intro">Your assignments. A clear next step.</p>
          {error && <p className="error" role="alert">{error}</p>}
          <button className="login-button" disabled={!session || busy} onClick={() => void login()}>
            {busy ? "Signing in..." : "Sign in to workbench"}<Icon name="arrow" />
          </button>
          <p className="secure-note"><Icon name="lock" />Secure Microsoft sign-in</p>
          <p className="hint login-disclosure">Filewize educational prototype. Sample documents only.
            No real identity proofing or refund payments. In Teams, logout clears this workbench
            session; it does not sign you out of Teams.</p>
        </div>
      </section>
    </main>
  </div>;
}

function Workbench({ account, session }: { account: AccountInfo; session: Session }) {
  const [view, setView] = useState<View>("assigned");
  const [menu, setMenu] = useState(false);
  const [roles, setRoles] = useState<string[]>([]);
  const [queue, setQueue] = useState<Queue>(emptyQueue);
  const [supervisorRefresh, setSupervisorRefresh] = useState(0);
  const [supervisorEnabled, setSupervisorEnabled] = useState(false);
  const [overview, setOverview] = useState<SupervisorSummary>();
  const [notices, setNotices] = useState<Notice[]>([]);
  const [toast, setToast] = useState<Notice>();
  const [connectionError, setConnectionError] = useState("");
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const [selected, setSelected] = useState(routeClaim);
  const [filter, setFilter] = useState("all");
  const active = useRef(false);
  const heading = useRef<HTMLHeadingElement>(null);
  const [pending, setPending] = useState<{
    caseId: string; request_id: string; expected_record_version: number;
    action: "release_hold_simulated" | "retain_hold"; rationale: string;
  }>();

  useEffect(() => {
    active.current = true;
    void run(async () => {
      const access = await request<{ roles: string[]; supervisor_workspace?: boolean }>(session, "/api/access");
      if (!active.current) return;
      setRoles(access.roles);
      setSupervisorEnabled(access.supervisor_workspace === true);
      if (access.roles.includes("Examiner")) await refresh();
      else if (access.roles.includes("Supervisor")) {
        setView("supervisor"); await refresh("supervisor", access.supervisor_workspace === true);
      }
    });
    const changed = () => setSelected(routeClaim());
    window.addEventListener("hashchange", changed);
    return () => { active.current = false; window.removeEventListener("hashchange", changed); };
  }, []);

  useEffect(() => {
    if (!roles.includes("Examiner") || !queue.notifications || queue.notifications === "not_configured") return;
    const controller = new AbortController();
    let ready = false;
    let known = new Set<string>();
    let timeout: ReturnType<typeof setTimeout>;
    async function connect() {
      try {
        await streamNotices(session, controller.signal, (items) => {
          if (controller.signal.aborted) return;
          if (ready) {
            const latest = items.find((item) => !known.has(item.notification_id) && !item.read);
            if (latest) { setToast(latest); void run(() => refresh()); }
          }
          known = new Set([...known, ...items.map((item) => item.notification_id)]);
          ready = true;
          setNotices(items); setConnectionError("");
        });
      } catch (cause) {
        if (!controller.signal.aborted) setConnectionError(`Live notifications disconnected. ${message(cause)} Reconnecting.`);
      }
      if (!controller.signal.aborted) timeout = setTimeout(() => void connect(), 3000);
    }
    void connect();
    return () => { controller.abort(); clearTimeout(timeout); };
  }, [roles.join(","), queue.notifications]);

  async function run(action: () => Promise<void>) {
    if (!active.current) return;
    setBusy(true); setError("");
    try { await action(); } catch (cause) { if (active.current) setError(message(cause)); }
    finally { if (active.current) setBusy(false); }
  }
  async function refresh(next: View = view, enhanced = supervisorEnabled) {
    if (next === "journey" || next === "help") return;
    if (next.startsWith("supervisor")) {
      if (enhanced) {
        if (active.current) setSupervisorRefresh((value) => value + 1);
      } else {
        const result = await request<SupervisorSummary>(session, "/api/supervisor/overview");
        if (active.current) setOverview(result);
      }
    } else {
      const result = await request<Queue>(session, "/api/queue");
      if (active.current) setQueue(result);
    }
  }
  function navigate(next: View) {
    setView(next); setMenu(false); location.hash = `/${next}`; setSelected(undefined);
    void run(() => refresh(next)); requestAnimationFrame(() => heading.current?.focus());
  }
  function open(caseId: string) {
    location.hash = `/claims/${caseId}`; setSelected(caseId);
    setView("assigned"); setMenu(false); setToast(undefined);
    for (const notice of notices.filter((item) => item.case_id === caseId && !item.read))
      void run(async () => {
        await request(session, `/api/notifications/${notice.notification_id}/read`, {});
        if (active.current) setNotices((items) => items.map((item) =>
          item.notification_id === notice.notification_id ? { ...item, read: true } : item));
      });
  }
  async function decide(item: QueueItem, action: "release_hold_simulated" | "retain_hold") {
    const current = pending || { caseId: item.case_id, request_id: crypto.randomUUID(),
      expected_record_version: item.record_version, action,
      rationale: action === "retain_hold" ? "additional_review_required" : "reviewed_synthetic_evidence" };
    setPending(current);
    const { caseId, ...body } = current;
    await request(session, `/api/cases/${caseId}/decisions`, body);
    if (!active.current) return;
    rememberDecision(caseId, body.request_id);
    setPending(undefined); await refresh();
  }
  function rememberDecision(caseId: string, requestId: string) {
    setQueue((current) => ({ ...current, decisions: [
      ...current.decisions.filter((decision) => decision.request_id !== requestId),
      { case_id: caseId, request_id: requestId, delivery: "pending" },
    ] }));
  }
  const unread = notices.filter((item) => !item.read);
  const incoming = new Set(unread.map((item) => item.case_id));
  const items = queue.cases.filter((item) => (view !== "incoming" || incoming.has(item.case_id))
    && (filter === "all" || item.state === filter));
  const supervisorView = supervisorViews.find(([key]) => key === view);
  const title = selected ? "Claim details" : view === "incoming" ? "Incoming claims"
    : view === "notifications" ? "Notifications" : view === "journey" ? "Claim journey" : view === "help" ? "Help inquiries" : supervisorView ? `Supervisor ${supervisorView[1].toLowerCase()}` : "Assigned claims";
  return <div className="workspace examiner-workspace">
    <a className="skip-link" href="#main-content">Skip to content</a>
    <aside className="sidebar"><Brand subtitle={supervisorView ? "Supervisor workspace" : "Examiner workbench"} />
      <button className="secondary mobile-menu" aria-expanded={menu} aria-controls="examiner-nav"
        onClick={() => setMenu(!menu)}><Icon name="menu" />Menu</button>
      <p className="nav-caption">Your workspace</p>
      <nav className={`portal-nav${menu ? " is-open" : ""}`} id="examiner-nav" aria-label="Examiner navigation">
        {roles.includes("Examiner") && <>
          <button className="nav-item" aria-current={view === "incoming" ? "page" : undefined}
            onClick={() => navigate("incoming")}><Icon name="claim" />Incoming claims <span className="nav-count">{unread.length}</span></button>
          <button className="nav-item" aria-current={view === "assigned" ? "page" : undefined}
            onClick={() => navigate("assigned")}><Icon name="cases" />Assigned claims</button>
          <button className="nav-item" aria-current={view === "notifications" ? "page" : undefined}
            onClick={() => navigate("notifications")}><Icon name="info" />Notifications <span className="nav-count">{unread.length}</span></button>
          <button className="nav-item" aria-current={view === "journey" ? "page" : undefined}
            onClick={() => navigate("journey")}><Icon name="cases" />Claim journey</button>
          <button className="nav-item" aria-current={view === "help" ? "page" : undefined}
            onClick={() => navigate("help")}><Icon name="info" />Help inquiries</button>
        </>}
        {roles.includes("Supervisor") && supervisorViews.filter(([key]) => supervisorEnabled || key === "supervisor").map(([key, title]) => <button className="nav-item" key={key}
          aria-current={view === key ? "page" : undefined}
          onClick={() => navigate(key)}><Icon name="cases" />{title}</button>)}
      </nav>
      <div className="sidebar-note"><p className="hint">Filewize prototype<br />Sample documents only.
        No refund payment authority.</p></div>
    </aside>
    <div className="workspace-body">
      <header className="workspace-header"><span className="header-title">{title}</span>
        <div className="workbench-header-actions">
          {roles.includes("Examiner") && <button className="secondary notification-bell"
            aria-label={`Notifications, ${unread.length} unread`} onClick={() => navigate("notifications")}>
            <Icon name="info" /><span>{unread.length}</span>
          </button>}
          <SignedInIdentity account={account} onSignOut={() => signOut(session)} />
        </div>
      </header>
      <main className="workspace-main" id="main-content">
        <div className="page-heading"><p className="eyebrow">Every claim, a clear next step</p>
          <h1 ref={heading} tabIndex={-1}>{title}</h1>
          <p className="intro">Your authorized view of submitted claims and assessment progress.</p></div>
        {error && <p className="error" role="alert">{error}</p>}
        {connectionError && <p className="configuration" role="status">{connectionError}</p>}
        {roles.includes("Examiner") && queue.notifications !== "configured" && <p className="configuration" role="status">
          {queue.notifications === "unavailable" ? "Notification service is unavailable." : "Live notifications and submitted-claim details are awaiting service configuration."}
        </p>}
        {toast && <aside className="claim-toast" role="status"><strong>New claim assigned</strong>
          <p>{toast.claim_reference}</p><button onClick={() => open(toast.case_id)}>View claim</button>
          <button className="text-button" onClick={() => setToast(undefined)}>Dismiss</button></aside>}
        <div className="section-heading workbench-toolbar">
          {!selected && !supervisorView && view !== "notifications" && view !== "journey" && view !== "help" && <label>Status
            <select value={filter} onChange={(event) => setFilter(event.target.value)}><option value="all">All statuses</option>
              {[...new Set(queue.cases.map((item) => item.state))].map((state) =>
                <option key={state} value={state}>{label(state)}</option>)}</select></label>}
          <button className="secondary" disabled={busy} onClick={() => void run(() => refresh())}>
            <Icon name="refresh" />{busy ? "Loading..." : "Refresh"}
          </button>
        </div>
        {pending && <p className="configuration" role="status">Decision submission is unconfirmed.
          <button className="text-button" disabled={busy} onClick={() => void run(async () => {
            const { caseId, ...body } = pending;
            await request(session, `/api/cases/${caseId}/decisions`, body);
            if (active.current) {
              rememberDecision(caseId, body.request_id); setPending(undefined); await refresh();
            }
          })}>Retry the same decision</button></p>}
        {supervisorView && supervisorEnabled && <SupervisorWorkspace session={session} view={supervisorView[0]} refreshKey={supervisorRefresh} />}
        {supervisorView && !supervisorEnabled && <>
          <p className="configuration">Enhanced case oversight awaits scoped activation. Existing aggregate oversight remains read-only.</p>
          {overview && <SupervisorOverview summary={overview} />}
        </>}
        {view === "journey" && roles.includes("Examiner") && <ClaimJourneyPanel session={session} />}
        {view === "help" && !selected && roles.includes("Examiner") && <HelpInquiriesPanel session={session} onOpen={open} />}
        {view === "notifications" && <section className="panel" aria-label="Notification history">
          <h2>Your notifications</h2>{!notices.length && <p>No notifications are loaded.</p>}
          <ul className="workbench-notices">{notices.map((notice) => <li key={notice.notification_id}>
            <div><strong>{notice.read ? "Claim assigned" : "New claim assigned"}: {notice.claim_reference}</strong>
              <p className="hint">{new Date(notice.created_at).toLocaleString()} &middot;
                Email {notice.email_state === "accepted" ? "accepted by provider, delivery not confirmed" : notice.email_state}</p></div>
            <button className="secondary" onClick={() => open(notice.case_id)}>View claim</button>
          </li>)}</ul>
        </section>}
        {roles.includes("Examiner") && selected && view !== "journey" && <ClaimDetails key={selected} session={session} caseId={selected}
          onBack={() => navigate("assigned")} />}
        {roles.includes("Examiner") && selected && view !== "journey" && <EvidencePackagePanel key={`package:${selected}`} session={session} caseId={selected} />}
        {roles.includes("Examiner") && !selected && view !== "notifications" && view !== "journey" && view !== "help" && !supervisorView && <div className="case-list">
          {!busy && !error && !items.length && <section className="panel empty"><h2>No {view === "incoming" ? "new" : "matching"} claims</h2>
            <p className="muted">Only claims assigned to your authenticated account appear here.</p></section>}
          {items.map((item) => <article className="panel case-card" key={item.case_id}>
            <div className="section-heading"><div><h2><button className="case-open" onClick={() => open(item.case_id)}>
              {item.tax_year ? `${item.tax_year} Pennsylvania tax filing` : "Assigned claim"}</button></h2>
              <p className="case-reference">Claim {item.claim_reference || item.case_id}</p></div>
              <span className="case-state">{label(item.state)}</span></div>
            <dl className="claim-summary"><div><dt>Taxpayer</dt><dd>{item.taxpayer_name || "Not recorded in this projection"}</dd></div>
              <div><dt>Refund requested</dt><dd>{money(item.requested_refund_cents)}</dd></div></dl>
            {knownState(item.state) && <FilingProgress state={item.state} />}
            <p className="hint">Updated {new Date(item.updated_at).toLocaleString()}. Projection updates do not confirm a local decision or payment.</p>
            <div className="case-meta"><span className="case-details-link">View submitted claim &rarr;</span></div>
          </article>)}
        </div>}
        {selected && queue.cases.filter((item) => item.case_id === selected).map((item) => <section className="panel examiner-assessment" key={item.case_id}>
          <h2>Assessment and examiner action</h2><p><strong>{label(item.state)}</strong></p>
          <p>Policy status: {item.reason?.replaceAll("_", " ") || "Assessment pending"}. Missing evidence is not a fraud conclusion.</p>
          <p>Document completeness: {item.document_status || "Unavailable"}. Separate identity proofing:
            {" "}{item.proofing_status || "Unavailable"} ({item.proofing_source || "none"}).</p>
          <p>Risk result: {item.risk_status === "simulated" ? `Authored simulator score ${item.risk_score}` : "Unavailable"}.</p>
          {queue.decisions.filter((decision) => decision.case_id === item.case_id).map((decision) =>
            <p role="status" key={decision.request_id}>Decision: {decisionStatus(item, decision).replaceAll("_", " ")}</p>)}
          <div className="form-actions"><button disabled={busy || Boolean(pending) || !canDecide(item, queue.decisions) || item.reason !== "high_risk"}
            onClick={() => void run(() => decide(item, "release_hold_simulated"))}>Request simulated hold release</button>
            <button className="secondary" disabled={busy || Boolean(pending) || !canDecide(item, queue.decisions)}
              onClick={() => void run(() => decide(item, "retain_hold"))}>Retain hold for review</button></div>
          {queue.publisher === "unavailable" && <p className="configuration">Decision publishing is unavailable. Saved decisions remain pending local acknowledgment.</p>}
        </section>)}
        {selected && queue.supervisor_workspace && queue.cases.filter((item) => item.case_id === selected
          && (item.state === "recovery_required" || ["Submitted", "Assessing", "AwaitingTaxpayer", "NeedsExaminerReview"].includes(item.state))).map((item) =>
          <ExaminerEscalation key={`escalation:${item.case_id}`} session={session} item={item} />)}
      </main>
      <footer className="workspace-footer">Filewize prototype &middot; Cloud projections are not the authoritative local ledger.
        No real proofing or refund payment provider is connected.</footer>
    </div>
  </div>;
}

function ClaimDetails({ session, caseId, onBack }: { session: Session; caseId: string; onBack: () => void }) {
  const [claim, setClaim] = useState<Claim>();
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const [attempt, setAttempt] = useState(0);
  const active = useRef(false);
  useEffect(() => {
    active.current = true; setError("");
    void request<Claim>(session, `/api/cases/${encodeURIComponent(caseId)}`).then((value) => {
      if (active.current) setClaim(value);
    }).catch((cause: unknown) => { if (active.current) setError(message(cause)); });
    return () => { active.current = false; };
  }, [caseId, attempt]);
  async function download(document: Claim["documents"][number]) {
    setBusy(true); setError("");
    try {
      const file = await response(session, `/api/cases/${caseId}/documents/${document.document_id}`);
      const blob = await file.blob();
      if (!active.current) return;
      const url = URL.createObjectURL(blob);
      const link = window.document.createElement("a");
      link.href = url;
      const extension = document.content_type === "application/pdf" ? "pdf" : document.content_type === "image/png" ? "png" : "jpg";
      link.download = `${claim!.claim_reference}-${document.document_type}-${document.document_id}.${extension}`;
      window.document.body.append(link); link.click(); link.remove();
      setTimeout(() => URL.revokeObjectURL(url), 1000);
    } catch (cause) { if (active.current) setError(message(cause)); }
    finally { if (active.current) setBusy(false); }
  }
  async function downloadSummary() {
    setBusy(true); setError("");
    try {
      const file = await response(session, `/api/cases/${encodeURIComponent(caseId)}/summary`);
      const blob = await file.blob();
      if (!active.current) return;
      const url = URL.createObjectURL(blob);
      const link = window.document.createElement("a");
      link.href = url;
      link.download = `${claim!.claim_reference}-case-summary.docx`;
      window.document.body.append(link); link.click(); link.remove();
      setTimeout(() => URL.revokeObjectURL(url), 1000);
    } catch (cause) { if (active.current) setError(message(cause)); }
    finally { if (active.current) setBusy(false); }
  }
  return <section className="filing-details" aria-label="Submitted claim">
    <button className="secondary back-to-filings" onClick={onBack}>Back to assigned claims</button>
    {error && <div className="error" role="alert">{error}
      <button className="secondary" onClick={() => setAttempt((value) => value + 1)}>Retry details</button></div>}
    {!claim && !error && <p className="notice" role="status">Loading submitted claim...</p>}
    {claim && <>
      <section className="panel"><h2>Claim {claim.claim_reference}</h2>
        <p className="hint">Submitted {new Date(claim.submitted_at).toLocaleString()}. Read-only values confirmed when filed.</p>
        <dl className="submitted-information">
          <div><dt>Full name</dt><dd>{claim.confirmed_information?.full_name || "Not recorded"}</dd></div>
          <div><dt>Address</dt><dd className="submitted-address">{claim.confirmed_information?.address || "Not recorded"}</dd></div>
          <div><dt>Total PA taxable income</dt><dd>{money(claim.confirmed_information?.total_income_cents)}</dd></div>
          <div><dt>Refund requested</dt><dd>{money(claim.requested_refund_cents)}</dd></div>
          <div><dt>Tax year</dt><dd>{claim.tax_year}</dd></div>
        </dl></section>
      <section className="panel"><h2>Case summary</h2>
        <p className="hint">A Word summary the Examiner Assistant builds on request in Teams (for example, "Build a case summary for {claim.claim_reference}"). It lists statuses, codes and links only and records no decision.</p>
        <button className="secondary" disabled={busy} onClick={() => void downloadSummary()}>Download case summary (.docx)</button></section>
      <section className="panel"><h2>Submitted documents</h2>
        <p className="configuration">Sample documents only. Files have not been malware-scanned. Downloads are attachments, not clean-evidence assertions.</p>
        {!claim.documents.length && <p>No submitted documents were recorded.</p>}
        <ul className="submitted-documents">{claim.documents.map((document, index) => <li key={document.document_id}>
          <div><strong>{document.document_type === "w2" ? "W-2 form" : document.document_type === "pa40" ? "PA-40 form" : "Driver's license"}</strong>
            <p className="hint">Document {index + 1} &middot; {(document.size_bytes / 1024).toFixed(1)} KB</p></div>
          <button className="secondary" disabled={busy} onClick={() => void download(document)}>Download</button>
        </li>)}</ul></section>
    </>}
  </section>;
}
