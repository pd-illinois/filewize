-- Examiner-initiated actions (for example ID-document extraction) need their own actor kind
-- so audit rows are not misattributed to a taxpayer or the workflow transport.
ALTER TABLE case_events DROP CONSTRAINT case_events_actor_kind_check;
ALTER TABLE case_events ADD CONSTRAINT case_events_actor_kind_check CHECK (actor_kind IN
    ('taxpayer','workflow_transport','examiner_gateway','agent_workload','examiner'));
