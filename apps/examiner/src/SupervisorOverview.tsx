export interface SupervisorSummary {
  scope: "project_synthetic_projection";
  observed_at: string;
  oldest_projection_update: string | null;
  case_count: number;
  states: Record<string, number>;
  exceptions: Record<string, number>;
  metrics: Record<string, "unavailable">;
  business_acknowledgment: "not_inferred";
}

export function SupervisorOverview({ summary }: { summary: SupervisorSummary }) {
  return <section className="panel" aria-label="Supervisor overview">
    <h2>Project queue and outcome oversight</h2>
    <p>{summary.case_count} synthetic case projections. Observed {new Date(summary.observed_at).toLocaleString()}.
      This is a derived Azure view, not live ledger verification or proof of business completion.</p>
    <h3>Queue states</h3>
    <dl className="supervisor-measures">{Object.entries(summary.states).map(([state, count]) =>
      <div key={state}><dt>{state}</dt><dd>{count}</dd></div>)}</dl>
    <h3>Tracked workflow exceptions</h3>
    <dl className="supervisor-measures">{Object.entries(summary.exceptions).map(([kind, count]) =>
      <div key={kind}><dt>{kind.replaceAll("_", " ")}</dt><dd>{count}</dd></div>)}</dl>
    <p>Counts track existing workflow queues and deadlines. No individual case evidence,
      reassignment, decision override or policy approval is enabled.</p>
    <h3>Evaluation and governance measures</h3>
    <dl className="supervisor-measures">{Object.keys(summary.metrics).map((metric) =>
      <div key={metric}><dt>{metric.replaceAll("_", " ")}</dt><dd>Unavailable: no admitted measured data.</dd></div>)}</dl>
    <p>Appeals and reversals are not implemented. Human owners must approve versioned
      policy/model changes through the controlled release process.</p>
  </section>;
}
