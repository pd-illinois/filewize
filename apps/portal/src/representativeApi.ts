import type { components } from "./api.generated";
import { ApiError, request } from "./api";

export type RepresentativeStatus = components["schemas"]["RepresentativeStatus"];
export type IssuedAuthorization = components["schemas"]["IssuedAuthorization"];
export type PreparerDetails = { preparer_name: string; credential_ref: string; authorization_code?: string };

// Must match the backend wording version; a stale value is refused with 409.
export const attestationVersion = "preparer-2026-12";
export const attestationText = "I am a tax professional preparing and filing this return for the taxpayer. "
  + "I am responsible for what I submit. I understand that this attestation and any code do not prove the "
  + "taxpayer's identity, and that an examiner will review this filing.";

export type RepresentativeApi = {
  issueCode(): Promise<IssuedAuthorization>;
  record(caseId: string, details: PreparerDetails): Promise<RepresentativeStatus>;
};

export class RepresentativeApiError extends Error {
  constructor(readonly code: string) { super(code); }
}

function translate(cause: unknown): RepresentativeApiError {
  if (cause instanceof ApiError) return new RepresentativeApiError(cause.code ?? "unknown");
  // Network and sign-in failures: nothing was recorded.
  return new RepresentativeApiError("dependency_unavailable");
}

export function createRepresentativeApi(send: typeof request = request): RepresentativeApi {
  return {
    async issueCode() {
      try {
        return await send<IssuedAuthorization>("/api/v1/representative-authorizations", { method: "POST" });
      } catch (cause) { throw translate(cause); }
    },
    async record(caseId, details) {
      const body = {
        preparer_name: details.preparer_name,
        credential_ref: details.credential_ref,
        attestation_accepted: true,
        attestation_version: attestationVersion,
        authorization_code: details.authorization_code || null,
      };
      try {
        return await send<RepresentativeStatus>(`/api/v1/cases/${encodeURIComponent(caseId)}/representative`, {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(body),
        });
      } catch (cause) { throw translate(cause); }
    },
  };
}
