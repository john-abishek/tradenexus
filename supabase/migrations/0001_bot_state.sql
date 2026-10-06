-- State and journal for the TradeNexus bot. The bot writes with the service
-- role key, so row level security is on with no public policies.

create table if not exists public.bot_state (
  id text primary key,
  state jsonb not null,
  updated_at timestamptz not null default now()
);

create table if not exists public.bot_journal (
  id bigint generated always as identity primary key,
  at timestamptz not null default now(),
  kind text not null,
  payload jsonb not null
);

create index if not exists bot_journal_kind_at on public.bot_journal (kind, at desc);

alter table public.bot_state enable row level security;
alter table public.bot_journal enable row level security;
