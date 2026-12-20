// @vitest-environment jsdom
import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import type { Session } from "./auth";

const mock = vi.hoisted(() => ({ request: vi.fn() }));
vi.mock("./api", () => ({ request: mock.request }));
import { HelpInquiriesPanel } from "./HelpInquiries";

let host: HTMLDivElement, root: Root;
const session = {} as Session;
beforeEach(() => {
  Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true });
  vi.clearAllMocks();
  host = document.createElement("div"); document.body.append(host); root = createRoot(host);
});
afterEach(async () => { await act(async () => root.unmount()); host.remove(); });

it("lists the topic and claim only, and opens the claim", async () => {
  mock.request.mockResolvedValue([{ inquiry_id: "i1", case_id: "c1", claim_reference: "FW-2026-AAAA0001",
    category: "verification_help", status: "open", created_at: "2026-01-02T12:00:00Z" }]);
  const open = vi.fn();
  await act(async () => root.render(<HelpInquiriesPanel session={session} onOpen={open} />));
  expect(mock.request).toHaveBeenCalledWith(session, "/api/help-inquiries");
  expect(host.textContent).toContain("FW-2026-AAAA0001: Verification help");
  await act(async () => host.querySelector("button")!.click());
  expect(open).toHaveBeenCalledWith("c1");
});

it("shows an empty state and surfaces a failure instead of an empty list", async () => {
  mock.request.mockResolvedValueOnce([]);
  await act(async () => root.render(<HelpInquiriesPanel session={session} onOpen={vi.fn()} />));
  expect(host.textContent).toContain("No help inquiries for your claims.");
  mock.request.mockRejectedValueOnce(new Error("Help inquiries are awaiting service configuration."));
  await act(async () => root.render(<HelpInquiriesPanel session={{} as Session} onOpen={vi.fn()} />));
  expect(host.querySelector("[role=alert]")?.textContent).toContain("awaiting service configuration");
  expect(host.textContent).not.toContain("No help inquiries");
});
