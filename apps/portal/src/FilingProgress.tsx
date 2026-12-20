import type { TaxpayerCase } from "./api";

type State = TaxpayerCase["state"];
const statuses: Record<State, { label: string; step: number; attention?: boolean }> = {
  Submitted: { label: "Submitted", step: 0 },
  Assessing: { label: "Under review", step: 1 },
  AwaitingTaxpayer: { label: "Action needed", step: 1, attention: true },
  NeedsExaminerReview: { label: "Examiner review", step: 1 },
  DecisionRecorded: { label: "Decision recorded", step: 2 },
  ExecutionPending: { label: "Processing", step: 3 },
  HoldReleased: { label: "Hold released", step: 3 },
  Held: { label: "On hold", step: 2, attention: true },
};

export function FilingStatus({ state }: { state: State }) {
  const status = statuses[state];
  return <span className={`case-state${status.attention ? " status-attention" : ""}`}>
    {status.label}
  </span>;
}

export function FilingProgress({ state }: { state: State }) {
  const status = statuses[state];
  const stages = ["Submitted", "Under review", "Decision", state === "HoldReleased" ? "Hold released" : "Processing"];
  return <div className="filing-progress">
    <p className="progress-caption">Your filing progress</p>
    <ol className="progress-stages" aria-label="Filing progress">
      {stages.map((label, index) => {
        const complete = index < status.step || state === "HoldReleased";
        const current = index === status.step;
        return <li key={index} aria-current={current ? "step" : undefined}
          className={`${complete ? "is-complete" : ""}${current ? " is-current" : ""}${current && status.attention ? " needs-attention" : ""}`}>
          <span className="stage-marker" aria-hidden="true">{complete ? "\u2713" : index + 1}</span>
          <span>{label}<span className="sr-only">
            {current ? `: current stage, ${status.label}` : complete ? ": completed" : ": not reached"}
          </span></span>
        </li>;
      })}
    </ol>
  </div>;
}

export function FilingNextStep({ item }: { item: TaxpayerCase }) {
  return <div className="case-next">
    {item.delivery === "expired" && <p className="configuration">
      Status update delayed. The assessment response window expired; support follow-up is needed.
      The tracker shows the last confirmed stage.
    </p>}
    <p>{item.next_step}</p>
  </div>;
}
