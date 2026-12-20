import { renderToStaticMarkup } from "react-dom/server";
import { expect, it } from "vitest";
import { SupervisorOverview, type SupervisorSummary } from "./SupervisorOverview";

it("shows aggregate exceptions without fabricating quality metrics or decision powers", () => {
  const summary: SupervisorSummary = {
    scope: "project_synthetic_projection", observed_at: "2026-11-15T12:00:00Z",
    oldest_projection_update: null, case_count: 2,
    states: { Assessing: 1, Held: 1 },
    exceptions: { recovery_required: 1, awaiting_examiner: 0 },
    metrics: { fraud_losses: "unavailable", model_drift: "unavailable" },
    business_acknowledgment: "not_inferred",
  };
  const html = renderToStaticMarkup(<SupervisorOverview summary={summary} />);
  expect(html).toContain("2 synthetic case projections");
  expect(html).toContain("recovery required");
  expect(html).toContain("Unavailable: no admitted measured data");
  expect(html).toContain("No individual case evidence");
  expect(html).not.toContain("<button");
});
