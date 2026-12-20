ALTER TABLE case_events DROP CONSTRAINT case_events_actor_kind_check;
ALTER TABLE case_events ADD CONSTRAINT case_events_actor_kind_check CHECK (actor_kind IN
    ('taxpayer','workflow_transport','examiner_gateway','agent_workload'));
ALTER TABLE case_events ADD COLUMN execution jsonb;
ALTER TABLE case_events ADD CONSTRAINT case_events_execution_actor_check CHECK
    (execution IS NULL OR actor_kind = 'agent_workload');
