-- Tables for bet_alert.py and auto_add_players.py.

create table if not exists bet_alerts (
    id uuid primary key default gen_random_uuid(),
    match_id uuid not null references matches(id) on delete cascade,
    team_id uuid references teams(id),            -- null for a whole-match "check by hand" message
    seq int not null,                             -- 0, 1, 2 ... per match and team
    stage text not null check (stage in ('bet', 'late', 'cancel', 'stake', 'line', 'check')),
    odds_used numeric,
    predicted_prob numeric,
    stake numeric,
    telegram_message_id bigint,
    sent_at timestamptz not null default now(),
    unique nulls not distinct (match_id, team_id, seq)
);
alter table bet_alerts enable row level security;

create table if not exists player_auto_resolutions (
    id uuid primary key default gen_random_uuid(),
    player_id uuid not null references players(id) on delete cascade,
    team_id uuid not null references teams(id),
    season int not null,
    outcome text not null check (outcome in ('added', 'manual', 'held_window', 'held_cap', 'error')),
    method text,
    rating_l numeric,
    rating_a numeric,
    age int,
    position text,
    birth_date date,
    searched boolean not null default false,
    input_tokens int,
    output_tokens int,
    web_searches int,
    sources jsonb,
    notes text,
    created_at timestamptz not null default clock_timestamp()
);
alter table player_auto_resolutions enable row level security;
