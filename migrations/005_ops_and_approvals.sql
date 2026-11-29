-- Ops outbox and the gated-step approval queue.
-- RECONCILE with integration_guide.md if that document already defines these tables.

create table if not exists ops_events (
  id text primary key,
  type text not null,
  source text not null,
  time text not null,
  severity text not null,
  subject text not null,
  body_json text not null,
  status text not null check (status in ('pending', 'delivered', 'dead')),
  attempts integer not null,
  next_attempt_at text not null,
  last_error text,
  created_at text not null
);

create table if not exists approvals (
  id text primary key,
  kind text not null,
  requester text not null,
  run_id text,
  episode_id text,
  trace_id text,
  summary text not null,
  payload_json text not null,
  payload_digest text not null,
  status text not null check (status in ('pending', 'approved', 'rejected', 'expired', 'executed')),
  created_at text not null,
  expires_at text not null,
  decided_at text,
  client_id text not null
);

create table if not exists approval_audit (
  id text primary key,
  approval_id text not null,
  actor text not null,
  client_id text not null,
  device_id text,
  at text not null,
  decision text not null,
  reason text,
  digest text not null
);
