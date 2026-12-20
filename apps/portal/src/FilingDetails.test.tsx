// @vitest-environment jsdom
import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

const mocks = vi.hoisted(() => ({ claim: vi.fn(), create: vi.fn() }));
vi.mock("./api", async (original) => ({
  ...await original<typeof import("./api")>(),
  getSubmittedClaim: mocks.claim,
}));
vi.mock("./verificationApi", () => ({ createVerificationApi: mocks.create }));
import { FilingDetails } from "./FilingDetails";

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

const claim = (state: string) => ({
  case_id: "case-1", claim_reference: "FW-2026-7A3D9F2B", tax_year: 2025, state,
  submitted_at: "2026-01-01T12:00:00Z", updated_at: "2026-01-01T12:00:00Z", record_version: 1,
  delivery: "pending", next_step: "Next.", requested_refund_cents: 100, documents: [],
});
let container: HTMLDivElement;
let root: Root;

async function mount(state: string) {
  mocks.claim.mockResolvedValue(claim(state));
  await act(async () => { root.render(<FilingDetails caseId="case-1" onBack={() => undefined} />); });
}

beforeEach(() => {
  mocks.create.mockReset();
  mocks.create.mockReturnValue({
    getStatus: vi.fn().mockResolvedValue({
      consent_recorded: false, liveness: "unavailable", challenge: "not_issued",
      attempts_remaining: null, assisted_requested: false,
    }),
  });
  container = document.createElement("div");
  document.body.append(container);
  root = createRoot(container);
});
afterEach(async () => { await act(async () => root.unmount()); container.remove(); });

it.each(["Submitted", "Assessing", "AwaitingTaxpayer", "NeedsExaminerReview", "Held"])("offers verification for a %s filing", async (state) => {
  await mount(state);
  expect(container.textContent).toContain("Verify your identity");
  expect(mocks.create).toHaveBeenCalledWith("case-1");
});

it.each(["HoldReleased"])("does not offer verification for a %s filing", async (state) => {
  await mount(state);
  expect(container.textContent).not.toContain("Verify your identity");
});
