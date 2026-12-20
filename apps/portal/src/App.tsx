import { useEffect, useRef, useState } from "react";
import type { AccountInfo } from "@azure/msal-browser";
import { listCases, type TaxpayerCase } from "./api";
import { identityConfigured, signIn, signOut, subscribeAccount } from "./auth";
import { Brand } from "./Brand";
import { Icon } from "./Icon";
import { SignedInIdentity } from "./SignedInIdentity";
import { ClaimForm } from "./ClaimForm";
import { HelpChat } from "./HelpChat";
import { FilingDetails } from "./FilingDetails";
import { FilingNextStep, FilingProgress, FilingStatus } from "./FilingProgress";

const pages = [
  { id: "claim", label: "File New Claim", icon: "claim" },
  { id: "cases", label: "Your Cases", icon: "cases" },
  { id: "help", label: "TaxPayer Help", icon: "help" },
] as const;
type Page = typeof pages[number]["id"];

function errorMessage(cause: unknown) {
  return cause instanceof Error ? cause.message : "The request could not be completed.";
}

function AssessmentNotice() {
  return <aside className="notice"><Icon name="info" />
    <p><strong>Saved is just the first step.</strong> Assessment is asynchronous.
      Saving a filing does not mean assessed, identity verified, hold released, or refund paid.</p>
  </aside>;
}

function Login() {
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [canRestart, setCanRestart] = useState(false);

  async function login(restart = false) {
    setBusy(true);
    setError("");
    setCanRestart(false);
    try { await signIn(restart); }
    catch (cause) {
      const interrupted = typeof cause === "object" && cause !== null
        && "errorCode" in cause && cause.errorCode === "interaction_in_progress";
      setCanRestart(interrupted);
      setError(interrupted
        ? "Another Microsoft sign-in is still marked as active. Finish it in the existing sign-in window. If that window was closed or interrupted, close any remaining sign-in popup, then choose Restart sign-in."
        : errorMessage(cause));
    }
    finally { setBusy(false); }
  }

  return <div className="login-screen">
    <header className="login-header"><Brand /></header>
    <main className="login-main" id="main-content">
      <section className="login-panel" aria-labelledby="login-title">
        <div className="login-brand-panel">
          <img className="primary-logo" src="/brand/primary-logo.png" width="1200" height="674"
            alt="Filewize. Your identity. Your return. Protected." fetchPriority="high" />
          <p className="brand-panel-caption">One workspace. A clear next step.</p>
        </div>
        <div className="login-card">
          <p className="eyebrow">Clarity at every step</p>
          <h1 id="login-title">Welcome to Filewize</h1>
          <p className="intro">Your filings. Your progress. One place.</p>
          {!identityConfigured && <p className="configuration" role="status">
            Sign-in is unavailable until approved Entra application registrations are configured.
            No anonymous or simulated identity is substituted.
          </p>}
          {error && <p className="error" role="alert">{error}</p>}
          <button className="login-button" disabled={!identityConfigured || busy}
            aria-busy={busy} onClick={() => void login(canRestart)}>
            {busy ? "Signing in..." : canRestart ? "Restart sign-in" : "Sign in with Microsoft"}<Icon name="arrow" />
          </button>
          <button type="button" className="secondary signup-button" disabled
            title="Sign-up is coming soon.">
            Not a member? Sign up Now
          </button>
          <p className="secure-note"><Icon name="lock" />Secure sign-in with your Microsoft account</p>
          <p className="hint login-disclosure">Educational prototype: never enter actual tax information.</p>
        </div>
      </section>
    </main>
    <footer className="login-footer">Filewize taxpayer portal &middot; Built for clarity. Designed for confidence.</footer>
  </div>;
}

export function App() {
  const [account, setAccount] = useState<AccountInfo | null>(null);
  useEffect(() => subscribeAccount(setAccount), []);
  return account
    ? <Workspace key={`${account.homeAccountId}:${account.localAccountId}:${account.tenantId}`} account={account} />
    : <Login />;
}

function Workspace({ account }: { account: AccountInfo }) {
  const [page, setPage] = useState<Page>("cases");
  const [menuOpen, setMenuOpen] = useState(false);
  const heading = useRef<HTMLHeadingElement>(null);
  const active = useRef(false);
  const caseRequest = useRef(0);
  const [cases, setCases] = useState<TaxpayerCase[]>([]);
  const [loadingCases, setLoadingCases] = useState(true);
  const [casesLoaded, setCasesLoaded] = useState(false);
  const [caseError, setCaseError] = useState("");
  const [selectedCase, setSelectedCase] = useState<string>();
  const restoreCaseFocus = useRef<string | undefined>(undefined);

  useEffect(() => {
    if (page === "cases" && !selectedCase && restoreCaseFocus.current) {
      document.getElementById(`filing-open-${restoreCaseFocus.current}`)?.focus();
      restoreCaseFocus.current = undefined;
    }
  }, [page, selectedCase]);

  useEffect(() => {
    active.current = true;
    void loadCases();
    return () => { active.current = false; caseRequest.current += 1; };
  }, []);

  async function loadCases() {
    const request = ++caseRequest.current;
    setLoadingCases(true);
    setCaseError("");
    try {
      const loaded = await listCases();
      if (active.current && request === caseRequest.current) {
        setCases(loaded);
        setCasesLoaded(true);
      }
    } catch (cause) {
      if (active.current && request === caseRequest.current) setCaseError(errorMessage(cause));
    } finally {
      if (active.current && request === caseRequest.current) setLoadingCases(false);
    }
  }

  function navigate(next: Page) {
    setPage(next);
    setSelectedCase(undefined);
    setMenuOpen(false);
    if (next === "cases") void loadCases();
    requestAnimationFrame(() => heading.current?.focus());
  }

  const currentPage = pages.find((item) => item.id === page)!;
  return <div className="workspace">
    <a className="skip-link" href="#main-content">Skip to content</a>
    <aside className="sidebar">
      <Brand />
      <button className="secondary mobile-menu" aria-label="Toggle navigation" aria-expanded={menuOpen}
        aria-controls="portal-navigation" onClick={() => setMenuOpen(!menuOpen)}><Icon name="menu" />Menu</button>
      <p className="nav-caption">Your workspace</p>
      <nav id="portal-navigation" className={`portal-nav${menuOpen ? " is-open" : ""}`} aria-label="Taxpayer navigation">
        {pages.map((item) => <button key={item.id} className="nav-item"
          aria-current={page === item.id ? "page" : undefined} onClick={() => navigate(item.id)}>
          <Icon name={item.icon} />{item.label}
        </button>)}
      </nav>
      <div className="sidebar-note">
        <p className="hint">Filewize prototype<br />Sample documents only. Never enter real tax information.</p>
      </div>
    </aside>
    <div className="workspace-body">
      <header className="workspace-header">
        <span className="header-title">{currentPage.label}</span>
        <SignedInIdentity account={account} onSignOut={signOut} />
      </header>
      <main className="workspace-main" id="main-content">
        <div className="page-heading">
          <p className="eyebrow">Your filing, with clarity</p>
          <h1 ref={heading} tabIndex={-1}>{currentPage.label}</h1>
          <p className="intro">{page === "cases" ? "A clear view of your filings and what happens next."
            : page === "claim" ? "Upload your documents, review the details, and file your claim."
              : "A little guidance for every step of your filing."}</p>
        </div>
        {page === "cases" && (selectedCase
          ? <FilingDetails key={selectedCase} caseId={selectedCase} onBack={() => {
            restoreCaseFocus.current = selectedCase;
            setSelectedCase(undefined);
            void loadCases();
          }} />
          : <>
          <AssessmentNotice />
          <section aria-labelledby="cases-heading" aria-busy={loadingCases}>
            <div className="section-heading">
              <div><h2 id="cases-heading">Your filings</h2>
                <p className="hint">Only cases associated with your signed-in account appear here.</p></div>
              <button className="secondary" disabled={loadingCases} onClick={() => void loadCases()}>
                <Icon name="refresh" />Refresh
              </button>
            </div>
            {loadingCases && <p className="notice" role="status">Loading your cases...</p>}
            {caseError && <p className="error" role="alert">{caseError}
              {casesLoaded && " Previously loaded cases may be out of date."} Use Refresh to try again.</p>}
            {!loadingCases && !caseError && casesLoaded && cases.length === 0 && <div className="panel empty">
              <span className="empty-symbol"><Icon name="cases" /></span>
              <h2>No cases yet</h2>
              <p className="muted">When you file a claim, you can follow its progress and next steps here.</p>
              <button onClick={() => navigate("claim")}><Icon name="claim" />File New Claim</button>
            </div>}
            <div className="case-list">
              {cases.map((item) => <article className="panel case-card" key={item.case_id}>
                <div className="section-heading">
                  <div><h3><button className="case-open" id={`filing-open-${item.case_id}`}
                    onClick={() => setSelectedCase(item.case_id)}
                    aria-label={`View submitted claim ${item.claim_reference}`}>
                    {item.tax_year} Pennsylvania tax filing
                  </button></h3>
                    <p className="case-reference">Claim {item.claim_reference}</p></div>
                  <FilingStatus state={item.state} />
                </div>
                <FilingProgress state={item.state} />
                <FilingNextStep item={item} />
                <div className="case-meta">
                  <span>Updated <time dateTime={item.updated_at}>{new Date(item.updated_at).toLocaleString()}</time></span>
                  <span className="case-details-link">View submitted claim &rarr;</span>
                </div>
              </article>)}
            </div>
          </section>
        </>)}
        <div hidden={page !== "claim"}>
          <ClaimForm cases={cases} onCases={() => navigate("cases")} onHelp={() => navigate("help")} onSaved={(saved) => {
            setCases((previous) => [saved, ...previous.filter((item) => item.case_id !== saved.case_id)]);
            void loadCases();
          }} />
        </div>
        {page === "help" && <Help />}
      </main>
      <footer className="workspace-footer">Filewize prototype &middot; Independent agent reports go to the assigned examiner.
        No agent has payment authority.</footer>
    </div>
    <HelpChat />
  </div>;
}

function Help() {
  const questions = [
    ["How do I file a new claim?", "Open File New Claim and upload one sample W-2 and a sample driver's license. Choose Read my documents, then review the generated PA-40 draft. Correct the W-2 amounts if needed and recalculate before confirming. This is a sample-document project, not a real state tax filing service."],
    ["Where can I see my cases?", "Open Your Cases for each claim's short reference, current status, and progress tracker. Select a filing card to see your submitted information and download its documents. Use Refresh to request the latest status and next step. A different signed-in taxpayer cannot view your cases."],
    ["Does saving mean my filing is approved?", "No. Assessment is asynchronous. Saved does not mean assessed, identity verified, hold released, or refund paid. Follow the status and next step shown on your case; no completion timeline is promised."],
    ["What if my submission is unconfirmed?", "Use Retry the same submission on File New Claim. It keeps the original files, completed uploads, contents, and identifiers to avoid duplicates. Navigating within the workspace preserves that retry; reloading or leaving the portal does not. Keep the page open until confirmed. After a reload, check Your Cases before starting a replacement filing."],
    ["Why can I not sign in or load cases?", "Use your assigned Microsoft taxpayer account and complete the secure sign-in prompt. A blocked or unassigned account may require an administrator to resolve enrollment or application access. Service errors are shown in the portal; refresh cases after the issue is resolved. Never share passwords in chat."],
    ["Which documents and formats can I upload?", "Add one sample Pennsylvania W-2 and a sample driver's license as PNG, JPG/JPEG, or PDF. You can upload the license front and back as separate files. The portal generates the PA-40; do not upload one. Each file must be nonempty and at most 10 MB; the filing limit is 30 MB and 20 files. Uploads are privately quarantined and have not been malware-scanned. Never upload real taxpayer information. A document upload is not identity proofing or refund approval."],
  ];
  return <section className="panel" aria-labelledby="help-title">
    <div className="help-intro"><span className="empty-symbol"><Icon name="help" /></span>
      <div><h2 id="help-title">How can we help?</h2>
        <p className="muted">Straightforward answers, so you know what to do next.<br />
          This is general portal guidance, not case-specific advice.</p></div>
    </div>
    {questions.map(([question, answer]) => <details className="faq" key={question}>
      <summary>{question}</summary><p>{answer}</p>
    </details>)}
  </section>;
}
