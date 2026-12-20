import { useEffect, useMemo, useRef, useState, type FormEvent } from "react";
import {
  reviewDocuments, signPa40, submitFiling, uploadDocument,
  type DocumentReview, type DocumentReviewRequest, type Filing, type Pa40Signature, type TaxpayerCase,
  type UploadedDocument,
} from "./api";
import { Pa40SignaturePanel, type SignaturePart } from "./Pa40SignaturePanel";
import { DocumentFields } from "./DocumentFields";
import { DocumentPreview } from "./DocumentPreview";
import {
  documentContentType, emptyDocuments, filingDocumentCategories, validateDocuments, type FilingDocumentType,
} from "./documents";
import { FilingNextStep, FilingProgress, FilingStatus } from "./FilingProgress";
import { Icon } from "./Icon";
import { pa40Money, Pa40Snapshot } from "./Pa40Snapshot";
import { cameraConsentText, VerificationApiError, VerificationFlow } from "./VerificationFlow";
import {
  createFaceDraft, createFaceDraftApi, createVerificationApi, faceAvailability, heldRefStore,
  type FaceDraftCheck,
} from "./verificationApi";
import { FaceBeforeFiling } from "./FaceBeforeFiling";
import { createRepresentativeApi } from "./representativeApi";
import {
  AuthorizeProfessional, emptyPreparer, PreparerFields, preparerError, RepresentativeResult,
  type PreparerDraft,
} from "./RepresentativeFiling";

type Stage = "review" | "verify" | "face" | "file";
type FilingFor = "self" | "professional";
type CameraTest = "idle" | "ok" | "failed";
type Upload = { kind: FilingDocumentType; file: File; key: string; receipt?: UploadedDocument };
type Pending = { key: string; uploads: Upload[]; filing?: Filing };
type Correction = NonNullable<DocumentReviewRequest["correction"]>;
type TaxYear = NonNullable<DocumentReviewRequest["tax_year"]>;
const taxYears: readonly TaxYear[] = [2025, 2024, 2023, 2022, 2021, 2020];
const message = (error: unknown) => error instanceof Error ? error.message : "The request could not be completed.";
const draftFallbackError = "We could not start the camera check just now. Nothing was decided. Try again, or clear the consent box to continue without it; an examiner will review your claim.";
const draftErrors: Record<string, string> = {
  consent_version_mismatch: "The consent wording changed. Reload this page to continue.",
  face_draft_limit_reached: "Too many camera checks are open for this account. Clear the consent box to continue without it; an examiner will review your claim.",
  sign_in_expired: "Your sign-in has expired. Sign in again, then try this step again. Nothing was decided.",
  request_failed: "Your browser could not complete this request, so it may not have reached the service. Nothing was decided. Check your connection and try again.",
};
const dollars = (cents: number | null | undefined) => cents == null ? "" : (cents / 100).toFixed(2);
function draftForYear(result: DocumentReview, taxYear: TaxYear) {
  const draft = result.pa40_draft;
  if (draft?.tax_year !== taxYear || result.information.tax_year !== taxYear)
    throw new Error("The service did not return a PA-40 draft for the selected tax year.");
  return draft;
}

function w2Cents(value: string, limit: number) {
  if (!/^\d{1,10}(?:\.\d{1,2})?$/.test(value)) return null;
  const [whole, fraction = ""] = value.split(".");
  const cents = Number(whole) * 100 + Number(fraction.padEnd(2, "0"));
  return cents <= limit ? cents : null;
}

export function ClaimForm({ cases = [], onSaved, onCases, onHelp }: {
  cases?: TaxpayerCase[]; onSaved: (item: TaxpayerCase) => void; onCases: () => void; onHelp: () => void;
}) {
  const [taxYear, setTaxYear] = useState<TaxYear>(taxYears[0]);
  const [documents, setDocuments] = useState(emptyDocuments);
  const [sample, setSample] = useState(false);
  const [review, setReview] = useState<DocumentReview>();
  const [pending, setPending] = useState<Pending>();
  const [name, setName] = useState("");
  const [address, setAddress] = useState("");
  const [wages, setWages] = useState("");
  const [withholding, setWithholding] = useState("");
  const [dob, setDob] = useState("");
  const [confirmed, setConfirmed] = useState(false);
  const [correcting, setCorrecting] = useState(false);
  const [signature, setSignature] = useState<Pa40Signature>();
  const [error, setError] = useState("");
  const [progress, setProgress] = useState("");
  const [progressValue, setProgressValue] = useState<number>();
  const [saved, setSaved] = useState("");
  const [savedCase, setSavedCase] = useState<TaxpayerCase>();
  const [busy, setBusy] = useState(false);
  const [stage, setStage] = useState<Stage>("review");
  // Consent is held here until it is either sent with a pre-filing draft (when the backend
  // runs the camera check before filing) or saved after filing (the original order). No
  // camera image is ever kept by this page.
  const [cameraAvailable, setCameraAvailable] = useState<boolean>();
  const [consentVersion, setConsentVersion] = useState("");
  const [cameraConsent, setCameraConsent] = useState(false);
  const [cameraTest, setCameraTest] = useState<CameraTest>("idle");
  const [faceDraftId, setFaceDraftId] = useState<string>();
  const [faceCheck, setFaceCheck] = useState<FaceDraftCheck>();
  const [filedFaceRef, setFiledFaceRef] = useState<string | null>(null);
  // A tax professional's details are held in memory only, like the camera consent, and are
  // recorded after filing once the case exists.
  const [filingFor, setFilingFor] = useState<FilingFor>("self");
  const [preparer, setPreparer] = useState<PreparerDraft>(emptyPreparer);
  const representativeApi = useMemo(() => createRepresentativeApi(), []);
  const inFlight = useRef(false);
  const correctionRetry = useRef<(Correction & { key: string }) | undefined>(undefined);
  const active = useRef(false);
  const draftsOff = useRef(false);
  const draft = review?.pa40_draft;
  const wagesCents = w2Cents(wages, 100000000000);
  const withholdingCents = w2Cents(withholding, 100000000);
  const currentDraft = Boolean(draft
    && wagesCents === draft.wages_cents && withholdingCents === draft.withholding_cents);
  const draftReady = currentDraft && draft?.refund_cents != null && draft.balance_due_cents != null;
  useEffect(() => { active.current = true; return () => { active.current = false; }; }, []);
  useEffect(() => {
    if (stage !== "verify" || cameraAvailable !== undefined) return;
    void faceAvailability().then((result) => {
      if (!active.current) return;
      setConsentVersion(result.consentVersion); setCameraAvailable(result.available);
    });
  }, [stage, cameraAvailable]);
  const faceDraftApi = useMemo(
    () => faceDraftId ? createFaceDraftApi(faceDraftId) : undefined, [faceDraftId],
  );

  function resetVerification() {
    setStage("review"); setCameraConsent(false); setCameraTest("idle");
    setFaceDraftId(undefined); setFaceCheck(undefined); setFiledFaceRef(null);
    setFilingFor("self"); setPreparer(emptyPreparer());
  }
  function changeDocuments() {
    setPending(undefined); setReview(undefined); setConfirmed(false); setSignature(undefined); setError(""); setSaved("");
    correctionRetry.current = undefined;
    resetVerification();
  }
  async function testCamera() {
    setCameraTest("idle");
    try {
      const stream = await navigator.mediaDevices.getUserMedia({ video: true });
      stream.getTracks().forEach((track) => track.stop());
      if (active.current) setCameraTest("ok");
    } catch { if (active.current) setCameraTest("failed"); }
  }
  function readReview() {
    const incomeCents = review?.information.total_income_cents;
    const refundValue = draft?.refund_cents;
    if (!draftReady || incomeCents == null || refundValue == null)
      throw new Error("Complete the W-2 amounts and recalculate your PA-40 draft before continuing.");
    if (!confirmed) throw new Error("Review all extracted information and confirm it before continuing.");
    if (!signature) throw new Error("Sign your PA-40 draft before continuing.");
    if (name.trim().length < 2 || address.trim().length < 5)
      throw new Error("Enter the full name and address from your documents.");
    const today = new Date().toISOString().slice(0, 10);
    if (!/^\d{4}-\d{2}-\d{2}$/.test(dob) || dob < "1900-01-01" || dob > today)
      throw new Error("Enter your date of birth as it appears on your records.");
    return { incomeCents, refundValue };
  }
  function continueReview(event: FormEvent) {
    event.preventDefault();
    setError("");
    try { readReview(); setStage("verify"); } catch (cause) { setError(message(cause)); }
  }
  async function continueVerify(event: FormEvent) {
    event.preventDefault();
    if (inFlight.current) return;
    if (filingFor === "professional") {
      const problem = preparerError(preparer);
      if (problem) { setError(problem); return; }
    }
    setError("");
    const wantsCheck = filingFor === "self" && cameraAvailable === true && cameraConsent;
    if (!wantsCheck) { setFaceDraftId(undefined); setFaceCheck(undefined); setStage("file"); return; }
    if (faceDraftId) { setStage("face"); return; }
    if (draftsOff.current) { setStage("file"); return; }
    inFlight.current = true; setBusy(true);
    try {
      const draft = await createFaceDraft(consentVersion);
      if (!active.current) return;
      if (draft) { setFaceDraftId(draft.draftId); setStage("face"); return; }
      // The backend runs the camera check after filing, so consent is kept for then.
      draftsOff.current = true; setStage("file");
    } catch (cause) {
      if (active.current) setError(cause instanceof VerificationApiError
        ? draftErrors[cause.code] ?? draftFallbackError : message(cause));
    } finally {
      inFlight.current = false;
      if (active.current) setBusy(false);
    }
  }
  async function analyze(event: FormEvent) {
    event.preventDefault();
    if (inFlight.current) return;
    inFlight.current = true; setBusy(true); setError(""); setSaved("");
    try {
      validateDocuments(documents);
      if (!sample) throw new Error("Confirm that these are sample documents, not real taxpayer records.");
      const current: Pending = pending || {
        key: crypto.randomUUID(),
        uploads: filingDocumentCategories.flatMap(({ type }) => documents[type].map((file) => ({
          kind: type, file, key: crypto.randomUUID(),
        }))),
      };
      setPending(current);
      for (let index = 0; index < current.uploads.length; index += 1) {
        if (!active.current) return;
        const upload = current.uploads[index];
        if (!upload.receipt) {
          setProgress(`Uploading document ${index + 1} of ${current.uploads.length}...`);
          setProgressValue(Math.round((index / current.uploads.length) * 100));
          upload.receipt = await uploadDocument(
            upload.kind, upload.file, documentContentType(upload.file), upload.key,
          );
          if (!active.current) return;
          setPending({ ...current });
        }
      }
      setProgress("Documents are being read...");
      setProgressValue(undefined);
      const result = await reviewDocuments({
        documents: current.uploads.map((u) => u.receipt!.document_id), tax_year: taxYear,
      }, current.key);
      if (!active.current) return;
      const prepared = draftForYear(result, taxYear);
      setReview(result);
      setName(result.information.full_name || ""); setAddress(result.information.address || "");
      setWages(dollars(prepared.wages_cents));
      setWithholding(dollars(prepared.withholding_cents));
      setDob(result.information.date_of_birth || "");
      setConfirmed(false); setSignature(undefined);
      resetVerification();
    } catch (cause) { if (active.current) setError(message(cause)); }
    finally {
      inFlight.current = false;
      if (active.current) { setBusy(false); setProgress(""); setProgressValue(undefined); }
    }
  }
  async function recalculate() {
    if (inFlight.current || !review || !pending) return;
    setError("");
    if (wagesCents == null || withholdingCents == null) {
      setError("Enter valid amounts from W-2 boxes 16 and 17, using 0 only if the amount is zero.");
      return;
    }
    const source = review.review_id;
    const previous = correctionRetry.current;
    const key = previous?.source_review_id === source && previous.wages_cents === wagesCents
      && previous.withholding_cents === withholdingCents ? previous.key : crypto.randomUUID();
    const correction = { source_review_id: source, wages_cents: wagesCents, withholding_cents: withholdingCents };
    correctionRetry.current = { ...correction, key };
    inFlight.current = true; setBusy(true); setConfirmed(false); setSignature(undefined);
    setProgress("Recalculating the PA-40 draft..."); setProgressValue(undefined);
    try {
      const result = await reviewDocuments({
        documents: pending.uploads.map((upload) => upload.receipt!.document_id), tax_year: taxYear, correction,
      }, key);
      if (!active.current) return;
      const prepared = draftForYear(result, taxYear);
      setReview(result);
      setWages(dollars(prepared.wages_cents));
      setWithholding(dollars(prepared.withholding_cents));
      correctionRetry.current = undefined;
    } catch (cause) { if (active.current) setError(message(cause)); }
    finally {
      inFlight.current = false;
      if (active.current) { setBusy(false); setProgress(""); setProgressValue(undefined); }
    }
  }
  async function sign(part: SignaturePart) {
    if (inFlight.current || !review) return;
    inFlight.current = true; setBusy(true); setError("");
    try {
      const result = await signPa40(review.review_id, {
        ...part, declaration_accepted: true, full_name: name.trim(), address: address.trim(),
      });
      if (active.current) setSignature(result);
    } catch (cause) { if (active.current) setError(message(cause)); }
    finally { inFlight.current = false; if (active.current) setBusy(false); }
  }
  async function fileClaim(event: FormEvent) {
    event.preventDefault();
    if (inFlight.current || !pending || !review) return;
    inFlight.current = true; setBusy(true); setError("");
    try {
      if (!pending.filing) {
        const { incomeCents, refundValue } = readReview();
        pending.filing = {
          schema_version: "1", synthetic: true,
          synthetic_reference: `SYN-${pending.key.toUpperCase()}`,
          tax_year: taxYear, requested_refund_cents: refundValue,
          documents: pending.uploads.map((u) => u.receipt!.document_id),
          simulation_scenario: "unavailable",
          review_id: review.review_id, information_confirmed: true,
          confirmed_information: {
            full_name: name.trim(), address: address.trim(), total_income_cents: incomeCents,
            state_refund_cents: refundValue, tax_year: taxYear, date_of_birth: dob,
          },
          ...(faceDraftId ? { face_draft_id: faceDraftId } : {}),
        };
        setPending({ ...pending });
      }
      setProgress("Filing your claim..."); setProgressValue(undefined);
      const item = await submitFiling(pending.filing, pending.key);
      if (!active.current) return;
      setSaved(item.claim_reference); setSavedCase(item);
      setFiledFaceRef(faceDraftId ? faceCheck?.transactionRef ?? null : null);
      setPending(undefined); setReview(undefined); setDocuments(emptyDocuments()); setSample(false);
      setConfirmed(false); onSaved(item);
    } catch (cause) { if (active.current) setError(message(cause)); }
    finally {
      inFlight.current = false;
      if (active.current) { setBusy(false); setProgress(""); setProgressValue(undefined); }
    }
  }
  const locked = busy || Boolean(pending);
  const filed = saved ? cases.find((item) => item.case_id === savedCase?.case_id) ?? savedCase : undefined;
  const filedCaseId = savedCase?.case_id;
  const verificationApi = useMemo(
    () => filedCaseId
      ? createVerificationApi(filedCaseId, undefined, undefined, undefined,
        filedFaceRef ? heldRefStore(filedFaceRef) : undefined)
      : undefined,
    [filedCaseId, filedFaceRef],
  );
  function fileAnother() {
    setSaved(""); setSavedCase(undefined); setError(""); resetVerification();
  }
  const reviewing = Boolean(review) && !saved;
  return <div className="form-layout">
    <section className="panel" aria-labelledby="filing-title">
      <div className="panel-title">
        <h2 id="filing-title">{saved ? "Claim Filed"
          : !review ? "Upload your documents"
            : stage === "verify" || stage === "face" ? "Verify your identity"
              : stage === "file" ? "File your claim" : "Review your PA-40 draft"}</h2>
        <p className="hint">{saved
          ? "Your claim has been received. Follow its progress below."
          : !review
            ? "Add your sample W-2 and driver's license. We will prepare the PA-40 draft for you."
            : stage === "verify"
              ? "Choose who is filing and whether to agree to the live camera check."
              : stage === "face"
                ? "Do the live camera check now, before your claim is filed. You can continue without it."
                : stage === "file"
                  ? "Check the summary, then file your claim."
                  : "Check and correct the extracted details before you continue."}</p>
      </div>
      <ol className="claim-steps" aria-label="Filing steps">
        <li aria-current={!review && !saved ? "step" : undefined}>1. Upload</li>
        <li aria-current={reviewing && stage === "review" ? "step" : undefined}>2. Review</li>
        <li aria-current={reviewing && (stage === "verify" || stage === "face") ? "step" : undefined}>3. Verify</li>
        <li aria-current={saved || (reviewing && stage === "file") ? "step" : undefined}>4. File Claim</li>
      </ol>
      {error && <p className="error" role="alert">{error}</p>}
      {saved ? <>
        <div className="success" role="status"><strong>Your claim was filed.</strong>
          <p>Reference: {saved}. Assessment is pending.</p>
        </div>
        {filed && <div className="filed-status">
          <div className="section-heading"><h3>Status</h3><FilingStatus state={filed.state} /></div>
          <FilingProgress state={filed.state} />
          <FilingNextStep item={filed} />
        </div>}
        {verificationApi && (filingFor === "professional"
          ? <RepresentativeResult api={representativeApi} caseId={savedCase!.case_id} draft={preparer} />
          : <VerificationFlow api={verificationApi} heldConsent={cameraConsent} />)}
        <div className="form-actions">
          <button type="button" onClick={onCases}>View your cases<Icon name="arrow" /></button>
          <button type="button" className="secondary" onClick={fileAnother}>File another claim</button>
        </div>
      </> : !review ? <form aria-label="Upload claim documents" onSubmit={(event) => void analyze(event)} aria-busy={busy}>
        <fieldset disabled={locked}>
          <label className="year-select">Tax year
            <select value={taxYear} onChange={(event) => {
              const year = taxYears.find((option) => String(option) === event.target.value);
              if (year !== undefined) { setTaxYear(year); setError(""); }
            }}>
              {taxYears.map((year) => <option key={year} value={year}>{year}</option>)}
            </select>
            <span className="hint">Choose the year printed on your sample W-2.</span>
          </label>
        </fieldset>
        <DocumentFields selection={documents} error="" disabled={locked} onChange={(kind, files) => {
          setDocuments({ ...documents, [kind]: files }); setSaved(""); setError("");
        }} />
        <label className="sample-confirmation"><input type="checkbox" required checked={sample} disabled={locked}
          onChange={(event) => setSample(event.target.checked)} />
          These are sample documents, not real taxpayer records.
        </label>
        <div className="form-actions">
          <button type="submit" disabled={busy}>{busy ? "Working..." : pending ? "Retry document analysis" : "Read my documents"}</button>
          {pending && !busy && <button className="secondary" type="button" onClick={changeDocuments}>Change documents</button>}
        </div>
      </form> : stage === "verify" ? <form aria-label="Verify your identity" onSubmit={continueVerify}>
        <fieldset className="filing-for">
          <legend>Who is filing this claim?</legend>
          <label className="sample-confirmation"><input type="radio" name="filing-for" checked={filingFor === "self"}
            onChange={() => setFilingFor("self")} />I am filing for myself.</label>
          <label className="sample-confirmation"><input type="radio" name="filing-for" checked={filingFor === "professional"}
            onChange={() => setFilingFor("professional")} />A tax professional is filing for the taxpayer.</label>
        </fieldset>
        {filingFor === "professional" && <>
          <PreparerFields value={preparer} onChange={setPreparer} />
          <AuthorizeProfessional api={representativeApi} />
        </>}
        {filingFor === "self" && <>
        <h3>Live camera check</h3>
        {cameraAvailable === undefined && <p role="status">Checking whether the live camera check is available&hellip;</p>}
        {cameraAvailable === false && <p className="configuration">The live camera check is not available in this
          demonstration right now. Nothing has gone wrong. You can continue, and after filing you can ask for
          assisted verification or use the return code step.</p>}
        {cameraAvailable && <>
          <p>{cameraConsentText} The check uses your camera on a following screen.</p>
          <label className="sample-confirmation"><input type="checkbox" checked={cameraConsent}
            onChange={(event) => setCameraConsent(event.target.checked)} />I agree to the live camera check.</label>
          <p><button type="button" className="secondary" onClick={() => void testCamera()}>Test my camera</button>
            {cameraTest === "ok" && <span className="hint" role="status"> Your camera works. Nothing was recorded.</span>}
            {cameraTest === "failed" && <span className="hint" role="status"> We could not use your camera. Check that it is connected and that this site may use it. You can still continue and ask for assisted verification after filing.</span>}</p>
          {!cameraConsent && <p className="hint">If you do not agree, you can still continue. After filing you can ask for assisted verification.
            Nothing is treated as a finding of wrongdoing.</p>}
        </>}
        </>}
        <div className="form-actions">
          <button type="submit" disabled={busy || (filingFor === "self" && cameraAvailable === undefined)}>{busy ? "Working..." : "Continue"}</button>
          <button type="button" className="secondary" disabled={busy} onClick={() => setStage("review")}>Back</button>
        </div>
      </form> : stage === "face" && faceDraftApi ? <FaceBeforeFiling api={faceDraftApi}
        onBack={() => setStage("verify")}
        onContinue={(check) => { setFaceCheck(check); setStage("file"); }} />
        : stage === "file" ? <form aria-label="File your claim" onSubmit={(event) => void fileClaim(event)} aria-busy={busy}>
        <dl className="file-summary">
          <dt>Name</dt><dd>{name.trim()}</dd>
          <dt>Address</dt><dd>{address.trim()}</dd>
          <dt>Tax year</dt><dd>{taxYear}</dd>
          <dt>Total PA taxable income</dt><dd>{review.information.total_income_cents == null
            ? "Not calculated" : pa40Money(review.information.total_income_cents)}</dd>
          <dt>PA-40 result</dt><dd>{draft?.refund_cents == null || draft.balance_due_cents == null ? "Not calculated"
            : draft.refund_cents > 0 ? `${pa40Money(draft.refund_cents)} refund`
              : draft.balance_due_cents > 0 ? `${pa40Money(draft.balance_due_cents)} balance due (demo only)`
                : "No refund or balance due"}</dd>
          <dt>{filingFor === "professional" ? "Filed by" : "Live camera check"}</dt><dd>{filingFor === "professional"
            ? `${preparer.name.trim()} (${preparer.credential.trim()}), a tax professional. An examiner will review this filing.`
            : faceDraftId
              ? faceCheck?.liveness === "passed"
                ? "Completed before filing."
                : "Not completed before filing. An examiner will review your claim. This is not a finding of wrongdoing."
              : cameraConsent
                ? "You agreed. It starts right after you file."
                : "Not agreed. You can ask for assisted verification after filing."}</dd>
        </dl>
        {pending?.filing && !busy && <p className="configuration" role="status">This submission is unconfirmed.
          Retry the same submission. Its original information and identifiers are preserved.</p>}
        <div className="form-actions">
          <button type="submit" disabled={busy}>{busy ? "Working..." : pending?.filing ? "Retry the same submission" : "File claim"}</button>
          {!pending?.filing && !busy && <button type="button" className="secondary"
            onClick={() => setStage(faceDraftId ? "face" : "verify")}>Back</button>}
        </div>
      </form> : <form aria-label="Review PA-40 draft" onSubmit={continueReview} aria-busy={busy}>
        {review.warnings.length > 0 && <div className="configuration"><ul className="review-warnings">
          {review.warnings.map((warning) => <li key={warning}>{warning}</li>)}
        </ul></div>}
        <div className="pa40-review">
          {draft && <Pa40Snapshot draft={draft} income={review.information.total_income_cents}
            name={name} address={address} current={currentDraft} ssnLast4={review.ssn_last4} signed={signature} />}
          <DocumentPreview files={documents.w2} label="W-2" />
          <details className="pa40-correct" open={correcting || !draftReady}
            onToggle={(e) => setCorrecting(e.currentTarget.open)}>
            <summary>{draftReady ? "Something wrong? Correct a detail" : "Complete or correct these details"}</summary>
            <fieldset disabled={busy} onChange={() => { setConfirmed(false); setSignature(undefined); }}>
              <div className="form-grid">
                <label className="full-width">Full name<input required value={name} maxLength={160} onChange={(e) => setName(e.target.value)} />
                  <span className="hint">{review.sources.full_name || "Not extracted; enter from your W-2."}</span></label>
                <label className="full-width">Address<textarea required value={address} maxLength={500} onChange={(e) => setAddress(e.target.value)} />
                  <span className="hint">Check that this is your current mailing address.</span></label>
                <label className="full-width">Date of birth<input type="date" required min="1900-01-01" value={dob} onChange={(e) => setDob(e.target.value)} />
                  <span className="hint">{review.sources.date_of_birth
                    ? `Read from your ${review.sources.date_of_birth}. Correct it if it is wrong.`
                    : "Not extracted; enter it from your driver's license."}</span></label>
                <label>PA wages (W-2 box 16)<input inputMode="decimal" required value={wages} onChange={(e) => setWages(e.target.value)} />
                  {draft?.wages_cents == null && <span className="hint">Not extracted; enter from box 16.</span>}</label>
                <label>PA tax withheld (W-2 box 17)<input inputMode="decimal" required value={withholding} onChange={(e) => setWithholding(e.target.value)} />
                  {draft?.withholding_cents == null && <span className="hint">Not extracted; enter from box 17.</span>}</label>
              </div>
            </fieldset>
            {!draftReady && <button className="secondary" type="button" disabled={busy} onClick={() => void recalculate()}>
              Recalculate PA-40
            </button>}
          </details>
        </div>
        <p className="hint" id="pa40-scope">This demo covers one full-year Pennsylvania resident with only this W-2
          and no other income, credits, deductions, or estimated payments. If that does not apply, do not continue.</p>
        <label className="sample-confirmation"><input type="checkbox" required checked={confirmed}
          disabled={busy || !draftReady} aria-describedby="pa40-scope" onChange={(e) => setConfirmed(e.target.checked)} />
          I checked the PA-40 draft against my documents and confirm this demo scenario applies.</label>
        <Pa40SignaturePanel enabled={confirmed && draftReady} busy={busy} signed={signature} onSign={sign} />
        <div className="form-actions">
          <button type="submit" disabled={busy || !draftReady || !signature}>Continue</button>
          {!busy && <button type="button" className="secondary" onClick={changeDocuments}>Change documents</button>}
        </div>
      </form>}
      {progress && <div className="notice progress" role="status">
        <p>{progress}</p>
        <progress aria-label={progress} max={100} value={progressValue} />
      </div>}
    </section>
    <aside className="guidance" aria-label="Filing guidance">
      <h3>A clear next step</h3><p>Upload your documents, review the PA-40 draft, choose the live camera check, and file your claim. Follow its progress in Your Cases.</p>
      <h3>Need a hand?</h3><button className="text-button" onClick={onHelp}>Explore TaxPayer Help<Icon name="arrow" /></button>
    </aside>
  </div>;
}
