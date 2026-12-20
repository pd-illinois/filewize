// @vitest-environment jsdom
import type { AccountInfo } from "@azure/msal-browser";
import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import type { Notice } from "./api";

const mock = vi.hoisted(() => ({
  account: undefined as ((account: AccountInfo | null) => void) | undefined,
  receive: undefined as ((items: Notice[]) => void) | undefined,
  signal: undefined as AbortSignal | undefined,
  request: vi.fn(), signOut: vi.fn(), response: vi.fn(),
}));
vi.mock("./auth", () => ({
  createSession: vi.fn(async (_config, changed) => {
    mock.account = changed;
    return { client: {}, scope: "workforce", embedded: false, dispose: vi.fn() };
  }),
  signIn: vi.fn(), signOut: mock.signOut,
}));
vi.mock("./api", () => ({
  request: mock.request, response: mock.response,
  streamNotices: vi.fn((_session, signal, receive) => {
    mock.signal = signal; mock.receive = receive;
    return new Promise<void>((resolve) => signal.addEventListener("abort", () => resolve()));
  }),
}));
import { App } from "./App";

const examiner: AccountInfo = {
  homeAccountId: "examiner-a", localAccountId: "examiner-a", tenantId: "test-tenant",
  environment: "test", name: "Assigned Examiner", username: "examiner@example.invalid",
};
const id = "30000000-0000-4000-8000-000000000001";
const notice: Notice = {
  notification_id: "notice-1", case_id: id, claim_reference: "FW-2026-12345678",
  created_at: "2026-01-01T12:00:00Z", read: false, email_state: "accepted",
};
const item = {
  case_id: id, claim_reference: notice.claim_reference, state: "Assessing", record_version: 2,
  updated_at: notice.created_at, submitted_at: notice.created_at, tax_year: 2025,
  taxpayer_name: "Submitted Name", requested_refund_cents: 50000,
};
let root: Root, host: HTMLDivElement;
beforeEach(() => {
  vi.clearAllMocks(); mock.account = undefined; mock.receive = undefined;
  history.replaceState(null, "", "/");
  Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true });
  vi.stubGlobal("fetch", vi.fn(async () => ({
    ok: true, json: async () => ({ configured: true }),
  })));
  vi.stubGlobal("requestAnimationFrame", (action: FrameRequestCallback) => { action(0); return 1; });
  mock.request.mockImplementation(async (_session, path) => {
    if (path === "/api/access") return { roles: ["Examiner"] };
    if (path === "/api/queue") return { cases: [item], decisions: [], publisher: "running", notifications: "configured" };
    if (path === `/api/cases/${id}`) return { ...item, documents: [], confirmed_information: {
      full_name: "Confirmed corrected name", address: "Submitted address",
      total_income_cents: 5000000,
    }, requested_refund_cents: 50000 };
    if (path.endsWith("/read")) return { status: "read" };
    throw new Error(`Unexpected request ${path}`);
  });
  host = document.createElement("div"); document.body.append(host); root = createRoot(host);
});
afterEach(async () => {
  await act(async () => root.unmount()); host.remove(); vi.unstubAllGlobals();
});
async function mount() { await act(async () => root.render(<App />)); }
async function login() { await act(async () => mock.account?.(examiner)); }
async function click(text: string) {
  const found = [...host.querySelectorAll("button")].find((button) => button.textContent?.includes(text));
  if (!found) throw new Error(`No button: ${text}`);
  await act(async () => found.click());
}

it("preserves the claim deep link through sign-in and shows the submitted correction", async () => {
  location.hash = `/claims/${id}`;
  await mount();
  expect(host.textContent).toContain("Sign in to workbench");
  await login();
  expect(host.textContent).toContain("Confirmed corrected name");
  expect(mock.request).toHaveBeenCalledWith(expect.anything(), `/api/cases/${id}`);
  expect(host.textContent).not.toContain("Sherlock");
});

it("downloads the case summary through the authenticated workbench client", async () => {
  location.hash = `/claims/${id}`;
  mock.response.mockResolvedValue({ blob: async () => new Blob(["docx"]) });
  const createObjectURL = vi.fn(() => "blob:summary");
  vi.stubGlobal("URL", Object.assign(URL, { createObjectURL, revokeObjectURL: vi.fn() }));
  await mount(); await login();
  await click("Download case summary");
  expect(mock.response).toHaveBeenCalledWith(expect.anything(), `/api/cases/${id}/summary`);
  expect(createObjectURL).toHaveBeenCalledOnce();
});

it("deduplicates live popups, keeps history, and aborts on account change", async () => {
  await mount(); await login();
  await act(async () => mock.receive?.([]));
  await act(async () => mock.receive?.([notice]));
  expect(host.querySelector(".claim-toast")?.textContent).toContain(notice.claim_reference);
  await click("Dismiss");
  await act(async () => mock.receive?.([notice]));
  expect(host.querySelector(".claim-toast")).toBeNull();
  await click("Notifications");
  expect(host.textContent).toContain("accepted by provider, delivery not confirmed");
  const signal = mock.signal;
  await act(async () => mock.account?.({ ...examiner, homeAccountId: "examiner-b", name: "Other Examiner" }));
  expect(signal?.aborted).toBe(true);
  expect(host.textContent).not.toContain("New claim assigned:");
  expect(host.textContent).toContain("Other Examiner");
});

it("signs out the workforce session, not the taxpayer client", async () => {
  await mount(); await login();
  const profile = host.querySelector<HTMLElement>(".profile-menu summary");
  expect(profile).not.toBeNull();
  await act(async () => profile!.click());
  await click("Log out");
  expect(mock.signOut).toHaveBeenCalledOnce();
});

it("shows five authorized Supervisor views and clears them when the account changes", async () => {
  const original = mock.request.getMockImplementation()!;
  let supervisor = true;
  const summary = {
    scope: "synthetic-project", case_count: 1, states: { Assessing: 1 },
    workload: [], open_escalations: 0, attention: {}, metrics: {},
    observed_at: notice.created_at, last_successful_sync: notice.created_at,
    replication_stale: false,
  };
  mock.request.mockImplementation(async (session, path, body) => {
    if (path === "/api/access" && supervisor)
      return { roles: ["Supervisor"], supervisor_workspace: true };
    if (path === "/api/supervisor/workspace") return summary;
    if (path.startsWith("/api/supervisor/cases?"))
      return { cases: [{ ...item, claim_reference: "FW-SUPERVISOR-ONLY",
        examiner_id: "verified-examiner", examiner_name: "Verified examiner",
        open_escalations: 0, assignment_follow_up: false, handoff_pending: false }], next: null };
    return original(session, path, body);
  });
  await mount(); await login();
  for (const label of ["Overview", "All cases", "Escalations", "Team workload", "Outcomes & governance"])
    expect([...host.querySelectorAll("nav button")].some((button) => button.textContent?.includes(label))).toBe(true);
  expect(host.textContent).not.toContain("Request simulated hold release");
  await click("All cases");
  expect(host.textContent).toContain("FW-SUPERVISOR-ONLY");
  supervisor = false;
  await act(async () => mock.account?.({ ...examiner, homeAccountId: "different-examiner" }));
  expect(host.textContent).toContain("Assigned claims");
  expect(host.textContent).not.toContain("FW-SUPERVISOR-ONLY");
  expect(host.textContent).not.toContain("Outcomes & governance");
});

it("reuses unconfirmed decisions and blocks a second action when refresh fails after acceptance", async () => {
  const original = mock.request.getMockImplementation()!;
  const sent: { request_id: string }[] = [];
  mock.request.mockImplementation(async (session, path, body) => {
    if (path.endsWith("/decisions")) {
      sent.push(body);
      if (sent.length === 1) throw new Error("Unconfirmed submission");
      return { status: "pending_local_ack" };
    }
    if (path === "/api/queue") {
      if (sent.length > 1) throw new Error("Queue refresh failed");
      return { cases: [{ ...item, state: "NeedsExaminerReview", reason: "high_risk",
        expires_at: "2099-01-01T00:00:00Z" }], decisions: [], publisher: "running",
        notifications: "configured" };
    }
    return original(session, path, body);
  });
  location.hash = `/claims/${id}`;
  await mount(); await login();
  await click("Retain hold for review");
  await click("Retry the same decision");
  expect(sent).toHaveLength(2);
  expect(sent[0].request_id).toBe(sent[1].request_id);
  expect(host.textContent).toContain("Queue refresh failed");
  const retain = [...host.querySelectorAll("button")].find((button) =>
    button.textContent === "Retain hold for review");
  expect(retain?.disabled).toBe(true);
});
