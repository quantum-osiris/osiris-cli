-- =============================================================================
-- PROPOSAL. NOT APPLIED and NOT EXECUTED anywhere (no PostgreSQL was available to test it).
-- Intended target: Neon project quantum-agent-lab-dev, branch development, database research_workbench.
-- Applying it is an operator step.
--
-- Everything in schema `peaked` is private and holds candidate answers. The only thing meant for
-- quantumosiris.com is the view peaked_public.benchmark_summaries: approved runs only, with no bitstring,
-- probability or receipt hash. Give the site's role USAGE on peaked_public and SELECT on that view, nothing else.
-- =============================================================================

begin;

create schema peaked;
create schema peaked_public;
revoke all on schema peaked, peaked_public from public;

create table peaked.circuit_instances (
  qasm_sha256       text primary key check (qasm_sha256 ~ '^[0-9a-f]{64}$'),  -- of the file's original bytes
  portal_problem_id text not null,
  qubit_count       integer check (qubit_count > 0),                          -- null: the file did not parse
  parser            text not null,
  parser_version    text not null,
  bit_order         text not null check (bit_order = 'q0_first'),             -- character k is qubit k
  created_at        timestamptz not null default now()
);

create table peaked.solver_runs (
  receipt_sha256       text primary key check (receipt_sha256 ~ '^[0-9a-f]{64}$'),
  qasm_sha256          text not null references peaked.circuit_instances,
  core_sha256          text not null check (core_sha256 ~ '^[0-9a-f]{64}$'),   -- equal for reruns that reproduce
  solver_commit        text,
  solver_dirty         boolean,                                               -- true: the commit alone is not enough
  solver_source_sha256 text not null,
  proposed_by          text not null,
  config               jsonb not null,
  backend              text not null,
  backend_version      text not null,
  seed                 bigint,                                                -- null: no sampling method ran
  shots                integer,
  limits               jsonb not null,
  runtime_s            double precision not null,
  status               text not null check (status in ('SUCCEEDED', 'STOPPED_BUDGET', 'UNSUPPORTED', 'FAILED')),
  status_reason        text,
  execution_class      text not null check (execution_class in
                         ('EDGE_MOBILE', 'CLASSICAL_SIMULATOR', 'HARDWARE_EMULATOR', 'PHYSICAL_QPU')),
  finished_at          timestamptz not null,
  publish_approved_by  text,
  publish_approved_at  timestamptz,
  check ((publish_approved_by is null) = (publish_approved_at is null))
);

create table peaked.peak_candidates (
  id                  bigint generated always as identity primary key,
  receipt_sha256      text not null unique references peaked.solver_runs,
  bitstring           text check (bitstring ~ '^[01]+$'),
  value               double precision check (value between 0 and 1),
  value_kind          text check (value_kind in ('exact_probability', 'sample_frequency')),
  result_kind         text not null check (result_kind in ('exact', 'approximate', 'unresolved')),
  verification_method text,
  verification_level  text not null check (verification_level in
                        ('GLOBAL_PEAK_VERIFIED', 'CANDIDATE_CHECKED', 'CANDIDATE_REFUTED', 'NOT_RUN')),
  check ((bitstring is null) = (result_kind = 'unresolved')),
  check ((value is null) = (value_kind is null))
);

-- Written only by the operator, after submitting by hand. The runner never produces this row.
create table peaked.submission_receipts (
  id                  bigint generated always as identity primary key,
  candidate_id        bigint not null references peaked.peak_candidates,
  approved_by         text not null,
  approved_at         timestamptz not null,
  submitted_bitstring text not null check (submitted_bitstring ~ '^[01]+$'),
  submitted_bit_order text not null check (submitted_bit_order in ('q0_first', 'qiskit')),
  submitted_at        timestamptz not null,
  portal_verdict      text,
  check (submitted_at >= approved_at)
);

create view peaked_public.benchmark_summaries with (security_barrier) as
  select c.portal_problem_id, c.qubit_count, c.qasm_sha256, r.status, p.result_kind, p.verification_level,
         r.execution_class, r.runtime_s, r.solver_commit, r.publish_approved_at
  from peaked.solver_runs r
  join peaked.circuit_instances c using (qasm_sha256)
  join peaked.peak_candidates p using (receipt_sha256)
  where r.publish_approved_at is not null;

commit;
