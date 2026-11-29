"""Gateway tables for API keys and run records.

RECONCILE with integration_guide.md if that document already defines these tables.
"""

from __future__ import annotations

POSTGRES_GATEWAY_DDL = """
create table if not exists api_keys (
  key_id text primary key,
  key_hash text not null unique,
  key_prefix text not null,
  client_id text not null,
  created_at text not null,
  revoked_at text
);

create table if not exists runs (
  run_id text primary key,
  client_id text not null,
  client_ref text,
  task_type text not null,
  input_json jsonb not null,
  status text not null check (status in ('queued', 'running', 'succeeded', 'failed', 'not_executed')),
  result_json jsonb,
  episode_id text,
  error_message text,
  events_json jsonb not null,
  created_at text not null,
  updated_at text not null
);
""".strip() + "\n"

SQLITE_GATEWAY_DDL = """
create table if not exists api_keys (
  key_id text primary key,
  key_hash text not null unique,
  key_prefix text not null,
  client_id text not null,
  created_at text not null,
  revoked_at text
);

create table if not exists runs (
  run_id text primary key,
  client_id text not null,
  client_ref text,
  task_type text not null,
  input_json text not null,
  status text not null check (status in ('queued', 'running', 'succeeded', 'failed', 'not_executed')),
  result_json text,
  episode_id text,
  error_message text,
  events_json text not null,
  created_at text not null,
  updated_at text not null
);
"""
