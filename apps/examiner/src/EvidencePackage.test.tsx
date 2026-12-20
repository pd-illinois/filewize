// @vitest-environment jsdom
import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import type { Session } from "./auth";

const mock = vi.hoisted(() => ({ request: vi.fn() }));
vi.mock("./api", () => ({ request: mock.request }));
import { EvidencePackagePanel, type StoredPackage } from "./EvidencePackage";

let host: HTMLDivElement, root: Root;
const session = {} as Session;
beforeEach(() => {
  Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true });
  vi.clearAllMocks();
  host = document.createElement("div"); document.body.append(host); root = createRoot(host);
});
afterEach(async () => { await act(async () => root.unmount()); host.remove(); });

const stored = (overrides: Partial<StoredPackage> = {}): StoredPackage => ({
  package_id: "p1", package_version: 2, status: "ready", recommendation: "recommend_release_review",
  assembled_at: "2026-01-02T12:00:00Z", current: true,
  content: { record_version: 7, policy_version: "v1", outcome: "eligible_for_release_review",
    reason_codes: [], simulation: true, gaps: [],
    sections: { risk: [{ check: "fraud_risk", status: "pass", reference: null }], evidence: [] } },
  ...overrides,
});
const buttons = () => [...host.querySelectorAll("button")];
const named = (text: string) => buttons().find((button) => button.textContent === text)!;
const render = async () => act(async () => root.render(<EvidencePackagePanel session={session} caseId="c1" />));

it("shows the recommendation as advice and submits the examiner's decision bound to the package", async () => {
  mock.request.mockResolvedValueOnce(stored()).mockResolvedValueOnce({});
  await render();
  expect(mock.request).toHaveBeenCalledWith(session, "/api/cases/c1/evidence-package");
  expect(host.textContent).toContain("Recommends release review");
  expect(host.textContent).toContain("never releases a hold");
  await act(async () => named("Request simulated hold release").click());
  const [, path, body] = mock.request.mock.calls[1];
  expect(path).toBe("/api/cases/c1/package-decisions");
  expect(body).toMatchObject({ package_id: "p1", expected_record_version: 7, action: "release_hold_simulated" });
  expect(host.querySelector("[role=status]")?.textContent).toContain("awaiting acknowledgment");
});

it("reuses the request id when a failed decision is retried", async () => {
  mock.request.mockResolvedValueOnce(stored()).mockRejectedValueOnce(new Error("lost"))
    .mockResolvedValueOnce({});
  await render();
  await act(async () => named("Retain hold for review").click());
  expect(host.querySelector("[role=alert]")?.textContent).toContain("lost");
  await act(async () => named("Retain hold for review").click());
  expect(mock.request.mock.calls[1][2].request_id).toBe(mock.request.mock.calls[2][2].request_id);
});

it.each([
  ["recommends keeping the hold", { recommendation: "recommend_retain_hold" as const }],
  ["is incomplete", { status: "incomplete" as const }],
])("does not offer release when the package %s", async (_label, change) => {
  mock.request.mockResolvedValueOnce(stored(change));
  await render();
  expect(named("Request simulated hold release").disabled).toBe(true);
  expect(named("Retain hold for review").disabled).toBe(false);
});

it("blocks every decision on a stale package", async () => {
  mock.request.mockResolvedValueOnce(stored({ current: false }));
  await render();
  expect(host.textContent).toContain("out of date");
  expect(named("Request simulated hold release").disabled).toBe(true);
  expect(named("Retain hold for review").disabled).toBe(true);
});

it("explains a missing package and surfaces other failures instead of an empty panel", async () => {
  mock.request.mockRejectedValueOnce(new Error("No evidence package is available for this claim."));
  await render();
  expect(host.textContent).toContain("No evidence package yet");
  mock.request.mockRejectedValueOnce(new Error("The workbench's Azure dependency is unavailable. Try again."));
  await act(async () => root.render(<EvidencePackagePanel session={{} as Session} caseId="c1" />));
  expect(host.querySelector("[role=alert]")?.textContent).toContain("unavailable");
});
