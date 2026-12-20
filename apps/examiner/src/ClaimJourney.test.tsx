// @vitest-environment jsdom
import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import type { Session } from "./auth";

const mock = vi.hoisted(() => ({ request: vi.fn() }));
vi.mock("./api", () => ({ request: mock.request }));
import { ClaimJourneyPanel, formatDuration, type ClaimJourneyView } from "./ClaimJourney";

let host: HTMLDivElement, root: Root;
const session = {} as Session;
beforeEach(() => {
  Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true });
  vi.clearAllMocks();
  host = document.createElement("div"); document.body.append(host); root = createRoot(host);
});
afterEach(async () => { await act(async () => root.unmount()); host.remove(); });

const listItem = { claim_reference: "FW-2026-AAAA0001", filed_by: "John Watson", filed_at: "2026-12-18T13:02:11Z",
  current_stage: "Awaiting examiner review", stage_status: "waiting", finished: false, total_seconds: 600 };
const view = (override: Partial<ClaimJourneyView> = {}): ClaimJourneyView => ({
  claim_reference: "FW-2026-AAAA0001", filed_by: "John Watson", filed_at: "2026-12-18T13:02:11Z",
  as_of: "2026-12-18T13:12:11Z", finished: false, finish_basis: null, finished_at: null, total_seconds: 600,
  phases: { automated_seconds: 100, examiner_wait_seconds: 500, execution_seconds: null },
  rows: [
    { seq: 1, at: "2026-12-18T13:02:11Z", stage: "Filed from Portal", status: "completed", service: "Portal (Container App)",
      source: "recorded", step_seconds: null, since_filing_seconds: 0 },
    { seq: 2, at: null, stage: "Workflow picked up command", status: "completed", service: "Function App",
      source: "inferred", step_seconds: null, since_filing_seconds: null },
    { seq: 3, at: null, stage: "Examiner decision", status: "not_yet", service: "Examiner Workbench",
      source: null, step_seconds: null, since_filing_seconds: null },
  ],
  ...override,
});

it("formats durations compactly and shows a dash when there is none", () => {
  expect([null, 0, 59.6, 61, 3725, 90000].map(formatDuration)).toEqual(["\u2014", "0s", "1m 0s", "1m 1s", "1h 2m", "1d 1h"]);
});

it("shows an open claim as in progress with elapsed time, and marks inferred and unreached stages", async () => {
  mock.request.mockImplementation(async (_s: Session, path: string) => path === "/api/journey" ? [listItem] : view());
  await act(async () => root.render(<ClaimJourneyPanel session={session} />));
  expect(mock.request).toHaveBeenCalledWith(session, "/api/journey/FW-2026-AAAA0001");
  const banner = host.querySelector(".journey-total")!.textContent!;
  expect(banner).toContain("In progress");
  expect(banner).toContain("Elapsed so far 10m 0s");
  expect(banner).toContain("Examiner wait 8m 20s");
  expect(host.textContent).toContain("Workflow picked up command (inferred)");
  expect(host.querySelectorAll("tbody tr")).toHaveLength(3);
  expect(host.querySelector("tbody tr:last-child")!.textContent).toContain("Not yet");
});

it("shows the total time and finish basis for a finished claim", async () => {
  const done = view({ finished: true, finish_basis: "hold_released", finished_at: "2026-12-18T13:10:01Z", total_seconds: 470 });
  mock.request.mockImplementation(async (_s: Session, path: string) => path === "/api/journey" ? [{ ...listItem, finished: true }] : done);
  await act(async () => root.render(<ClaimJourneyPanel session={session} />));
  const banner = host.querySelector(".journey-total")!.textContent!;
  expect(banner).toContain("Finished");
  expect(banner).toContain("Total time 7m 50s");
  expect(banner).toContain("Hold released (simulator receipt)");
});

it("shows an empty state and surfaces a failure instead of an empty journey", async () => {
  mock.request.mockResolvedValueOnce([]);
  await act(async () => root.render(<ClaimJourneyPanel session={session} />));
  expect(host.textContent).toContain("No claims are assigned to you.");
  mock.request.mockRejectedValueOnce(new Error("This claim is unavailable or is not assigned to your account."));
  await act(async () => root.render(<ClaimJourneyPanel session={{} as Session} />));
  expect(host.querySelector("[role=alert]")?.textContent).toContain("not assigned to your account");
  expect(host.querySelector("table")).toBeNull();
});
