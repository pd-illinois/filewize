// @vitest-environment jsdom
import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import type { AccountInfo } from "@azure/msal-browser";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import type { DocumentReview, SubmittedClaim, TaxpayerCase } from "./api";

const state = vi.hoisted(() => ({
  account: null as AccountInfo | null,
  listener: undefined as ((account: AccountInfo | null) => void) | undefined,
  signIn: vi.fn(),
  signOut: vi.fn(),
  list: vi.fn(),
  submit: vi.fn(),
  upload: vi.fn(),
  review: vi.fn(),
  sign: vi.fn(),
  details: vi.fn(),
  download: vi.fn(),
  askHelp: vi.fn(),
  configured: true,
  face: vi.fn(),
  draft: vi.fn(),
  draftStart: vi.fn(),
  draftCheck: vi.fn(),
  repRecord: vi.fn(),
  repIssue: vi.fn(),
}));
vi.mock("./representativeApi", async (original) => ({
  ...await original<typeof import("./representativeApi")>(),
  createRepresentativeApi: () => ({ issueCode: state.repIssue, record: state.repRecord }),
}));
vi.mock("./verificationApi", async (original) => ({
  ...await original<typeof import("./verificationApi")>(),
  faceAvailable: state.face,
  faceAvailability: async () => ({ available: await state.face(), consentVersion: "v1" }),
  createFaceDraft: state.draft,
  createFaceDraftApi: () => ({ start: state.draftStart, check: state.draftCheck }),
}));
vi.mock("./auth", () => ({
  get identityConfigured() { return state.configured; },
  signIn: state.signIn,
  signOut: state.signOut,
  subscribeAccount: (listener: (account: AccountInfo | null) => void) => {
    state.listener = listener;
    listener(state.account);
    return () => { state.listener = undefined; };
  },
}));
vi.mock("./api", async (original) => ({
  ...await original<typeof import("./api")>(),
  listCases: state.list,
  submitFiling: state.submit,
  uploadDocument: state.upload,
  reviewDocuments: state.review,
  signPa40: state.sign,
  getSubmittedClaim: state.details,
  downloadClaimDocument: state.download,
  askHelp: state.askHelp,
}));
import { App } from "./App";

const john: AccountInfo = {
  homeAccountId: "john-home", localAccountId: "john-local", environment: "synthetic",
  tenantId: "synthetic-tenant", username: "john@example.invalid", name: "John Watson",
};
const other: AccountInfo = {
  ...john, homeAccountId: "other-home", localAccountId: "other-local",
  username: "other@example.invalid", name: "Another Taxpayer",
};
const saved: TaxpayerCase = {
  schema_version: "1", case_id: "synthetic-case", synthetic_reference: "SYN-TEST-123",
  claim_reference: "FW-2026-7A3D9F2B", tax_year: 2025, submitted_at: "2026-01-01T12:00:00Z",
  state: "Submitted", record_version: 1, delivery: "pending",
  next_step: "Assessment pending.", updated_at: "2026-01-01T12:00:00Z",
};
const submittedClaim: SubmittedClaim = {
  ...saved,
  confirmed_information: {
    full_name: "John Watson corrected", address: "221B Baker Street\nLondon, PA 18042",
    total_income_cents: 6000000, state_refund_cents: 55800, tax_year: 2025,
  },
  requested_refund_cents: 55800,
  documents: [{
    document_id: "owned-w2", document_type: "w2", content_type: "application/pdf",
    size_bytes: 4096, scan_status: "not_scanned", synthetic: true,
  }],
};
const reviewFixture = {
  review_id: "review-one", expires_at: "2030-01-01T00:00:00Z",
  information: {
    full_name: "JOHN WATSON", address: "221B Baker Street, London, PA 18042",
    total_income_cents: 6000000, state_refund_cents: 55800, tax_year: 2025,
  },
  sources: { full_name: "W-2", address: "W-2", state_refund_cents: "Calculated PA-40 line 30" },
  warnings: [],
  ssn_last4: "1111",
  pa40_draft: {
    rule_version: "pa40-2025-wages-v1", tax_year: 2025,
    wages_cents: 6000000, withholding_cents: 240000, total_withheld_cents: 240000,
    tax_liability_cents: 184200, refund_cents: 55800, balance_due_cents: 0,
  },
} satisfies DocumentReview;

let container: HTMLDivElement;
let root: Root;

function button(text: string) {
  const found = [...container.querySelectorAll("button")].find((item) =>
    item.textContent?.includes(text) || item.getAttribute("aria-label")?.includes(text));
  if (!found) throw new Error(`Button not found: ${text}`);
  return found;
}

async function click(text: string) {
  await act(async () => { button(text).click(); });
}

async function publish(account: AccountInfo | null) {
  await act(async () => { state.listener?.(account); });
}

async function mount(account: AccountInfo | null = null) {
  state.account = account;
  await act(async () => { root.render(<App />); });
}

async function input(label: string, value: string) {
  const field = [...container.querySelectorAll("label")].find((item) => item.textContent?.startsWith(label));
  const element = field?.querySelector("input,textarea")
    ?? (field?.htmlFor ? container.querySelector(`#${field.htmlFor}`) : null);
  if (!(element instanceof HTMLInputElement || element instanceof HTMLTextAreaElement))
    throw new Error("Filing input not found");
  await act(async () => {
    const prototype = element instanceof HTMLTextAreaElement ? HTMLTextAreaElement.prototype : HTMLInputElement.prototype;
    Object.getOwnPropertyDescriptor(prototype, "value")!.set!.call(element, value);
    element.dispatchEvent(new Event("input", { bubbles: true }));
  });
}

async function submit() {
  const form = container.querySelector("form");
  if (!form) throw new Error("Filing form not found");
  await act(async () => { form.dispatchEvent(new Event("submit", { bubbles: true, cancelable: true })); });
}

async function selectDocuments() {
  for (const kind of ["w2", "driver_license"]) {
    const element = container.querySelector<HTMLInputElement>(`#document-${kind}`);
    if (!element) throw new Error("Document input not found");
    await act(async () => {
      Object.defineProperty(element, "files", {
        configurable: true,
        value: [new File(["%PDF-1.7\nsynthetic-only"], `sample-${kind}.pdf`, { type: "application/pdf" })],
      });
      element.dispatchEvent(new Event("change", { bubbles: true }));
    });
  }
  await act(async () => { container.querySelector<HTMLInputElement>('input[type="checkbox"]')!.click(); });
}

async function signReview(name = "John Watson") {
  await act(async () => { container.querySelectorAll<HTMLInputElement>('form input[type="checkbox"]')[0].click(); });
  await click("Type my name instead");
  await input("Type your full name", name);
  await act(async () => { container.querySelectorAll<HTMLInputElement>('form input[type="checkbox"]')[1].click(); });
  await click("Sign PA-40");
}

async function confirmReview() {
  await input("Date of birth", "1980-01-01");
  await signReview();
  await submit();
  await submit();
  await submit();
}

beforeEach(() => {
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true);
  vi.stubGlobal("requestAnimationFrame", (callback: FrameRequestCallback) => { callback(0); return 0; });
  state.account = null;
  state.configured = true;
  state.signIn.mockReset().mockResolvedValue(undefined);
  state.signOut.mockReset().mockResolvedValue(undefined);
  state.list.mockReset().mockResolvedValue([]);
  state.face.mockReset().mockResolvedValue(false);
  state.draft.mockReset().mockResolvedValue(null);
  state.draftStart.mockReset();
  state.draftCheck.mockReset();  state.repRecord.mockReset().mockResolvedValue({
    route: "attested_only", preparer_name: "Pat Preparer", credential_ref: "SYN-1234",
    requires_examiner_review: true, code_result: "not_provided", code_attempts_remaining: null,
  });
  state.repIssue.mockReset().mockResolvedValue({
    authorization_id: "auth-1", code: "ABCD-EFGH-JKLM-NPQR", expires_at: "2030-01-01T00:00:00Z",
  });
  state.submit.mockReset().mockResolvedValue(saved);
  state.details.mockReset().mockResolvedValue(submittedClaim);
  state.download.mockReset().mockResolvedValue(new Blob(["%PDF-1.7\nsample"], { type: "application/pdf" }));
  state.review.mockReset().mockResolvedValue(reviewFixture);
  state.sign.mockReset().mockImplementation(async (reviewId: string, body: { method: string; full_name: string }) => ({
    signature_id: "sig-1", review_id: reviewId, method: body.method, signed_name: body.full_name,
    signed_at: "2026-01-01T12:00:00Z", declaration_version: "pa40-demo-v1",
  }));
  delete document.documentElement.dataset.theme;
  state.upload.mockReset().mockImplementation(async (kind: string, file: File, media: string, key: string) => ({
    document_id: key, document_type: kind, content_type: media,
    size_bytes: file.size, scan_status: "not_scanned", synthetic: true,
  }));
  container = document.createElement("div");
  document.body.append(container);
  root = createRoot(container);
});
afterEach(async () => {
  await act(async () => { root.unmount(); });
  container.remove();
  vi.unstubAllGlobals();
});

it("shows only the branded login before authentication and reports sign-in failures", async () => {
  await mount();
  expect(container.querySelector("h1")?.textContent).toBe("Welcome to Filewize");
  expect(container.querySelector('img[src="/brand/app-icon-96.png"]')).not.toBeNull();
  expect(container.querySelector(".primary-logo")?.getAttribute("alt")).toContain("Filewize");
  expect(container.querySelector("form")).toBeNull();
  expect(container.querySelector("nav")).toBeNull();
  expect(container.textContent).not.toContain("John Watson");
  expect(state.list).not.toHaveBeenCalled();
  state.signIn.mockRejectedValueOnce(new Error("Sign-in was cancelled."));
  await click("Sign in with Microsoft");
  expect(container.querySelector('[role="alert"]')?.textContent).toContain("cancelled");
  expect(button("Sign in with Microsoft").disabled).toBe(false);
  expect(container.querySelector("nav")).toBeNull();
});

it("disables sign-in explicitly when identity is not configured", async () => {
  state.configured = false;
  await mount();
  expect(button("Sign in with Microsoft").disabled).toBe(true);
  expect(container.querySelector('[role="status"]')?.textContent).toContain("Sign-in is unavailable");
  await click("Sign in with Microsoft");
  expect(state.signIn).not.toHaveBeenCalled();
});

it("offers an explicit restart for an interrupted Microsoft sign-in", async () => {
  state.signIn.mockRejectedValueOnce(Object.assign(new Error("interaction_in_progress"), {
    errorCode: "interaction_in_progress",
  }));
  await mount();
  await click("Sign in with Microsoft");
  expect(state.signIn).toHaveBeenLastCalledWith(false);
  expect(container.querySelector('[role="alert"]')?.textContent).toContain("close any remaining sign-in popup");
  expect(state.signIn).toHaveBeenCalledOnce();
  await click("Restart sign-in");
  expect(state.signIn).toHaveBeenLastCalledWith(true);
});

it("keeps sign-in pending without exposing the workspace until an account is published", async () => {
  let resolve!: () => void;
  state.signIn.mockReturnValueOnce(new Promise<void>((done) => { resolve = done; }));
  await mount();
  await click("Sign in with Microsoft");
  expect(button("Signing in...").disabled).toBe(true);
  expect(container.querySelector("nav")).toBeNull();
  await act(async () => { resolve(); });
  expect(container.querySelector("nav")).toBeNull();
  await publish(john);
  expect(container.querySelector("h1")?.textContent).toBe("Your Cases");
});

it("opens Your Cases with the real profile and preserves an accessible three-item menu", async () => {
  await mount();
  await publish(john);
  expect(container.querySelector("h1")?.textContent).toBe("Your Cases");
  expect(container.querySelector(".profile-menu summary")?.textContent).toContain("John Watson");
  expect(container.querySelector(".profile-menu summary")?.textContent).not.toContain(john.username);
  expect(container.querySelector(".profile-email")?.textContent).toContain(john.username);
  expect(container.querySelectorAll("nav button")).toHaveLength(3);
  expect(container.querySelector('.sidebar img')?.getAttribute("src")).toBe("/brand/app-icon-96.png");
  expect(container.querySelector(".primary-logo")).toBeNull();
  expect(container.querySelector('[aria-current="page"]')?.textContent).toBe("Your Cases");
  expect(state.list).toHaveBeenCalledOnce();
  expect(container.textContent).toContain("No cases yet");
  await click("Menu");
  expect(button("Menu").getAttribute("aria-expanded")).toBe("true");
  await click("TaxPayer Help");
  expect(container.querySelector("h1")?.textContent).toBe("TaxPayer Help");
  expect(container.querySelectorAll(".faq")).toHaveLength(6);
  expect(container.querySelector("form")?.closest("[hidden]")).not.toBeNull();
  expect(button("Menu").getAttribute("aria-expanded")).toBe("false");
  expect(document.activeElement).toBe(container.querySelector("h1"));
});

it("lets a signed-in taxpayer chat with TaxPayer Help and shows safe failures", async () => {
  state.askHelp.mockResolvedValueOnce({ reply: "Your claim is being assessed." });
  await mount(john);
  expect(container.querySelector('[role="dialog"]')).toBeNull();
  await click("Open TaxPayer Help chat");
  expect(button("Close TaxPayer Help chat").getAttribute("aria-expanded")).toBe("true");
  expect(document.activeElement).toBe(container.querySelector("#chat-input"));
  expect(container.querySelector('[role="log"]')?.textContent).toContain("TaxPayer Help");
  const ask = async (text: string) => {
    await input("Your question", text);
    await click("Send");
  };
  await ask("Where is my refund?");
  expect(state.askHelp).toHaveBeenCalledWith("Where is my refund?");
  expect(container.querySelector('[role="log"]')?.textContent).toContain("Your claim is being assessed.");
  state.askHelp.mockRejectedValueOnce(new Error("The TaxPayer Help assistant is unavailable right now."));
  await ask("Again?");
  expect(container.querySelector('[role="alert"]')?.textContent).toContain("unavailable");
  expect(container.querySelector('[role="log"]')?.textContent).not.toContain("undefined");
  await click("Close chat");
  expect(container.querySelector('[role="dialog"]')).toBeNull();
  expect(document.activeElement).toBe(button("Open TaxPayer Help chat"));
});

it("does not present a failed case request as a successful empty result and can retry", async () => {
  state.list.mockRejectedValueOnce(new Error("Case service unavailable."));
  await mount(john);
  expect(container.querySelector('[role="alert"]')?.textContent).toContain("unavailable");
  expect(container.textContent).not.toContain("No cases yet");
  state.list.mockResolvedValueOnce([saved]);
  await click("Refresh");
  expect(container.querySelector('[role="alert"]')).toBeNull();
  expect(container.textContent).toContain(saved.claim_reference);
  expect(container.textContent).toContain(saved.next_step);
});

it("shows progress on the clickable card and opens the actual read-only submitted claim", async () => {
  state.list.mockResolvedValue([{ ...saved, state: "Assessing" }]);
  await mount(john);
  const card = container.querySelector(".case-card")!;
  expect(card.textContent).toContain("2025 Pennsylvania tax filing");
  expect(card.textContent).toContain(saved.claim_reference);
  expect(card.querySelector(".case-state")?.textContent).toBe("Under review");
  expect(card.querySelectorAll(".progress-stages li")).toHaveLength(4);
  expect(card.querySelector('[aria-current="step"]')?.textContent).toContain("Under review");
  expect(card.textContent).not.toContain("Dispatch:");
  expect(card.textContent).not.toContain("Version");
  expect(card.textContent).not.toContain(saved.synthetic_reference);
  await click("2025 Pennsylvania tax filing");
  expect(state.details).toHaveBeenCalledWith(saved.case_id);
  expect(container.querySelector(".filing-details")?.textContent).toContain("John Watson corrected");
  expect(container.querySelector(".submitted-information")?.textContent).toContain("$60,000.00");
  expect(container.querySelector(".submitted-information")?.textContent).toContain("$558.00");
  expect(container.querySelector(".submitted-information input")).toBeNull();
  expect(container.querySelector(".submitted-documents")?.textContent).toContain("W-2 form");
  expect(container.querySelector(".filing-details")?.textContent).toContain("not been malware-scanned");
  await click("Back to your filings");
  expect(container.querySelector(".filing-details")).toBeNull();
  expect(document.activeElement).toBe(button("2025 Pennsylvania tax filing"));
});

it.each([
  ["Submitted", "Submitted", 0, 0],
  ["Assessing", "Under review", 1, 1],
  ["AwaitingTaxpayer", "Action needed", 1, 1],
  ["NeedsExaminerReview", "Examiner review", 1, 1],
  ["DecisionRecorded", "Decision recorded", 2, 2],
  ["ExecutionPending", "Processing", 3, 3],
  ["Held", "On hold", 2, 2],
  ["HoldReleased", "Hold released", 3, 4],
] as const)("maps %s to honest milestones without claiming payment", async (status, label, step, complete) => {
  state.list.mockResolvedValue([{ ...saved, state: status }]);
  await mount(john);
  const card = container.querySelector(".case-card")!;
  const stages = [...card.querySelectorAll(".progress-stages li")];
  expect(card.querySelector(".case-state")?.textContent).toBe(label);
  expect(stages[step].getAttribute("aria-current")).toBe("step");
  expect(card.querySelectorAll(".progress-stages .is-complete")).toHaveLength(complete);
  expect(card.textContent).not.toContain("Refund paid");
  expect(card.querySelector('[role="progressbar"]')).toBeNull();
});

it("shows an expired-update notice separately from the last confirmed milestone", async () => {
  state.list.mockResolvedValue([{ ...saved, state: "Assessing", delivery: "expired" }]);
  await mount(john);
  const card = container.querySelector(".case-card")!;
  expect(card.textContent).toContain("Status update delayed");
  expect(card.querySelector(".case-state")?.textContent).toBe("Under review");
  expect(card.querySelectorAll(".progress-stages .is-complete")).toHaveLength(1);
});

it("reports detail errors with retry and does not invent legacy confirmation values", async () => {
  state.list.mockResolvedValue([saved]);
  state.details.mockRejectedValueOnce(new Error("Details unavailable."));
  await mount(john);
  await click("2025 Pennsylvania tax filing");
  expect(container.querySelector('[role="alert"]')?.textContent).toContain("Details unavailable");
  state.details.mockResolvedValueOnce({ ...submittedClaim, confirmed_information: null, documents: [] });
  await click("Retry details");
  expect(container.querySelector(".filing-details")?.textContent).toContain("Not recorded with this filing");
  expect(container.querySelector(".filing-details")?.textContent).toContain("No uploaded documents");
  expect(container.querySelector(".filing-details")?.textContent).not.toContain("John Watson corrected");
});

it("does not display a late detail response after the signed-in account changes", async () => {
  let resolve!: (value: SubmittedClaim) => void;
  state.list.mockResolvedValueOnce([saved]);
  state.details.mockReturnValueOnce(new Promise<SubmittedClaim>((done) => { resolve = done; }));
  await mount(john);
  await click("2025 Pennsylvania tax filing");
  expect(container.textContent).toContain("Loading your submitted claim");
  await publish(other);
  await act(async () => { resolve(submittedClaim); });
  expect(container.querySelector(".filing-details")).toBeNull();
  expect(container.textContent).not.toContain("John Watson corrected");
});

it("downloads owned documents as local attachments and displays download failures", async () => {
  const create = vi.fn(() => "blob:owned-document");
  const revoke = vi.fn();
  vi.stubGlobal("URL", Object.assign(URL, { createObjectURL: create, revokeObjectURL: revoke }));
  const anchorClick = vi.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(() => {});
  state.list.mockResolvedValue([saved]);
  await mount(john);
  await click("2025 Pennsylvania tax filing");
  await click("Download");
  expect(state.download).toHaveBeenCalledWith(saved.case_id, "owned-w2");
  expect(create).toHaveBeenCalledOnce();
  const link = anchorClick.mock.instances[0];
  if (!(link instanceof HTMLAnchorElement)) throw new Error("Missing download attachment");
  expect(link.download).toContain(saved.claim_reference);
  expect(link.download).toMatch(/\.pdf$/);
  state.download.mockRejectedValueOnce(new Error("Document unavailable."));
  await click("Download");
  const alerts = [...container.querySelectorAll('[role="alert"]')].map((node) => node.textContent);
  expect(alerts.join(" ")).toContain("Document unavailable");
  expect(create).toHaveBeenCalledOnce();
  anchorClick.mockRestore();
});

it("keeps a filing draft and unconfirmed retry payload/key across navigation", async () => {
  await mount(john);
  await click("File New Claim");
  await selectDocuments();
  await click("Your Cases");
  await click("File New Claim");
  expect(container.textContent).toContain("sample-w2.pdf");
  await submit();
  expect(state.submit).not.toHaveBeenCalled();
  state.submit.mockRejectedValueOnce(new Error("Submission unconfirmed."));
  await confirmReview();
  expect(container.querySelector('[role="alert"]')?.textContent).toContain("unconfirmed");
  const firstCall = state.submit.mock.calls[0];
  expect(firstCall[0]).toMatchObject({ requested_refund_cents: 55800, review_id: "review-one",
    information_confirmed: true, confirmed_information: { full_name: "JOHN WATSON" } });
  expect(firstCall[1]).toEqual(expect.any(String));
  await click("TaxPayer Help");
  await click("File New Claim");
  expect(container.querySelector('form[aria-label="File your claim"]')).not.toBeNull();
  expect(container.textContent).not.toContain("Change documents");
  await click("Retry the same submission");
  expect(state.submit.mock.calls[1]).toEqual(firstCall);
  expect(state.upload).toHaveBeenCalledTimes(2);
  expect(container.querySelector('[role="status"]')?.textContent).toContain("Your claim was filed");
  await click("View your cases");
  expect(container.querySelector("h1")?.textContent).toBe("Your Cases");
});

it("prevents a second in-flight submission even across navigation", async () => {
  let resolve!: (value: TaxpayerCase) => void;
  state.submit.mockReturnValueOnce(new Promise<TaxpayerCase>((done) => { resolve = done; }));
  await mount(john);
  await click("File New Claim");
  await selectDocuments();
  await submit();
  await confirmReview();
  await click("TaxPayer Help");
  await click("File New Claim");
  await submit();
  expect(state.submit).toHaveBeenCalledOnce();
  await act(async () => { resolve(saved); });
  expect(container.querySelector('[role="status"]')?.textContent).toContain("Your claim was filed");
});

it("clears account-scoped cases, draft and navigation when the account changes", async () => {
  state.list.mockResolvedValueOnce([saved]);
  await mount(john);
  await click("File New Claim");
  await selectDocuments();
  await publish(other);
  expect(container.querySelector("h1")?.textContent).toBe("Your Cases");
  expect(container.textContent).toContain("Another Taxpayer");
  expect(container.textContent).not.toContain("John Watson");
  expect(container.textContent).not.toContain(saved.claim_reference);
  await click("File New Claim");
  expect(container.querySelector(".document-list")).toBeNull();
  await publish(null);
  expect(container.querySelector("nav")).toBeNull();
  expect(container.textContent).not.toContain(other.username);
});

it("ignores an old account's case response after switching accounts", async () => {
  let resolve!: (value: TaxpayerCase[]) => void;
  state.list.mockReturnValueOnce(new Promise<TaxpayerCase[]>((done) => { resolve = done; }));
  await mount(john);
  expect(container.textContent).toContain("Loading your cases");
  await publish(other);
  await act(async () => { resolve([saved]); });
  expect(container.textContent).not.toContain(saved.claim_reference);
  expect(container.textContent).toContain("No cases yet");
});

it("does not show an old account's submission completion in the new account", async () => {
  let resolve!: (value: TaxpayerCase) => void;
  state.submit.mockReturnValueOnce(new Promise<TaxpayerCase>((done) => { resolve = done; }));
  await mount(john);
  await click("File New Claim");
  await selectDocuments();
  await submit();
  await confirmReview();
  expect(state.submit).toHaveBeenCalledOnce();
  await publish(other);
  await act(async () => { resolve(saved); });
  expect(container.textContent).not.toContain(saved.claim_reference);
  await click("File New Claim");
  expect(container.textContent).not.toContain("Your claim was filed");
  expect(container.querySelector("fieldset")?.disabled).toBe(false);
  expect(container.querySelector(".document-list")).toBeNull();
});

it("stops uploading and never submits the filing after an account switch", async () => {
  let resolve!: (value: object) => void;
  state.upload.mockReturnValueOnce(new Promise((done) => { resolve = done; }));
  await mount(john);
  await click("File New Claim");
  await selectDocuments();
  await submit();
  expect(state.upload).toHaveBeenCalledOnce();
  await publish(other);
  await act(async () => { resolve({ document_id: "old-account-document" }); });
  expect(state.upload).toHaveBeenCalledOnce();
  expect(state.submit).not.toHaveBeenCalled();
  await click("File New Claim");
  expect(container.querySelector(".document-list")).toBeNull();
  expect(container.textContent).not.toContain("This submission is unconfirmed.");
});

it("blocks filing until the W-2, driver's license, and sample confirmation are present", async () => {
  await mount(john);
  await click("File New Claim");
  expect(container.querySelectorAll('form input[type="file"]')).toHaveLength(2);
  expect(container.querySelector("#document-pa40")).toBeNull();
  await submit();
  expect(container.querySelector('[role="alert"]')?.textContent).toContain("at least one");
  expect(state.submit).not.toHaveBeenCalled();
  expect(state.upload).not.toHaveBeenCalled();
  await selectDocuments();
  await act(async () => { container.querySelector<HTMLInputElement>('form input[type="checkbox"]')!.click(); });
  await submit();
  expect(container.querySelector('[role="alert"]')?.textContent).toContain("Confirm");
  expect(state.upload).not.toHaveBeenCalled();
});

it("retries a failed upload with its original key while preserving completed uploads", async () => {
  await mount(john);
  await click("File New Claim");
  await selectDocuments();
  const uploaded = { document_id: "w2-reference", document_type: "w2", scan_status: "not_scanned" };
  state.upload.mockResolvedValueOnce(uploaded).mockRejectedValueOnce(new Error("Quarantine unavailable."));
  await submit();
  expect(state.submit).not.toHaveBeenCalled();
  const failedUpload = state.upload.mock.calls[1];
  await click("Your Cases");
  await click("File New Claim");
  expect(container.textContent).toContain("sample-w2.pdf");
  await click("Retry document analysis");
  expect(state.upload).toHaveBeenCalledTimes(3);
  expect(state.upload.mock.calls[2]).toEqual(failedUpload);
  expect(state.review).toHaveBeenCalledOnce();
  expect(state.submit).not.toHaveBeenCalled();
  await confirmReview();
  expect(state.submit).toHaveBeenCalledOnce();
  expect(state.submit.mock.calls[0][0].documents).toHaveLength(2);
});

it("allows document corrections before filing submission but not after an unconfirmed filing request", async () => {
  await mount(john);
  await click("File New Claim");
  await selectDocuments();
  state.upload.mockRejectedValueOnce(new Error("Unsupported file contents."));
  await submit();
  expect(container.querySelector("fieldset")?.disabled).toBe(true);
  await click("Change documents");
  expect(container.querySelector("fieldset")?.disabled).toBe(false);
  expect(container.querySelector('[role="alert"]')).toBeNull();
  expect(state.submit).not.toHaveBeenCalled();
  state.submit.mockRejectedValueOnce(new Error("Unconfirmed response."));
  await submit();
  await confirmReview();
  expect(state.submit).toHaveBeenCalledOnce();
  expect(container.querySelector('form[aria-label="File your claim"]')).not.toBeNull();
  expect(container.textContent).not.toContain("Change documents");
  expect(container.textContent).toContain("Retry the same submission");
});

it("requires a fresh server-calculated PA-40 and confirmation after editing W-2 amounts", async () => {
  await mount(john);
  await click("File New Claim");
  expect(container.textContent?.toLowerCase()).not.toContain("synthetic");
  await selectDocuments();
  await submit();
  expect(state.review).toHaveBeenCalledOnce();
  expect(state.submit).not.toHaveBeenCalled();
  await submit();
  expect(container.querySelector('[role="alert"]')?.textContent).toContain("confirm");
  await act(async () => { container.querySelector<HTMLInputElement>('form input[type="checkbox"]')!.click(); });
  await input("PA tax withheld", "2442.25");
  expect(container.querySelector<HTMLInputElement>('form input[type="checkbox"]')?.checked).toBe(false);
  expect(button("Continue").disabled).toBe(true);
  expect(container.querySelector(".pa40-snapshot")?.textContent).not.toContain("$558");
  await input("Full name", "John H Watson");
  state.review.mockRejectedValueOnce(new Error("Recalculation unavailable.")).mockResolvedValueOnce({
    ...reviewFixture, review_id: "review-corrected",
    information: { ...reviewFixture.information, state_refund_cents: 60000 },
    pa40_draft: { ...reviewFixture.pa40_draft, withholding_cents: 244225, total_withheld_cents: 244200, refund_cents: 60000 },
  });
  await click("Recalculate PA-40");
  expect(container.querySelector('[role="alert"]')?.textContent).toContain("unavailable");
  await click("Recalculate PA-40");
  expect(state.upload).toHaveBeenCalledTimes(2);
  expect(state.review.mock.calls[1]).toEqual(state.review.mock.calls[2]);
  expect(state.review.mock.calls[2][0]).toMatchObject({
    tax_year: 2025, correction: { source_review_id: "review-one", wages_cents: 6000000, withholding_cents: 244225 },
  });
  expect(container.querySelector(".pa40-snapshot")?.textContent).toContain("$600");
  await confirmReview();
  expect(state.submit.mock.calls[0][0]).toMatchObject({
    requested_refund_cents: 60000, review_id: "review-corrected",
    confirmed_information: {
      full_name: "John H Watson", state_refund_cents: 60000, date_of_birth: "1980-01-01",
    },
  });
});

it("keeps a missing W-2 amount blank and never submits a balance due as a refund", async () => {
  state.review.mockResolvedValueOnce({
    ...reviewFixture,
    information: { ...reviewFixture.information, state_refund_cents: null },
    pa40_draft: { ...reviewFixture.pa40_draft, withholding_cents: null, total_withheld_cents: null,
      tax_liability_cents: null, refund_cents: null, balance_due_cents: null },
  }).mockResolvedValueOnce({
    ...reviewFixture, review_id: "review-balance",
    information: { ...reviewFixture.information, state_refund_cents: 0 },
    pa40_draft: { ...reviewFixture.pa40_draft, withholding_cents: 100000, total_withheld_cents: 100000,
      refund_cents: 0, balance_due_cents: 84200 },
  });
  await mount(john);
  await click("File New Claim");
  await selectDocuments();
  await submit();
  expect(container.querySelector(".pa40-snapshot")?.textContent).toContain("Not calculated");
  expect(button("Continue").disabled).toBe(true);
  await input("PA tax withheld", "1000");
  await click("Recalculate PA-40");
  await input("Date of birth", "1980-01-01");
  await signReview();
  await submit();
  await submit();
  expect(container.querySelector(".file-summary")?.textContent).toContain("$842 balance due (demo only)");
  await submit();
  expect(state.submit.mock.calls[0][0]).toMatchObject({ requested_refund_cents: 0, review_id: "review-balance" });
});

it.each([2025, 2024] as const)("uses the selected %i tax year from upload through filing", async (year) => {
  vi.stubGlobal("URL", Object.assign(URL, { createObjectURL: vi.fn(() => "blob:preview"), revokeObjectURL: vi.fn() }));
  state.review.mockResolvedValueOnce({
    ...reviewFixture,
    information: { ...reviewFixture.information, tax_year: year, date_of_birth: "1980-02-03" },
    pa40_draft: { ...reviewFixture.pa40_draft, tax_year: year, rule_version: `pa40-${year}-wages-v1` },
    sources: { date_of_birth: "Driver's license" },
    warnings: [],
  });
  await mount(john);
  await click("File New Claim");
  expect(container.textContent).not.toContain("Never upload real taxpayer information");
  const select = container.querySelector<HTMLSelectElement>(".year-select select")!;
  expect(select.value).toBe("2025");
  await act(async () => {
    select.value = String(year);
    select.dispatchEvent(new Event("change", { bubbles: true }));
  });
  await selectDocuments();
  const tiles = container.querySelectorAll<HTMLButtonElement>(".preview-tile");
  expect(tiles).toHaveLength(2);
  await act(async () => { tiles[0].click(); });
  expect(container.querySelector('[role="dialog"]')).not.toBeNull();
  await act(async () => { document.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape" })); });
  expect(container.querySelector('[role="dialog"]')).toBeNull();
  await submit();
  expect(state.review.mock.calls[0][0]).toMatchObject({ tax_year: year, documents: expect.any(Array) });
  expect(container.querySelector(".pa40-snapshot")?.textContent).toContain(`${year} Pennsylvania PA-40 draft`);
  expect(container.querySelector(".pa40-snapshot")?.textContent).toContain("Not filed with Pennsylvania");
  expect(container.querySelector<HTMLInputElement>('input[type="date"]')?.value).toBe("1980-02-03");
  expect(container.textContent).toContain("Driver's license");
  await signReview();
  await submit();
  await submit();
  expect(container.querySelector(".file-summary")?.textContent).toContain(`Tax year${year}`);
  await submit();
  expect(state.submit.mock.calls[0][0]).toMatchObject({
    tax_year: year, confirmed_information: { tax_year: year, date_of_birth: "1980-02-03" },
  });
});

it("keeps the user on Upload if the draft returned is for another tax year", async () => {
  await mount(john);
  await click("File New Claim");
  const select = container.querySelector<HTMLSelectElement>(".year-select select")!;
  await act(async () => {
    select.value = "2024";
    select.dispatchEvent(new Event("change", { bubbles: true }));
  });
  await selectDocuments();
  await submit();
  expect(container.querySelector('[aria-current="step"]')?.textContent).toBe("1. Upload");
  expect(container.querySelector('[role="alert"]')?.textContent).toContain("selected tax year");
  expect(container.querySelector(".pa40-snapshot")).toBeNull();
  expect(state.submit).not.toHaveBeenCalled();
});

it("puts each preview alongside its own upload control", async () => {
  await mount(john);
  await click("File New Claim");
  await selectDocuments();
  for (const kind of ["w2", "driver_license"]) {
    const row = container.querySelector(`#document-${kind}`)?.closest(".document-upload-row");
    const tiles = row?.querySelectorAll(":scope > .preview-pane .preview-tile");
    expect(tiles).toHaveLength(1);
    expect(tiles?.[0].textContent).toContain(`sample-${kind}.pdf`);
  }
});

it("holds the details through Verify and only files the claim from step 4", async () => {
  state.face.mockResolvedValue(true);
  await mount(john);
  await click("File New Claim");
  await selectDocuments();
  await submit();
  const stepText = () => [...container.querySelectorAll(".claim-steps li")].map((item) => item.textContent);
  expect(stepText()).toEqual(["1. Upload", "2. Review", "3. Verify", "4. File Claim"]);
  await input("Date of birth", "1980-01-01");
  await signReview();
  await submit();
  expect(container.querySelector("#filing-title")?.textContent).toBe("Verify your identity");
  expect(container.querySelector('.claim-steps [aria-current="step"]')?.textContent).toBe("3. Verify");
  expect(container.textContent).toContain("Test my camera");
  await act(async () => { container.querySelector<HTMLInputElement>('form input[type="checkbox"]')!.click(); });
  await submit();
  expect(container.querySelector('.claim-steps [aria-current="step"]')?.textContent).toBe("4. File Claim");
  expect(container.textContent).toContain("You agreed. It starts right after you file.");
  expect(state.submit).not.toHaveBeenCalled();
  await submit();
  expect(state.submit).toHaveBeenCalledOnce();
  expect(state.submit.mock.calls[0][0]).not.toHaveProperty("face_draft_id");
  expect(container.querySelector("#filing-title")?.textContent).toBe("Claim Filed");
});

async function reachFaceStage() {
  state.face.mockResolvedValue(true);
  state.draft.mockResolvedValue({ draftId: "draft-1" });
  await mount(john);
  await click("File New Claim");
  await selectDocuments();
  await submit();
  await input("Date of birth", "1980-01-01");
  await signReview();
  await submit();
  await act(async () => { container.querySelector<HTMLInputElement>('form input[type="checkbox"]')!.click(); });
  await submit();
}

it("does the live camera check before filing and files with the draft id", async () => {
  state.draftStart.mockResolvedValue({ liveness: "passed", attemptsRemaining: 4, transactionRef: "ref-1" });
  await reachFaceStage();
  expect(state.draft).toHaveBeenCalledWith("v1");
  expect(container.querySelector('section[aria-label="Live camera check"]')).not.toBeNull();
  expect(container.querySelector('.claim-steps [aria-current="step"]')?.textContent).toBe("3. Verify");
  expect(state.submit).not.toHaveBeenCalled();
  await click("Start camera check");
  await click("Continue");
  expect(container.querySelector('.claim-steps [aria-current="step"]')?.textContent).toBe("4. File Claim");
  expect(container.textContent).toContain("Completed before filing.");
  await submit();
  expect(state.submit.mock.calls[0][0]).toMatchObject({ face_draft_id: "draft-1" });
});

it("still lets the taxpayer file when the camera check is not completed, without fraud wording", async () => {
  state.draftStart.mockResolvedValue({ liveness: "failed", attemptsRemaining: 3, transactionRef: "ref-1" });
  await reachFaceStage();
  await click("Start camera check");
  expect(container.textContent).not.toMatch(/fraud/i);
  await click("Continue without a completed check");
  expect(container.textContent).toContain("An examiner will review your claim");
  await submit();
  expect(state.submit.mock.calls[0][0]).toMatchObject({ face_draft_id: "draft-1" });
});

it("lets a tax professional file for the taxpayer and records them only after the case exists", async () => {
  state.face.mockResolvedValue(true);
  await mount(john);
  await click("File New Claim");
  await selectDocuments();
  await submit();
  await input("Date of birth", "1980-01-01");
  await signReview();
  await submit();
  await act(async () => { container.querySelector<HTMLInputElement>('input[name="filing-for"][type="radio"]:not(:checked)')!.click(); });
  expect(container.textContent).not.toContain("Test my camera");
  await submit();
  expect(container.querySelector('[role="alert"]')?.textContent).toContain("tax professional's full name");
  await input("Tax professional's full name", "Pat Preparer");
  await input("Professional credential", "SYN-1234");
  await input("Taxpayer's authorization code", "not a code");
  await submit();
  expect(container.querySelector('[role="alert"]')?.textContent).toContain("16 characters");
  await input("Taxpayer's authorization code", "abcd-efgh-jklm-npqr");
  await submit();
  expect(container.querySelector('[role="alert"]')?.textContent).toContain("Confirm the tax professional's attestation");
  await act(async () => { container.querySelector<HTMLInputElement>(".preparer-fields input[type=checkbox]")!.click(); });
  await submit();
  expect(container.textContent).toContain("Pat Preparer (SYN-1234)");
  expect(state.repRecord).not.toHaveBeenCalled();
  await submit();
  expect(state.submit).toHaveBeenCalledOnce();
  expect(state.repRecord).toHaveBeenCalledWith("synthetic-case", {
    preparer_name: "Pat Preparer", credential_ref: "SYN-1234", authorization_code: "abcd-efgh-jklm-npqr",
  });
  expect(container.textContent).toContain("Filing through a tax professional");
  expect(container.textContent).toContain("An examiner will review this filing");
  expect(container.textContent).not.toContain("Step 2: Live camera check");
  expect(JSON.stringify({ ...sessionStorage })).not.toContain("ABCD");
});

it("never claims the professional was recorded when the call fails, and can retry", async () => {
  state.repRecord.mockRejectedValueOnce(new Error("down"));
  await mount(john);
  await click("File New Claim");
  await selectDocuments();
  await submit();
  await input("Date of birth", "1980-01-01");
  await signReview();
  await submit();
  await act(async () => { container.querySelector<HTMLInputElement>('input[name="filing-for"][type="radio"]:not(:checked)')!.click(); });
  await input("Tax professional's full name", "Pat Preparer");
  await input("Professional credential", "SYN-1234");
  await act(async () => { container.querySelector<HTMLInputElement>(".preparer-fields input[type=checkbox]")!.click(); });
  await submit();
  await submit();
  expect(container.textContent).toContain("Filing through a tax professional");
  expect(container.textContent).toContain("nothing was recorded");
  expect(container.textContent).not.toContain("Route:");
  await click("Try again");
  expect(state.repRecord).toHaveBeenCalledTimes(2);
  expect(container.textContent).toContain("Route:");
});

it("shows a taxpayer-issued authorization code once", async () => {
  await mount(john);
  await click("File New Claim");
  await selectDocuments();
  await submit();
  await input("Date of birth", "1980-01-01");
  await signReview();
  await submit();
  await act(async () => { container.querySelector<HTMLInputElement>('input[name="filing-for"][type="radio"]:not(:checked)')!.click(); });
  await click("Create a code");
  expect(container.textContent).toContain("ABCD-EFGH-JKLM-NPQR");
  await click("Hide code");
  expect(container.textContent).not.toContain("ABCD-EFGH-JKLM-NPQR");
});

it("shows only the masked SSN and requires a signature that edits remove", async () => {
  await mount(john);
  await click("File New Claim");
  await selectDocuments();
  await submit();
  const snapshot = () => container.querySelector(".pa40-snapshot")?.textContent ?? "";
  expect(snapshot()).toContain("***-**-1111");
  expect(snapshot()).not.toContain("111-11-1111");
  expect(snapshot()).toContain("Not signed yet");
  await input("Date of birth", "1980-01-01");
  expect(button("Sign PA-40").disabled).toBe(true);
  await signReview();
  expect(state.sign).toHaveBeenCalledWith("review-one", expect.objectContaining({
    method: "typed", typed_name: "John Watson", declaration_accepted: true,
    full_name: "JOHN WATSON", address: "221B Baker Street, London, PA 18042",
  }));
  expect(snapshot()).toContain("Signed electronically (typed) by JOHN WATSON");
  expect(button("Continue").disabled).toBe(false);
  await input("Address", "1 Other Road, London, PA 18042");
  expect(snapshot()).toContain("Not signed yet");
  expect(button("Continue").disabled).toBe(true);
  await submit();
  expect(container.querySelector("#filing-title")?.textContent).toBe("Review your PA-40 draft");
  expect(container.querySelector('[role="alert"]')?.textContent).toMatch(/confirm|Sign/);
});

it("does not mark the PA-40 signed when the signing call fails", async () => {
  state.sign.mockRejectedValueOnce(new Error("Signing unavailable."));
  await mount(john);
  await click("File New Claim");
  await selectDocuments();
  await submit();
  await signReview();
  expect(container.querySelector('[role="alert"]')?.textContent).toContain("Signing unavailable");
  expect(container.querySelector(".pa40-snapshot")?.textContent).toContain("Not signed yet");
  expect(button("Continue").disabled).toBe(true);
});

it("does not let a missing camera check block filing", async () => {
  await mount(john);
  await click("File New Claim");
  await selectDocuments();
  await submit();
  await confirmReview();
  expect(state.submit).toHaveBeenCalledOnce();
});

it("shows only the filed confirmation and status in step 4", async () => {
  await mount(john);
  await click("File New Claim");
  await selectDocuments();
  await submit();
  await confirmReview();
  const steps = container.querySelectorAll(".claim-steps li");
  expect(steps[3].textContent).toBe("4. File Claim");
  expect(steps[3].getAttribute("aria-current")).toBe("step");
  expect(container.querySelector("#filing-title")?.textContent).toBe("Claim Filed");
  expect(container.querySelector("form")).toBeNull();
  expect(container.querySelector(".document-category")).toBeNull();
  const success = container.querySelector(".success")!;
  expect(success.textContent).toContain("Your claim was filed");
  expect(success.nextElementSibling?.classList.contains("filed-status")).toBe(true);
  expect(container.textContent).toContain("Verify your identity");
  await click("File another claim");
  expect(container.querySelector(".success")).toBeNull();
  expect(container.querySelector(".document-category")).not.toBeNull();
});

it("retries analysis without reuploading and discards an old account's analysis result", async () => {
  await mount(john);
  await click("File New Claim");
  await selectDocuments();
  state.review.mockRejectedValueOnce(new Error("Reading service unavailable."));
  await submit();
  expect(state.upload).toHaveBeenCalledTimes(2);
  const first = state.review.mock.calls[0];
  let resolve!: (value: object) => void;
  state.review.mockReturnValueOnce(new Promise((done) => { resolve = done; }));
  await click("Retry document analysis");
  expect(state.upload).toHaveBeenCalledTimes(2);
  expect(state.review.mock.calls[1]).toEqual(first);
  await publish(other);
  await act(async () => { resolve({ review_id: "old-review", information: { full_name: "John Watson" } }); });
  await click("File New Claim");
  expect(container.textContent).not.toContain("John Watson");
  expect(state.submit).not.toHaveBeenCalled();
  expect(container.querySelector('form[aria-label="Review PA-40 draft"]')).toBeNull();
});

it("shows a compact profile menu with appearance controls and explicit logout errors", async () => {
  await mount(john);
  const menu = container.querySelector<HTMLDetailsElement>(".profile-menu")!;
  expect(menu.open).toBe(false);
  expect(menu.querySelector("summary")?.textContent).not.toContain(john.username);
  await act(async () => { menu.querySelector("summary")!.click(); });
  expect(menu.open).toBe(true);
  const appearance = menu.querySelector("select")!;
  await act(async () => {
    appearance.value = "dark"; appearance.dispatchEvent(new Event("change", { bubbles: true }));
  });
  expect(document.documentElement.dataset.theme).toBe("dark");
  await act(async () => {
    appearance.value = "light"; appearance.dispatchEvent(new Event("change", { bubbles: true }));
  });
  expect(document.documentElement.dataset.theme).toBe("light");
  state.signOut.mockRejectedValueOnce(new Error("blocked"));
  await click("Log out");
  expect(menu.querySelector('[role="alert"]')?.textContent).toContain("could not complete");
  await click("Log out");
  expect(state.signOut).toHaveBeenCalledTimes(2);
  expect(menu.querySelector('[role="alert"]')).toBeNull();
  await act(async () => { menu.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape", bubbles: true })); });
  expect(menu.open).toBe(false);
});

it("validates profile images and clears the local photo on account changes", async () => {
  const revoke = vi.fn();
  vi.stubGlobal("URL", class extends URL {
    static createObjectURL = vi.fn(() => "blob:profile-photo");
    static revokeObjectURL = revoke;
  });
  vi.stubGlobal("Image", class {
    onload?: () => void;
    set src(_value: string) { this.onload?.(); }
  });
  await mount(john);
  const photo = container.querySelector<HTMLInputElement>('.profile-menu input[type="file"]')!;
  async function choose(file: File) {
    await act(async () => {
      Object.defineProperty(photo, "files", { configurable: true, value: [file] });
      photo.dispatchEvent(new Event("change", { bubbles: true }));
    });
  }
  await choose(new File(["x"], "profile.svg", { type: "image/svg+xml" }));
  expect(container.querySelector('[role="alert"]')?.textContent).toContain("PNG or JPG");
  await choose(new File(["sample-photo"], "profile.png", { type: "image/png" }));
  expect(container.querySelector(".avatar img")?.getAttribute("src")).toBe("blob:profile-photo");
  await publish(other);
  expect(container.querySelector(".avatar img")).toBeNull();
  expect(revoke).toHaveBeenCalledWith("blob:profile-photo");
});
