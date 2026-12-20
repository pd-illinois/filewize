import { useEffect, useState } from "react";
import { request } from "./api";
import type { Session } from "./auth";

export interface HelpInquiry {
  inquiry_id: string; case_id: string; claim_reference: string;
  category: "claim_status" | "verification_help" | "other";
  status: "open" | "closed"; created_at: string;
}

const categories: Record<HelpInquiry["category"], string> = {
  claim_status: "Claim status", verification_help: "Verification help", other: "Other question",
};

export function HelpInquiriesPanel({ session, onOpen }: { session: Session; onOpen: (caseId: string) => void }) {
  const [items, setItems] = useState<HelpInquiry[]>();
  const [error, setError] = useState("");
  useEffect(() => {
    let active = true;
    setItems(undefined); setError("");
    request<HelpInquiry[]>(session, "/api/help-inquiries")
      .then((result) => { if (active) setItems(result); })
      .catch((cause: unknown) => { if (active) setError(cause instanceof Error ? cause.message : "The request failed."); });
    return () => { active = false; };
  }, [session]);
  return <section className="panel" aria-label="Help inquiries">
    <h2>Taxpayer help inquiries</h2>
    <p className="hint">Questions taxpayers raised with the Help assistant about claims assigned to you.
      The list shows the topic only. Open the claim for details.</p>
    {error && <p className="error" role="alert">{error}</p>}
    {!error && !items && <p role="status">Loading...</p>}
    {items && !items.length && <p>No help inquiries for your claims.</p>}
    {items && items.length > 0 && <ul className="workbench-notices">{items.map((item) => <li key={item.inquiry_id}>
      <div><strong>{item.claim_reference}: {categories[item.category]}</strong>
        <p className="hint">{new Date(item.created_at).toLocaleString()} &middot; {item.status === "open" ? "Open" : "Closed"}</p></div>
      <button className="secondary" onClick={() => onOpen(item.case_id)}>View claim</button>
    </li>)}</ul>}
  </section>;
}
