import type { components } from "./api.generated";
import { accessToken } from "./auth";

export type TaxpayerCase = components["schemas"]["TaxpayerCase"];
export type Filing = components["schemas"]["FilingSubmission"];
export type DocumentType = components["schemas"]["DocumentType"];
export type UploadedDocument = components["schemas"]["UploadedDocument"];
export type DocumentReview = components["schemas"]["DocumentReview"];
export type DocumentReviewRequest = components["schemas"]["DocumentReviewRequest"];
export type Pa40Signature = components["schemas"]["Pa40Signature"];
export type Pa40SignatureRequest = components["schemas"]["Pa40SignatureRequest"];
export type ClaimInformation = components["schemas"]["ClaimInformation"];
export type SubmittedClaim = components["schemas"]["SubmittedClaim"];

const apiUrl = import.meta.env.VITE_API_URL || "http://127.0.0.1:8000";
const baseUrl = apiUrl.replace(/\/$/, "");

const messages: Record<string, string> = {
  identity_not_configured: "Identity integration is not configured.",
  database_not_configured: "The case database is not configured.",
  database_unavailable: "The case database is unavailable. Your submission is not confirmed.",
  examiner_assignment_not_configured: "Examiner assignment is pending configuration.",
  invalid_access_token: "Your session is invalid. Sign in again.",
  role_not_permitted: "This account is not authorized for the taxpayer portal.",
  idempotency_key_reused: "This submission key already belongs to a different filing.",
  invalid_request: "Check the claim information and required documents.",
  document_format_invalid: "A document is not a supported PNG, JPG/JPEG, or PDF. File contents must match the format.",
  document_size_invalid: "Each document must be nonempty and 10 MB or less.",
  document_key_reused: "This upload identifier already belongs to different document contents.",
  document_not_available: "A document is unavailable, belongs to another account, or is already attached to another filing.",
  documents_required: "Add one sample W-2 and at least one driver's-license file.",
  filing_documents_too_large: "The combined documents must be 30 MB or less.",
  evidence_storage_not_configured: "Document storage is not configured. Your filing has not been confirmed.",
  evidence_storage_unavailable: "Azure document quarantine is unavailable. Retry the same submission when it is restored.",
  evidence_quarantine_not_private: "Document uploads are blocked because the Azure quarantine is not private.",
  document_integrity_failed: "A stored document could not be verified. Select your files again.",
  document_analysis_not_configured: "Document Intelligence is not configured. Your claim has not been filed.",
  document_analysis_unavailable: "Document Intelligence could not finish reading your files. Retry the analysis.",
  document_analysis_busy: "These files are already being analyzed. Wait for the current request, then retry.",
  document_review_required: "Review and confirm the information for these documents before filing.",
  document_review_expired: "This document review has expired. Select your files again for a new review.",
  pa40_one_w2_required: "This PA-40 demo supports one W-2 per filing.",
  pa40_signature_required: "Sign your PA-40 draft on the Review step before filing.",
  pa40_signature_invalid: "That signature could not be accepted. Draw or type it again.",
  pa40_w2_unreadable: "We could not read one W-2 with a tax year. Select a clearer sample W-2.",
  pa40_w2_year_mismatch: "The W-2 year does not match the selected tax year.",
  pa40_w2_state_unsupported: "Use a sample W-2 with one Pennsylvania entry in box 15.",
  pa40_wages_unsupported: "The PA-40 demo does not support statutory employee income.",
  case_not_found: "This filing is unavailable or does not belong to your account.",
  document_not_found: "This document is unavailable or does not belong to this filing.",
  help_chat_unavailable: "The TaxPayer Help assistant is unavailable right now. Please try again shortly.",
  help_chat_not_configured: "The TaxPayer Help assistant is not available in this environment yet.",
  face_draft_not_found: "This camera check is no longer available. Nothing was decided against you.",
  face_draft_already_used: "This camera check was already attached to a filing.",
  face_draft_limit_reached: "Too many camera checks are open for this account. Try again later.",
};

export class ApiError extends Error {
  constructor(message: string, readonly code?: string, readonly status?: number) { super(message); }
}

async function authorizedResponse(path: string, init?: RequestInit): Promise<Response> {
  const token = await accessToken();
  let response: Response;
  try {
    response = await fetch(`${baseUrl}${path}`, {
      ...init,
      headers: { ...init?.headers, Authorization: `Bearer ${token}` },
    });
  } catch {
    throw new Error("The case service is unreachable. No new submission is confirmed.");
  }
  if (!response.ok) {
    let code: string | undefined;
    try {
      const body: unknown = await response.json();
      if (body && typeof body === "object" && "error" in body) {
        const error = body.error;
        if (error && typeof error === "object" && "code" in error && typeof error.code === "string")
          code = error.code;
      }
    } catch {
      throw new ApiError(`The case service returned an unreadable error (${response.status}).`, undefined, response.status);
    }
    throw new ApiError(
      (code && messages[code]) || `The case request failed (${response.status}).`, code, response.status,
    );
  }
  return response;
}

export async function request<T>(path: string, init?: RequestInit): Promise<T> {
  const response = await authorizedResponse(path, init);
  if (response.status === 204) return undefined as T;
  return response.json() as Promise<T>;
}

export function listCases() {
  return request<TaxpayerCase[]>("/api/v1/cases");
}

export function askHelp(message: string) {
  return request<{ reply: string }>("/api/v1/help/chat", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ message }),
  });
}
export function getSubmittedClaim(caseId: string) {
  return request<SubmittedClaim>(`/api/v1/cases/${encodeURIComponent(caseId)}/submission`);
}

export async function downloadClaimDocument(caseId: string, documentId: string) {
  const response = await authorizedResponse(
    `/api/v1/cases/${encodeURIComponent(caseId)}/documents/${encodeURIComponent(documentId)}`,
  );
  return response.blob();
}

export function submitFiling(filing: Filing, key: string) {
  return request<TaxpayerCase>("/api/v1/cases", {
    method: "POST",
    headers: { "Content-Type": "application/json", "Idempotency-Key": key },
    body: JSON.stringify(filing),
  });
}

export function uploadDocument(kind: DocumentType, file: File, contentType: string, key: string) {
  return request<UploadedDocument>(`/api/v1/documents/${kind}`, {
    method: "POST",
    headers: { "Content-Type": contentType, "Idempotency-Key": key },
    body: file,
  });
}

export function reviewDocuments(review: DocumentReviewRequest, key: string) {
  return request<DocumentReview>("/api/v1/document-reviews", {
    method: "POST",
    headers: { "Content-Type": "application/json", "Idempotency-Key": key },
    body: JSON.stringify(review),
  });
}

export function signPa40(reviewId: string, signature: Pa40SignatureRequest) {
  return request<Pa40Signature>(`/api/v1/document-reviews/${reviewId}/signature`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(signature),
  });
}

export function refundCents(value: string): number {
  if (!/^\d{1,7}(\.\d{1,2})?$/.test(value)) throw new Error("Enter a valid refund amount.");
  const [whole, fraction = ""] = value.split(".");
  const cents = Number(whole) * 100 + Number(fraction.padEnd(2, "0"));
  if (cents > 100000000) throw new Error("The refund limit is $1,000,000.");
  return cents;
}
