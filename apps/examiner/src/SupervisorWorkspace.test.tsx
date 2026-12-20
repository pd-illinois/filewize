// @vitest-environment jsdom
import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import type { Session } from "./auth";

const mock = vi.hoisted(() => ({ request: vi.fn() }));
vi.mock("./api", () => ({ request: mock.request, response: vi.fn() }));
import { SupervisorActionForm, SupervisorWorkspace } from "./SupervisorWorkspace";

let host: HTMLDivElement, root: Root;
const session = {} as Session;
const summary = {
  scope: "synthetic-project", case_count: 2, states: { Assessing: 1, Held: 1 },
  workload: [{ examiner_id: "examiner-a", name: "Verified examiner", active: 1, total: 2, escalations: 1 }],
  open_escalations: 1, attention: { expired_workflow_windows: 1 },
  metrics: { fraud_losses: "unavailable", appeals: "unavailable" },
  observed_at: "2026-01-02T12:00:00Z", last_successful_sync: "2026-01-02T11:59:50Z",
  replication_stale: false,
};
beforeEach(() => {
  Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true });
  vi.clearAllMocks();
  host = document.createElement("div"); document.body.append(host); root = createRoot(host);
  mock.request.mockImplementation(async (_session, path) => {
    if (path === "/api/supervisor/workspace") return summary;
    if (path.startsWith("/api/supervisor/cases?")) return { cases: [], next: null };
    throw new Error("Unexpected request");
  });
});
afterEach(async () => { await act(async () => root.unmount()); host.remove(); });
async function click(label: string) {
  const button = [...host.querySelectorAll("button")].find((item) => item.textContent?.includes(label));
  if (!button) throw new Error(`Missing button ${label}`);
  await act(async () => button.click());
}

it("keeps unavailable governance measures distinct from real counts and statutory deadlines", async () => {
  await act(async () => root.render(<SupervisorWorkspace session={session} view="supervisor" refreshKey={0} />));
  expect(host.textContent).toContain("Last successful ledger replication");
  expect(host.textContent).toContain("not statutory tax deadlines");
  expect(host.textContent).not.toContain("fraud losses");
  await act(async () => root.render(<SupervisorWorkspace session={session} view="supervisor-governance" refreshKey={0} />));
  expect(host.textContent).toContain("Unavailable: no admitted measured data");
  expect(host.textContent).toContain("does not grant hold-release");
  expect(host.querySelectorAll("button")).toHaveLength(0);
});

it("filters escalations on the server and does not infer a zero count after failure", async () => {
  await act(async () => root.render(<SupervisorWorkspace session={session} view="supervisor-escalations" refreshKey={0} />));
  expect(mock.request).toHaveBeenCalledWith(session, "/api/supervisor/cases?escalated=true");
  mock.request.mockRejectedValue(new Error("Ledger bridge unavailable"));
  await act(async () => root.render(<SupervisorWorkspace session={session} view="supervisor" refreshKey={1} />));
  expect(host.textContent).toContain("No case counts or actions are inferred");
  expect(host.textContent).not.toContain("Cases in scope");
});

it("retains an uncertain intent for identical retries and requires a ledger acknowledgment", async () => {
  const bodies: { request_id: string }[] = [];
  mock.request.mockImplementation(async (_session, path, body) => {
    if (path.startsWith("/api/workspace/requests/"))
      return { request_id: bodies[0].request_id, status: "recorded", code: "supervisor_action_recorded" };
    bodies.push(body);
    if (bodies.length === 1) throw new Error("Transport response lost");
    return { request_id: body.request_id, status: "pending_local_ack", code: "awaiting_authoritative_ledger" };
  });
  await act(async () => root.render(<SupervisorActionForm session={session} path="/api/cases/case-a/escalations"
    initial={{ action: "escalate", expected_record_version: 3 }} onDone={vi.fn()} />));
  const textarea = host.querySelector("textarea")!;
  await act(async () => {
    Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, "value")!.set!.call(textarea, "Please review the sample evidence.");
    textarea.dispatchEvent(new Event("input", { bubbles: true }));
  });
  await act(async () => host.querySelector("form")!.dispatchEvent(new Event("submit", { bubbles: true, cancelable: true })));
  await click("Confirm request");
  expect(host.textContent).toContain("No action is confirmed");
  await click("Retry same request");
  expect(bodies[1]).toEqual(bodies[0]);
  expect(host.textContent).not.toContain("Action recorded by");
  await click("Check acknowledgment");
  expect(host.textContent).toContain("Action recorded by the authoritative ledger");
});
