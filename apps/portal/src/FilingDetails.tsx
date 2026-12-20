import { useEffect, useMemo, useRef, useState } from "react";
import { downloadClaimDocument, getSubmittedClaim, type SubmittedClaim, type UploadedDocument } from "./api";
import { documentCategories } from "./documents";
import { FilingNextStep, FilingProgress, FilingStatus } from "./FilingProgress";
import { VerificationFlow } from "./VerificationFlow";
import { createVerificationApi } from "./verificationApi";

// Mirrors the backend's challenge-eligible states; the backend remains authoritative.
const verificationStates: ReadonlySet<string> = new Set(["Submitted", "Assessing", "AwaitingTaxpayer", "NeedsExaminerReview", "Held"]);

const money = (cents: number) => new Intl.NumberFormat("en-US", { style: "currency", currency: "USD" }).format(cents / 100);
const message = (error: unknown) => error instanceof Error ? error.message : "The request could not be completed.";

export function FilingDetails({ caseId, onBack }: { caseId: string; onBack: () => void }) {
  const [claim, setClaim] = useState<SubmittedClaim>();
  const [error, setError] = useState("");
  const [loading, setLoading] = useState(true);
  const [retry, setRetry] = useState(0);
  const [downloading, setDownloading] = useState("");
  const [downloadError, setDownloadError] = useState("");
  const active = useRef(false);
  const inFlight = useRef(false);
  const title = useRef<HTMLHeadingElement>(null);
  const verificationApi = useMemo(() => createVerificationApi(caseId), [caseId]);

  useEffect(() => {
    active.current = true;
    return () => { active.current = false; };
  }, []);

  useEffect(() => {
    let current = true;
    setLoading(true); setError(""); setClaim(undefined);
    void getSubmittedClaim(caseId).then((result) => {
      if (current) setClaim(result);
    }).catch((cause: unknown) => {
      if (current) setError(message(cause));
    }).finally(() => {
      if (current) { setLoading(false); requestAnimationFrame(() => title.current?.focus()); }
    });
    return () => { current = false; };
  }, [caseId, retry]);

  async function download(document: UploadedDocument) {
    if (inFlight.current) return;
    inFlight.current = true;
    setDownloading(document.document_id); setDownloadError("");
    try {
      const blob = await downloadClaimDocument(caseId, document.document_id);
      if (!active.current) return;
      const extension = { "application/pdf": "pdf", "image/png": "png", "image/jpeg": "jpg" }[document.content_type];
      const url = URL.createObjectURL(blob);
      const link = window.document.createElement("a");
      link.href = url;
      link.download = `${claim!.claim_reference}-${document.document_type}-${document.document_id}.${extension}`;
      window.document.body.append(link);
      link.click(); link.remove();
      window.setTimeout(() => URL.revokeObjectURL(url), 1000);
    } catch (cause) {
      if (active.current) setDownloadError(message(cause));
    } finally {
      inFlight.current = false;
      if (active.current) setDownloading("");
    }
  }

  return <section className="filing-details" aria-label="Submitted claim details" aria-busy={loading}>
    <button className="secondary back-to-filings" onClick={onBack}>Back to your filings</button>
    <h2 ref={title} tabIndex={-1}>Submitted claim details</h2>
    {loading && <p className="notice" role="status">Loading your submitted claim...</p>}
    {error && <div className="error" role="alert"><p>{error}</p>
      <button className="secondary" onClick={() => setRetry((value) => value + 1)}>Retry details</button>
    </div>}
    {claim && <>
      <section className="panel" aria-labelledby="submitted-filing-title">
        <div className="section-heading">
          <div><h3 id="submitted-filing-title">{claim.tax_year} Pennsylvania tax filing</h3>
            <p className="case-reference">Claim {claim.claim_reference}</p></div>
          <FilingStatus state={claim.state} />
        </div>
        <FilingProgress state={claim.state} />
        <FilingNextStep item={claim} />
        <div className="case-meta">
          <span>Submitted <time dateTime={claim.submitted_at}>{new Date(claim.submitted_at).toLocaleString()}</time></span>
          <span>Updated <time dateTime={claim.updated_at}>{new Date(claim.updated_at).toLocaleString()}</time></span>
        </div>
      </section>
      {verificationStates.has(claim.state) && <VerificationFlow api={verificationApi} />}
      <section className="panel" aria-labelledby="submitted-information-title">
        <h3 id="submitted-information-title">Information submitted</h3>
        <p className="hint">Read-only information saved when you filed, including any corrections you confirmed.</p>
        <dl className="submitted-information">
          <div><dt>Full name</dt><dd>{claim.confirmed_information?.full_name ?? "Not recorded with this filing"}</dd></div>
          <div><dt>Address</dt><dd className="submitted-address">{claim.confirmed_information?.address ?? "Not recorded with this filing"}</dd></div>
          <div><dt>Total PA taxable income</dt><dd>{claim.confirmed_information ? money(claim.confirmed_information.total_income_cents) : "Not recorded with this filing"}</dd></div>
          <div><dt>Refund requested</dt><dd>{money(claim.requested_refund_cents)}</dd></div>
          <div><dt>Tax year</dt><dd>{claim.tax_year}</dd></div>
        </dl>
        {!claim.confirmed_information && <p className="hint">This earlier filing has no saved confirmation snapshot. We have not recreated it from document extraction.</p>}
      </section>
      <section className="panel" aria-labelledby="submitted-documents-title">
        <h3 id="submitted-documents-title">Submitted documents</h3>
        <p className="configuration">Sample documents only. These files have not been malware-scanned.
          Downloads are attachments, not an inline preview or a clean-evidence guarantee.</p>
        <p className="hint">Documents are labeled by category; original filenames were not retained.</p>
        {downloadError && <p className="error" role="alert">{downloadError}</p>}
        {claim.documents.length === 0 ? <p>No uploaded documents were recorded with this filing.</p>
          : <ul className="submitted-documents">{claim.documents.map((document, index) => {
            const label = documentCategories.find((category) => category.type === document.document_type)!.label;
            const format = document.content_type === "application/pdf" ? "PDF" : document.content_type === "image/png" ? "PNG" : "JPG";
            return <li key={document.document_id}>
              <div><strong>{label}</strong>
                <p className="hint">Document {index + 1} &middot; {format} &middot; {(document.size_bytes / 1024).toFixed(1)} KB</p></div>
              <button className="secondary" disabled={Boolean(downloading)} onClick={() => void download(document)}
                aria-label={`Download ${label}, document ${index + 1}`}>
                {downloading === document.document_id ? "Downloading..." : "Download"}
              </button>
            </li>;
          })}</ul>}
      </section>
    </>}
  </section>;
}
