-- Apply on PostgreSQL 16 (port 5434, database chgk) as chgk_owner after ../chgk_results/schema.sql:
--   PGPASSWORD='...' psql -h 127.0.0.1 -p 5434 -U chgk_owner -d chgk -f schema.sql

create schema if not exists chgk;

create table if not exists chgk.bot_users (
    telegram_user_id bigint primary key,
    chat_id bigint,
    username text,
    team_id integer not null,
    team_name text,
    updated_at timestamptz not null default now()
);

create index if not exists idx_tournaments_with_teams_team_played
    on chgk.tournaments_with_teams (team_id, team_played_date desc, tournament_id desc);
