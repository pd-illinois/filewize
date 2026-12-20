-- Low-risk test-policy releases are approved by the deterministic backend policy, not a person,
-- so their audit rows need an actor kind that cannot be mistaken for an examiner.
ALTER TABLE case_events DROP CONSTRAINT case_events_actor_kind_check;
ALTER TABLE case_events ADD CONSTRAINT case_events_actor_kind_check CHECK (actor_kind IN
    ('taxpayer','workflow_transport','examiner_gateway','agent_workload','examiner','policy_system'));
