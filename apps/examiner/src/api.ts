import type { Session } from "./auth";
import type { SubmittedClaim } from "../../portal/src/api";

export type Claim = SubmittedClaim;
export interface Notice {
  notification_id: string; case_id: string; claim_reference: string;
  created_at: string; read: boolean; email_state: string;
}

const errors: Record<string, string> = {
  supervisor_scope_not_configured: "The enhanced Supervisor workspace is not activated for this project. Scope setup, migration and the ledger bridge are required.",
  supervisor_projection_pending: "The project projection is awaiting a successful ledger synchronization.",
  supervisor_projection_stale: "Project replication is stale. Refresh after synchronization recovers.",
  supervisor_request_pending: "A supervisory request is already awaiting ledger acknowledgment for this case. Refresh before making another request.",
  supervisor_reassignment_not_activated: "Reassignment is not activated. Updated authority guards must be verified in every affected runtime before transfers are enabled.",
  assignment_handoff_pending: "Assignment handoff is pending. Access and actions are paused until the ledger acknowledges the transfer.",
  assignment_follow_up_required: "This transferred case requires controlled versioned follow-up. Previous assessment work has not been restarted.",
  target_examiner_ineligible: "The selected examiner is no longer eligible. Refresh the verified roster.",
  stale_record_version: "The case changed. Refresh and review its current version before making a new request.",
  examiner_roster_stale: "The verified examiner roster has expired. Directory synchronization must recover.",
  case_not_found: "This claim is unavailable or is not assigned to your account.",
  claim_notifications_not_configured: "Claim details and notifications are awaiting service configuration.",
  notification_not_found: "This notification is unavailable for your account.",
  workforce_role_required: "Your account has no authorized workbench role.",
  examiner_role_required: "An Examiner role is required.",
  help_inquiries_not_configured: "Help inquiries are awaiting service configuration.",
  package_not_found: "No evidence package is available for this claim.",
  package_stale: "The evidence package is out of date. Rebuild it with the Examiner Assistant before deciding.",
  release_not_recommended: "A release request needs a complete package that recommends release review.",
  package_expired: "The evidence package has expired. Rebuild it before deciding.",
  azure_dependency_unavailable: "The workbench's Azure dependency is unavailable. Try again.",
};

export async function response(session: Session, path: string, init?: RequestInit) {
  const account = session.client.getActiveAccount();
  if (!account) throw new Error("Sign in to the workbench.");
  const token = await session.client.acquireTokenSilent({ account, scopes: [session.scope] });
  if (account.homeAccountId !== session.client.getActiveAccount()?.homeAccountId)
    throw new Error("The account changed. Sign in again.");
  const result = await fetch(path, { ...init,
    headers: { "Content-Type": "application/json", ...init?.headers,
      Authorization: `Bearer ${token.accessToken}` },
  });
  if (account.homeAccountId !== session.client.getActiveAccount()?.homeAccountId)
    throw new Error("The account changed. Sign in again.");
  if (!result.ok) {
    const body: unknown = await result.json();
    const code = body && typeof body === "object" && "error" in body
      && body.error && typeof body.error === "object" && "code" in body.error
      && typeof body.error.code === "string" ? body.error.code : "";
    throw new Error(errors[code] || `Workbench request failed (${result.status}). Refresh before retrying an unconfirmed action.`);
  }
  return result;
}

export async function request<T>(session: Session, path: string, body?: unknown): Promise<T> {
  return (await response(session, path, body === undefined ? undefined : {
    method: "POST", body: JSON.stringify(body),
  })).json() as Promise<T>;
}

export async function streamNotices(
  session: Session, signal: AbortSignal, receive: (items: Notice[]) => void,
) {
  const result = await response(session, "/api/notifications/stream", { signal });
  if (!result.body) throw new Error("Live notification streaming is unavailable.");
  const reader = result.body.getReader();
  const decoder = new TextDecoder();
  let buffer = "";
  try {
    while (!signal.aborted) {
      const { done, value } = await reader.read();
      if (done) return;
      buffer += decoder.decode(value, { stream: true });
      if (buffer.length > 262144) throw new Error("Notification update exceeded the supported size.");
      let end: number;
      while ((end = buffer.indexOf("\n\n")) >= 0) {
        const event = buffer.slice(0, end);
        buffer = buffer.slice(end + 2);
        const data = event.split("\n").find((line) => line.startsWith("data: "));
        if (data) receive(JSON.parse(data.slice(6)) as Notice[]);
      }
    }
  } finally { await reader.cancel(); reader.releaseLock(); }
}
