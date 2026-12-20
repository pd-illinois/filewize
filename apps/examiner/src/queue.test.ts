import { describe, expect, it } from "vitest";
import { canDecide, decisionStatus, type QueueItem } from "./queue";

const item: QueueItem = {
  case_id: "case", state: "NeedsExaminerReview", reason: "high_risk", record_version: 3,
  expires_at: "2030-01-02T00:00:00Z", updated_at: "2030-01-01T00:00:00Z", synthetic: true,
};
const decision = { request_id: "request", case_id: "case", delivery: "published" as const };

describe("authoritative acknowledgment boundary", () => {
  it("does not mistake published for recorded", () => {
    expect(decisionStatus(item, decision)).toBe("pending_local_ack");
    expect(canDecide(item, [decision], Date.parse(item.updated_at))).toBe(false);
  });
  it("matches the exact acknowledged request", () => {
    expect(decisionStatus({ ...item, last_decision_id: "request", last_decision_outcome: "recorded" }, decision))
      .toBe("recorded");
    expect(decisionStatus({ ...item, last_decision_id: "different", last_decision_outcome: "recorded" }, decision))
      .toBe("pending_local_ack");
  });
  it("disables expired and unconfirmed execution decisions", () => {
    expect(canDecide(item, [], Date.parse(item.expires_at))).toBe(false);
    expect(canDecide({ ...item, state: "ExecutionPending" }, [], Date.parse(item.updated_at))).toBe(false);
    expect(decisionStatus(item, { ...decision, delivery: "expired" })).toBe("expired_unconfirmed");
  });
});
