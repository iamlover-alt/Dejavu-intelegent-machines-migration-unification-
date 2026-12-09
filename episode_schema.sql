-- Canonical episodes table.
-- Table of record for the episode contract: docs/architecture/episode-schema.md
-- Payload of record: episode_example.json
--
-- Postgres dialect. apply_episode_schema translates jsonb to text and
-- double precision to real when the target is SQLite.
--
-- Forward-only and idempotent.
-- A fresh database gets every column from the CREATE.
-- A database that already ran migrations/001_episodes.sql gets score_version
-- and created_at from the ALTERs, then the indexes.
-- Running this script again is a no-op.
--
-- score_version defaults to stub-v0 so a row that gained the column through
-- ADD COLUMN stays labeled as the first-slice scorer. New writes store the
-- scorer version (heuristic-v0 for the default writer).
-- created_at defaults to '' for the same backfill. New writes store UTC
-- YYYY-MM-DDTHH:MM:SS.ffffffZ.

create table if not exists episodes (
  run_id         text primary key,
  source         text not null check (source in ('dev_guild', 'trading', 'app')),
  inputs         jsonb not null,
  plan           jsonb not null,
  tool_calls     jsonb not null,
  model_choices  jsonb not null,
  outputs        jsonb not null,
  cost           jsonb not null,
  latency_ms     integer not null,
  outcome        text not null check (outcome in ('success', 'error', 'not_executed')),
  quality_score  double precision not null,
  trace          jsonb not null,
  score_version  text not null default 'stub-v0',
  created_at     text not null default ''
);

alter table episodes add column if not exists score_version text not null default 'stub-v0';

alter table episodes add column if not exists created_at text not null default '';

create index if not exists episodes_source_quality_score_idx
  on episodes (source, quality_score);

create index if not exists episodes_source_created_at_idx
  on episodes (source, created_at);

create index if not exists episodes_created_at_run_id_idx
  on episodes (created_at, run_id);
