export interface QueueItem {
  case_id: string;
  state: string;
  reason: string;
  record_version: number;
  expires_at: string;
  updated_at: string;
  synthetic: true;
  claim_reference?: string;
  tax_year?: number;
  submitted_at?: string;
  taxpayer_name?: string;
  requested_refund_cents?: number;
  next_step?: string;
  risk_status?: "simulated" | "unavailable";
  risk_score?: number;
  document_status?: string;
  proofing_status?: string;
  proofing_source?: string;
  last_decision_id?: string;
  last_decision_outcome?: "recorded" | "rejected";
}

export interface Decision {
  request_id: string;
  case_id: string;
  delivery: "pending" | "published" | "expired";
}

export interface Queue {
  cases: QueueItem[];
  decisions: Decision[];
  publisher: "running" | "unavailable";
  notifications?: "configured" | "not_configured" | "unavailable";
  supervisor_workspace?: boolean;
}

export function decisionStatus(item: QueueItem, decision: Decision) {
  if (item.last_decision_id === decision.request_id) return item.last_decision_outcome!;
  if (decision.delivery === "expired") return "expired_unconfirmed";
  return "pending_local_ack";
}

export function canDecide(item: QueueItem, decisions: Decision[], now = Date.now()) {
  return item.state === "NeedsExaminerReview"
    && Date.parse(item.expires_at) > now
    && !decisions.some((decision) => decision.case_id === item.case_id
      && decisionStatus(item, decision) === "pending_local_ack");
}
