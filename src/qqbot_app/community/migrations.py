"""Versioned, transactional SQLite migrations for community-owned tables."""

from __future__ import annotations

from dataclasses import dataclass
from time import time

import aiosqlite

from ..plugin import db


@dataclass(frozen=True)
class Migration:
    version: int
    name: str
    statements: tuple[str, ...]


MIGRATION_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS community_schema_migrations (
    version INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    applied_at REAL NOT NULL
)
"""


CORE_STATEMENTS = (
    """
    CREATE TABLE IF NOT EXISTS community_audit_log (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        group_id INTEGER NOT NULL,
        actor_user_id INTEGER NOT NULL DEFAULT 0,
        action TEXT NOT NULL,
        object_type TEXT NOT NULL DEFAULT '',
        object_id TEXT NOT NULL DEFAULT '',
        success INTEGER NOT NULL DEFAULT 1,
        details_json TEXT NOT NULL DEFAULT '{}',
        created_at REAL NOT NULL
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_community_audit_group_time
    ON community_audit_log(group_id, created_at)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_community_audit_object
    ON community_audit_log(object_type, object_id)
    """,
    """
    CREATE TABLE IF NOT EXISTS community_user_privacy (
        group_id INTEGER NOT NULL,
        user_id INTEGER NOT NULL,
        include_in_reports INTEGER NOT NULL DEFAULT 1,
        allow_public_quotes INTEGER NOT NULL DEFAULT 1,
        allow_highlights INTEGER NOT NULL DEFAULT 1,
        allow_public_stats INTEGER NOT NULL DEFAULT 1,
        allow_proactive_interaction INTEGER NOT NULL DEFAULT 1,
        allow_profile_card INTEGER NOT NULL DEFAULT 1,
        updated_at REAL NOT NULL,
        PRIMARY KEY (group_id, user_id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS community_jobs (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        group_id INTEGER NOT NULL,
        job_type TEXT NOT NULL,
        dedupe_key TEXT NOT NULL UNIQUE,
        payload_json TEXT NOT NULL DEFAULT '{}',
        run_at REAL NOT NULL,
        status TEXT NOT NULL DEFAULT 'pending'
            CHECK(status IN ('pending', 'running', 'done', 'cancelled', 'failed')),
        attempt_count INTEGER NOT NULL DEFAULT 0,
        max_attempts INTEGER NOT NULL DEFAULT 5,
        lease_owner TEXT NOT NULL DEFAULT '',
        lease_until REAL,
        last_error TEXT NOT NULL DEFAULT '',
        created_at REAL NOT NULL,
        updated_at REAL NOT NULL,
        completed_at REAL
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_community_jobs_due
    ON community_jobs(status, run_at)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_community_jobs_group
    ON community_jobs(group_id, created_at)
    """,
    """
    CREATE TABLE IF NOT EXISTS community_job_runs (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        job_id INTEGER NOT NULL,
        started_at REAL NOT NULL,
        finished_at REAL,
        success INTEGER,
        error_type TEXT NOT NULL DEFAULT '',
        FOREIGN KEY(job_id) REFERENCES community_jobs(id) ON DELETE CASCADE
    )
    """,
)


HIGHLIGHT_STATEMENTS = (
    """
    CREATE TABLE IF NOT EXISTS group_highlights (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        group_id INTEGER NOT NULL,
        source_message_id INTEGER NOT NULL DEFAULT 0,
        source_user_id INTEGER NOT NULL,
        source_nick_snapshot TEXT NOT NULL DEFAULT '',
        source_text_snapshot TEXT NOT NULL DEFAULT '',
        source_time REAL NOT NULL,
        media_kind TEXT NOT NULL DEFAULT 'none',
        media_ref TEXT NOT NULL DEFAULT '',
        media_summary TEXT NOT NULL DEFAULT '',
        category TEXT NOT NULL DEFAULT 'other',
        title TEXT NOT NULL DEFAULT '',
        nominator_user_id INTEGER NOT NULL,
        status TEXT NOT NULL DEFAULT 'pending'
            CHECK(status IN ('pending', 'published', 'rejected', 'removed')),
        vote_count INTEGER NOT NULL DEFAULT 0,
        synced_essence INTEGER NOT NULL DEFAULT 0,
        created_at REAL NOT NULL,
        published_at REAL,
        deleted_at REAL,
        delete_reason TEXT NOT NULL DEFAULT ''
    )
    """,
    """
    CREATE UNIQUE INDEX IF NOT EXISTS idx_highlight_source_unique
    ON group_highlights(group_id, source_message_id)
    WHERE source_message_id > 0
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_highlight_group_status_time
    ON group_highlights(group_id, status, created_at)
    """,
    """
    CREATE TABLE IF NOT EXISTS highlight_votes (
        highlight_id INTEGER NOT NULL,
        voter_user_id INTEGER NOT NULL,
        vote INTEGER NOT NULL DEFAULT 1 CHECK(vote = 1),
        created_at REAL NOT NULL,
        updated_at REAL NOT NULL,
        PRIMARY KEY(highlight_id, voter_user_id),
        FOREIGN KEY(highlight_id) REFERENCES group_highlights(id) ON DELETE CASCADE
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS highlight_removal_requests (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        highlight_id INTEGER NOT NULL,
        requester_user_id INTEGER NOT NULL,
        reason TEXT NOT NULL DEFAULT '',
        status TEXT NOT NULL DEFAULT 'pending'
            CHECK(status IN ('pending', 'approved', 'rejected')),
        reviewer_user_id INTEGER NOT NULL DEFAULT 0,
        created_at REAL NOT NULL,
        resolved_at REAL,
        FOREIGN KEY(highlight_id) REFERENCES group_highlights(id)
    )
    """,
)


REPORT_STATEMENTS = (
    """
    CREATE TABLE IF NOT EXISTS report_message_buffer (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        group_id INTEGER NOT NULL,
        message_id INTEGER NOT NULL DEFAULT 0,
        user_id INTEGER NOT NULL,
        nick_snapshot TEXT NOT NULL DEFAULT '',
        content TEXT NOT NULL DEFAULT '',
        content_hash TEXT NOT NULL,
        message_kind TEXT NOT NULL DEFAULT 'text',
        reply_to_message_id INTEGER NOT NULL DEFAULT 0,
        is_command INTEGER NOT NULL DEFAULT 0,
        is_bot INTEGER NOT NULL DEFAULT 0,
        is_moderated INTEGER NOT NULL DEFAULT 0,
        eligible_for_quote INTEGER NOT NULL DEFAULT 1,
        created_at REAL NOT NULL
    )
    """,
    """
    CREATE UNIQUE INDEX IF NOT EXISTS idx_report_message_unique
    ON report_message_buffer(group_id, message_id)
    WHERE message_id > 0
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_report_message_period
    ON report_message_buffer(group_id, created_at)
    """,
    """
    CREATE TABLE IF NOT EXISTS report_daily_metrics (
        group_id INTEGER NOT NULL,
        local_date TEXT NOT NULL,
        message_count INTEGER NOT NULL DEFAULT 0,
        participant_count INTEGER NOT NULL DEFAULT 0,
        command_count INTEGER NOT NULL DEFAULT 0,
        moderated_count INTEGER NOT NULL DEFAULT 0,
        peak_hour INTEGER,
        metrics_json TEXT NOT NULL DEFAULT '{}',
        updated_at REAL NOT NULL,
        PRIMARY KEY(group_id, local_date)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS report_daily_participants (
        group_id INTEGER NOT NULL,
        local_date TEXT NOT NULL,
        user_id INTEGER NOT NULL,
        PRIMARY KEY(group_id, local_date, user_id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS report_ingested_messages (
        group_id INTEGER NOT NULL,
        message_id INTEGER NOT NULL,
        local_date TEXT NOT NULL,
        created_at REAL NOT NULL,
        PRIMARY KEY(group_id, message_id)
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_report_ingested_created
    ON report_ingested_messages(created_at)
    """,
    """
    CREATE TABLE IF NOT EXISTS group_reports (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        group_id INTEGER NOT NULL,
        report_type TEXT NOT NULL CHECK(report_type IN ('daily', 'weekly')),
        period_start REAL NOT NULL,
        period_end REAL NOT NULL,
        status TEXT NOT NULL DEFAULT 'draft'
            CHECK(status IN ('draft', 'ready', 'published', 'rejected', 'failed')),
        facts_json TEXT NOT NULL,
        content_text TEXT NOT NULL DEFAULT '',
        image_path TEXT NOT NULL DEFAULT '',
        ai_model TEXT NOT NULL DEFAULT '',
        ai_calls INTEGER NOT NULL DEFAULT 0,
        created_at REAL NOT NULL,
        previewed_at REAL,
        published_at REAL,
        publish_message_id INTEGER NOT NULL DEFAULT 0,
        UNIQUE(group_id, report_type, period_start, period_end)
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_group_reports_group_status
    ON group_reports(group_id, status, created_at)
    """,
    """
    CREATE TABLE IF NOT EXISTS report_ai_usage (
        group_id INTEGER NOT NULL,
        local_date TEXT NOT NULL,
        call_count INTEGER NOT NULL DEFAULT 0,
        updated_at REAL NOT NULL,
        PRIMARY KEY(group_id, local_date)
    )
    """,
)


EVENT_STATEMENTS = (
    """
    CREATE TABLE IF NOT EXISTS community_events (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        group_id INTEGER NOT NULL,
        creator_user_id INTEGER NOT NULL,
        event_type TEXT NOT NULL DEFAULT 'generic',
        title TEXT NOT NULL,
        description TEXT NOT NULL DEFAULT '',
        timezone TEXT NOT NULL,
        start_at REAL NOT NULL,
        registration_deadline REAL,
        end_at REAL,
        capacity INTEGER,
        status TEXT NOT NULL DEFAULT 'draft'
            CHECK(status IN ('draft', 'open', 'closed', 'running', 'completed', 'cancelled')),
        allow_waitlist INTEGER NOT NULL DEFAULT 1,
        allow_member_signup INTEGER NOT NULL DEFAULT 1,
        team_mode TEXT NOT NULL DEFAULT 'none'
            CHECK(team_mode IN ('none', 'manual', 'balanced')),
        team_config_json TEXT NOT NULL DEFAULT '{}',
        recurrence_rule TEXT NOT NULL DEFAULT '',
        parent_event_id INTEGER,
        card_message_id INTEGER NOT NULL DEFAULT 0,
        result_text TEXT NOT NULL DEFAULT '',
        mvp_user_id INTEGER NOT NULL DEFAULT 0,
        created_at REAL NOT NULL,
        updated_at REAL NOT NULL,
        opened_at REAL,
        cancelled_at REAL,
        completed_at REAL,
        FOREIGN KEY(parent_event_id) REFERENCES community_events(id)
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_events_group_start
    ON community_events(group_id, start_at)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_events_group_status
    ON community_events(group_id, status, start_at)
    """,
    """
    CREATE UNIQUE INDEX IF NOT EXISTS idx_events_recurrence_occurrence
    ON community_events(parent_event_id, start_at)
    WHERE parent_event_id IS NOT NULL
    """,
    """
    CREATE TABLE IF NOT EXISTS event_teams (
        event_id INTEGER NOT NULL,
        team_key TEXT NOT NULL,
        display_name TEXT NOT NULL,
        capacity INTEGER,
        sort_order INTEGER NOT NULL DEFAULT 0,
        metadata_json TEXT NOT NULL DEFAULT '{}',
        PRIMARY KEY(event_id, team_key),
        FOREIGN KEY(event_id) REFERENCES community_events(id) ON DELETE CASCADE
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS event_participants (
        event_id INTEGER NOT NULL,
        user_id INTEGER NOT NULL,
        nick_snapshot TEXT NOT NULL DEFAULT '',
        signup_status TEXT NOT NULL DEFAULT 'registered'
            CHECK(signup_status IN ('registered', 'waitlisted', 'cancelled', 'leave')),
        preference TEXT NOT NULL DEFAULT '',
        team_key TEXT NOT NULL DEFAULT '',
        team_assignment_source TEXT NOT NULL DEFAULT '',
        role_preference TEXT NOT NULL DEFAULT '',
        note TEXT NOT NULL DEFAULT '',
        registered_by_user_id INTEGER NOT NULL,
        registered_at REAL NOT NULL,
        updated_at REAL NOT NULL,
        checked_in_at REAL,
        attendance_status TEXT NOT NULL DEFAULT 'unknown'
            CHECK(attendance_status IN ('unknown', 'present', 'late', 'excused', 'absent')),
        PRIMARY KEY(event_id, user_id),
        FOREIGN KEY(event_id) REFERENCES community_events(id) ON DELETE CASCADE
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_event_participants_status
    ON event_participants(event_id, signup_status, registered_at)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_event_participants_user
    ON event_participants(user_id, updated_at)
    """,
    """
    CREATE TABLE IF NOT EXISTS event_reminder_rules (
        event_id INTEGER NOT NULL,
        reminder_key TEXT NOT NULL,
        minutes_before INTEGER NOT NULL,
        mention_mode TEXT NOT NULL DEFAULT 'participants'
            CHECK(mention_mode IN ('none', 'participants')),
        enabled INTEGER NOT NULL DEFAULT 1,
        PRIMARY KEY(event_id, reminder_key),
        FOREIGN KEY(event_id) REFERENCES community_events(id) ON DELETE CASCADE
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS event_team_drafts (
        event_id INTEGER NOT NULL,
        user_id INTEGER NOT NULL,
        team_key TEXT NOT NULL,
        created_at REAL NOT NULL,
        PRIMARY KEY(event_id, user_id),
        FOREIGN KEY(event_id) REFERENCES community_events(id) ON DELETE CASCADE
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_event_team_drafts_team
    ON event_team_drafts(event_id, team_key)
    """,
    """
    CREATE TABLE IF NOT EXISTS report_publication_claims (
        report_id INTEGER PRIMARY KEY,
        group_id INTEGER NOT NULL,
        claimed_by_user_id INTEGER NOT NULL DEFAULT 0,
        claimed_at REAL NOT NULL,
        completed_at REAL,
        publish_message_id INTEGER NOT NULL DEFAULT 0,
        FOREIGN KEY(report_id) REFERENCES group_reports(id) ON DELETE CASCADE
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_report_publication_claims_group
    ON report_publication_claims(group_id, claimed_at)
    """,
)


ENGAGEMENT_STATEMENTS = (
    """
    CREATE TABLE IF NOT EXISTS community_domain_events (
        event_id TEXT PRIMARY KEY,
        event_type TEXT NOT NULL,
        group_id INTEGER NOT NULL,
        actor_user_id INTEGER NOT NULL DEFAULT 0,
        object_type TEXT NOT NULL DEFAULT '',
        object_id TEXT NOT NULL DEFAULT '',
        payload_json TEXT NOT NULL DEFAULT '{}',
        created_at REAL NOT NULL
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_domain_events_group_type_time
    ON community_domain_events(group_id, event_type, created_at)
    """,
    """
    CREATE TABLE IF NOT EXISTS community_domain_event_consumers (
        event_id TEXT NOT NULL,
        consumer TEXT NOT NULL,
        processed_at REAL NOT NULL,
        success INTEGER NOT NULL DEFAULT 1,
        error_type TEXT NOT NULL DEFAULT '',
        PRIMARY KEY(event_id, consumer),
        FOREIGN KEY(event_id) REFERENCES community_domain_events(event_id) ON DELETE CASCADE
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS polls (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        group_id INTEGER NOT NULL,
        creator_user_id INTEGER NOT NULL,
        title TEXT NOT NULL,
        description TEXT NOT NULL DEFAULT '',
        poll_type TEXT NOT NULL DEFAULT 'single'
            CHECK(poll_type IN ('single', 'yes_no', 'multiple', 'ranked')),
        anonymous_display INTEGER NOT NULL DEFAULT 1,
        status TEXT NOT NULL DEFAULT 'draft'
            CHECK(status IN ('draft', 'open', 'closed', 'cancelled')),
        min_voters INTEGER NOT NULL DEFAULT 1,
        pass_ratio REAL,
        closes_at REAL NOT NULL,
        result_json TEXT NOT NULL DEFAULT '{}',
        action_type TEXT NOT NULL DEFAULT '',
        action_payload_json TEXT NOT NULL DEFAULT '{}',
        created_at REAL NOT NULL,
        opened_at REAL,
        closed_at REAL
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_polls_group_status_close
    ON polls(group_id, status, closes_at)
    """,
    """
    CREATE TABLE IF NOT EXISTS poll_options (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        poll_id INTEGER NOT NULL,
        option_key TEXT NOT NULL,
        label TEXT NOT NULL,
        sort_order INTEGER NOT NULL DEFAULT 0,
        FOREIGN KEY(poll_id) REFERENCES polls(id) ON DELETE CASCADE,
        UNIQUE(poll_id, option_key)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS poll_votes (
        poll_id INTEGER NOT NULL,
        voter_user_id INTEGER NOT NULL,
        vote_json TEXT NOT NULL,
        created_at REAL NOT NULL,
        updated_at REAL NOT NULL,
        PRIMARY KEY(poll_id, voter_user_id),
        FOREIGN KEY(poll_id) REFERENCES polls(id) ON DELETE CASCADE
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS achievement_definitions (
        code TEXT PRIMARY KEY,
        name TEXT NOT NULL,
        description TEXT NOT NULL,
        icon TEXT NOT NULL DEFAULT '',
        category TEXT NOT NULL,
        threshold INTEGER NOT NULL DEFAULT 1,
        repeatable INTEGER NOT NULL DEFAULT 0,
        enabled INTEGER NOT NULL DEFAULT 1
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS user_achievement_progress (
        group_id INTEGER NOT NULL,
        user_id INTEGER NOT NULL,
        achievement_code TEXT NOT NULL,
        progress INTEGER NOT NULL DEFAULT 0,
        updated_at REAL NOT NULL,
        PRIMARY KEY(group_id, user_id, achievement_code),
        FOREIGN KEY(achievement_code) REFERENCES achievement_definitions(code)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS achievement_event_progress (
        event_id TEXT NOT NULL,
        group_id INTEGER NOT NULL,
        user_id INTEGER NOT NULL,
        achievement_code TEXT NOT NULL,
        amount INTEGER NOT NULL,
        created_at REAL NOT NULL,
        PRIMARY KEY(event_id, user_id, achievement_code),
        FOREIGN KEY(event_id) REFERENCES community_domain_events(event_id) ON DELETE CASCADE,
        FOREIGN KEY(achievement_code) REFERENCES achievement_definitions(code)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS user_achievements (
        group_id INTEGER NOT NULL,
        user_id INTEGER NOT NULL,
        achievement_code TEXT NOT NULL,
        season_id INTEGER NOT NULL DEFAULT 0,
        awarded_at REAL NOT NULL,
        source_event_id TEXT NOT NULL,
        PRIMARY KEY(group_id, user_id, achievement_code, season_id),
        FOREIGN KEY(achievement_code) REFERENCES achievement_definitions(code)
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_user_achievements_user_time
    ON user_achievements(group_id, user_id, awarded_at)
    """,
    """
    CREATE TABLE IF NOT EXISTS user_achievement_profiles (
        group_id INTEGER NOT NULL,
        user_id INTEGER NOT NULL,
        equipped_code TEXT NOT NULL DEFAULT '',
        updated_at REAL NOT NULL,
        PRIMARY KEY(group_id, user_id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS group_seasons (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        group_id INTEGER NOT NULL,
        season_no INTEGER NOT NULL,
        name TEXT NOT NULL,
        starts_at REAL NOT NULL,
        ends_at REAL NOT NULL,
        status TEXT NOT NULL CHECK(status IN ('planned', 'active', 'completed', 'cancelled')),
        story_state_json TEXT NOT NULL DEFAULT '{}',
        UNIQUE(group_id, season_no)
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_group_seasons_group_status
    ON group_seasons(group_id, status, starts_at)
    """,
    """
    CREATE TABLE IF NOT EXISTS group_pet_state (
        group_id INTEGER PRIMARY KEY,
        level INTEGER NOT NULL DEFAULT 1,
        xp INTEGER NOT NULL DEFAULT 0,
        mood TEXT NOT NULL DEFAULT 'normal',
        energy INTEGER NOT NULL DEFAULT 100,
        intimacy INTEGER NOT NULL DEFAULT 0,
        theme TEXT NOT NULL DEFAULT '',
        unlocked_json TEXT NOT NULL DEFAULT '[]',
        updated_at REAL NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS group_xp_ledger (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        group_id INTEGER NOT NULL,
        user_id INTEGER NOT NULL DEFAULT 0,
        source_type TEXT NOT NULL,
        source_id TEXT NOT NULL,
        amount INTEGER NOT NULL,
        local_date TEXT NOT NULL,
        created_at REAL NOT NULL,
        UNIQUE(group_id, source_type, source_id, user_id)
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_group_xp_user_date
    ON group_xp_ledger(group_id, user_id, local_date)
    """,
)

KNOWLEDGE_AND_CAPSULE_STATEMENTS = (
    """
    CREATE TABLE IF NOT EXISTS knowledge_items (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        group_id INTEGER NOT NULL,
        creator_user_id INTEGER NOT NULL,
        source_message_id INTEGER NOT NULL DEFAULT 0,
        item_type TEXT NOT NULL CHECK(item_type IN ('text', 'link', 'code', 'file', 'image', 'guide')),
        title TEXT NOT NULL,
        summary TEXT NOT NULL DEFAULT '',
        content TEXT NOT NULL DEFAULT '',
        source_url TEXT NOT NULL DEFAULT '',
        file_ref TEXT NOT NULL DEFAULT '',
        file_name TEXT NOT NULL DEFAULT '',
        mime_type TEXT NOT NULL DEFAULT '',
        file_size INTEGER NOT NULL DEFAULT 0,
        tags_json TEXT NOT NULL DEFAULT '[]',
        status TEXT NOT NULL DEFAULT 'active' CHECK(status IN ('active', 'removed')),
        created_at REAL NOT NULL,
        updated_at REAL NOT NULL
    )
    """,
    """
    CREATE UNIQUE INDEX IF NOT EXISTS idx_knowledge_source_unique
    ON knowledge_items(group_id, source_message_id)
    WHERE source_message_id > 0 AND status = 'active'
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_knowledge_group_status_time
    ON knowledge_items(group_id, status, created_at)
    """,
    """
    CREATE TABLE IF NOT EXISTS time_capsules (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        group_id INTEGER NOT NULL,
        creator_user_id INTEGER NOT NULL,
        target_type TEXT NOT NULL DEFAULT 'user' CHECK(target_type IN ('user', 'group')),
        target_user_id INTEGER NOT NULL DEFAULT 0,
        content_text TEXT NOT NULL,
        media_ref TEXT NOT NULL DEFAULT '',
        deliver_at REAL NOT NULL,
        status TEXT NOT NULL DEFAULT 'scheduled'
            CHECK(status IN ('scheduled', 'delivered', 'cancelled', 'failed')),
        job_id INTEGER,
        created_at REAL NOT NULL,
        delivered_at REAL,
        cancelled_at REAL,
        FOREIGN KEY(job_id) REFERENCES community_jobs(id)
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_capsules_creator_status
    ON time_capsules(group_id, creator_user_id, status, deliver_at)
    """,
)

GAME_AND_MEDIA_STATEMENTS = (
    """
    CREATE TABLE IF NOT EXISTS game_sessions (
        id TEXT PRIMARY KEY,
        group_id INTEGER NOT NULL,
        game_type TEXT NOT NULL CHECK(game_type IN ('quote_quiz', 'story_chain')),
        status TEXT NOT NULL CHECK(status IN ('lobby', 'running', 'completed', 'cancelled')),
        host_user_id INTEGER NOT NULL,
        state_json TEXT NOT NULL DEFAULT '{}',
        round_no INTEGER NOT NULL DEFAULT 0,
        deadline REAL,
        created_at REAL NOT NULL,
        updated_at REAL NOT NULL,
        completed_at REAL
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_game_sessions_group_status
    ON game_sessions(group_id, status, updated_at)
    """,
    """
    CREATE TABLE IF NOT EXISTS game_players (
        session_id TEXT NOT NULL,
        user_id INTEGER NOT NULL,
        nick_snapshot TEXT NOT NULL DEFAULT '',
        score INTEGER NOT NULL DEFAULT 0,
        state_json TEXT NOT NULL DEFAULT '{}',
        joined_at REAL NOT NULL,
        updated_at REAL NOT NULL,
        PRIMARY KEY(session_id, user_id),
        FOREIGN KEY(session_id) REFERENCES game_sessions(id) ON DELETE CASCADE
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS game_moves (
        session_id TEXT NOT NULL,
        round_no INTEGER NOT NULL,
        user_id INTEGER NOT NULL,
        move_type TEXT NOT NULL,
        move_text TEXT NOT NULL DEFAULT '',
        move_json TEXT NOT NULL DEFAULT '{}',
        created_at REAL NOT NULL,
        PRIMARY KEY(session_id, round_no, user_id, move_type),
        FOREIGN KEY(session_id) REFERENCES game_sessions(id) ON DELETE CASCADE
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS community_media_usage (
        group_id INTEGER NOT NULL,
        action_type TEXT NOT NULL,
        actor_user_id INTEGER NOT NULL,
        created_at REAL NOT NULL
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_community_media_usage
    ON community_media_usage(group_id, action_type, created_at)
    """,
)


DELIVERY_CLAIM_STATEMENTS = (
    """
    CREATE TABLE IF NOT EXISTS community_delivery_claims (
        object_type TEXT NOT NULL,
        group_id INTEGER NOT NULL,
        object_id TEXT NOT NULL,
        claimed_at REAL NOT NULL,
        lease_until REAL NOT NULL,
        completed_at REAL,
        message_id INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY(object_type, group_id, object_id)
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_community_delivery_claims_lease
    ON community_delivery_claims(completed_at, lease_until)
    """,
)


GROUP_PREFERENCE_STATEMENTS = (
    """
    CREATE TABLE IF NOT EXISTS community_group_preferences (
        group_id INTEGER PRIMARY KEY,
        report_theme TEXT NOT NULL DEFAULT '',
        next_game TEXT NOT NULL DEFAULT '',
        updated_at REAL NOT NULL
    )
    """,
)

ACHIEVEMENT_DAILY_CAP_STATEMENTS = (
    """
    CREATE TABLE IF NOT EXISTS achievement_daily_progress (
        group_id INTEGER NOT NULL,
        user_id INTEGER NOT NULL,
        local_date TEXT NOT NULL,
        progress_count INTEGER NOT NULL DEFAULT 0,
        updated_at REAL NOT NULL,
        PRIMARY KEY(group_id, user_id, local_date)
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_achievement_daily_progress_date
    ON achievement_daily_progress(local_date, updated_at)
    """,
)


WAIFU_STATEMENTS = (
    """
    CREATE TABLE IF NOT EXISTS waifu_daily_results (
        group_id INTEGER NOT NULL,
        user_id INTEGER NOT NULL,
        local_date TEXT NOT NULL,
        character_id INTEGER NOT NULL,
        roster_version TEXT NOT NULL DEFAULT '',
        query_count INTEGER NOT NULL DEFAULT 1,
        created_at REAL NOT NULL,
        updated_at REAL NOT NULL,
        PRIMARY KEY(group_id, user_id, local_date)
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_waifu_daily_results_date
    ON waifu_daily_results(local_date, updated_at)
    """,
)


HUSBANDO_STATEMENTS = (
    """
    CREATE TABLE IF NOT EXISTS husbando_daily_results (
        group_id INTEGER NOT NULL,
        user_id INTEGER NOT NULL,
        local_date TEXT NOT NULL,
        character_id INTEGER NOT NULL,
        roster_version TEXT NOT NULL DEFAULT '',
        query_count INTEGER NOT NULL DEFAULT 1,
        created_at REAL NOT NULL,
        updated_at REAL NOT NULL,
        PRIMARY KEY(group_id, user_id, local_date)
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_husbando_daily_results_date
    ON husbando_daily_results(local_date, updated_at)
    """,
)


GENSHIN_QUIZ_STATEMENTS = (
    """
    CREATE TABLE IF NOT EXISTS genshin_quiz_sessions (
        group_id INTEGER PRIMARY KEY,
        host_user_id INTEGER NOT NULL,
        status TEXT NOT NULL CHECK(status IN ('running', 'completed', 'cancelled')),
        include_spoiler INTEGER NOT NULL DEFAULT 0,
        total_questions INTEGER NOT NULL DEFAULT 10,
        round_no INTEGER NOT NULL DEFAULT 0,
        next_action TEXT NOT NULL DEFAULT '' CHECK(next_action IN ('', 'ask', 'reveal', 'settle')),
        next_action_at REAL NOT NULL DEFAULT 0,
        state_json TEXT NOT NULL DEFAULT '{}',
        created_at REAL NOT NULL,
        updated_at REAL NOT NULL,
        completed_at REAL
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_genshin_quiz_sessions_due
    ON genshin_quiz_sessions(status, next_action_at)
    """,
    """
    CREATE TABLE IF NOT EXISTS genshin_quiz_answers (
        group_id INTEGER NOT NULL,
        round_no INTEGER NOT NULL,
        user_id INTEGER NOT NULL,
        picked TEXT NOT NULL,
        correct INTEGER NOT NULL DEFAULT 0,
        nick_snapshot TEXT NOT NULL DEFAULT '',
        created_at REAL NOT NULL,
        PRIMARY KEY(group_id, round_no, user_id)
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_genshin_quiz_answers_group
    ON genshin_quiz_answers(group_id, created_at)
    """,
    """
    CREATE TABLE IF NOT EXISTS genshin_quiz_scores (
        group_id INTEGER NOT NULL,
        user_id INTEGER NOT NULL,
        score INTEGER NOT NULL DEFAULT 0,
        correct_count INTEGER NOT NULL DEFAULT 0,
        games_played INTEGER NOT NULL DEFAULT 0,
        last_correct_at REAL NOT NULL DEFAULT 0,
        updated_at REAL NOT NULL,
        PRIMARY KEY(group_id, user_id)
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_genshin_quiz_scores_rank
    ON genshin_quiz_scores(group_id, score DESC, updated_at)
    """,
)


COLLECTION_STATEMENTS = (
    """
    CREATE TABLE IF NOT EXISTS partner_collections (
        kind TEXT NOT NULL CHECK(kind IN ('waifu', 'husbando')),
        group_id INTEGER NOT NULL,
        user_id INTEGER NOT NULL,
        character_id INTEGER NOT NULL,
        source TEXT NOT NULL DEFAULT '',
        meet_count INTEGER NOT NULL DEFAULT 1,
        first_seen_at REAL NOT NULL,
        last_seen_at REAL NOT NULL,
        PRIMARY KEY(kind, group_id, user_id, character_id)
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_partner_collections_rank
    ON partner_collections(group_id, user_id, meet_count)
    """,
    """
    CREATE TABLE IF NOT EXISTS partner_set_progress (
        group_id INTEGER NOT NULL,
        user_id INTEGER NOT NULL,
        set_key TEXT NOT NULL,
        completed_at REAL,
        updated_at REAL NOT NULL,
        PRIMARY KEY(group_id, user_id, set_key)
    )
    """,
)


THEME_STATEMENTS = (
    """
    CREATE TABLE IF NOT EXISTS daily_theme_results (
        kind TEXT NOT NULL CHECK(kind IN ('waifu', 'husbando')),
        group_id INTEGER NOT NULL,
        user_id INTEGER NOT NULL,
        local_date TEXT NOT NULL,
        theme TEXT NOT NULL,
        character_id INTEGER NOT NULL,
        roster_version TEXT NOT NULL DEFAULT '',
        query_count INTEGER NOT NULL DEFAULT 1,
        created_at REAL NOT NULL,
        updated_at REAL NOT NULL,
        PRIMARY KEY(kind, group_id, user_id, local_date, theme)
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_daily_theme_results_date
    ON daily_theme_results(local_date, updated_at)
    """,
)

BIRTHDAY_STATEMENTS = (
    """
    CREATE TABLE IF NOT EXISTS birthday_wishes (
        group_id INTEGER NOT NULL,
        user_id INTEGER NOT NULL,
        character_id INTEGER NOT NULL,
        local_date TEXT NOT NULL,
        created_at REAL NOT NULL,
        PRIMARY KEY(group_id, user_id, character_id, local_date)
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_birthday_wishes_date
    ON birthday_wishes(local_date, created_at)
    """,
)

GENSHIN_ACCOUNT_STATEMENTS = (
    """
    CREATE TABLE IF NOT EXISTS genshin_bindings (
        group_id INTEGER NOT NULL,
        user_id INTEGER NOT NULL,
        uid TEXT NOT NULL,
        binding_id TEXT NOT NULL,
        verified_at REAL NOT NULL,
        snapshot_json TEXT NOT NULL DEFAULT '{}',
        fetched_at REAL NOT NULL DEFAULT 0,
        next_fetch_at REAL NOT NULL DEFAULT 0,
        PRIMARY KEY(group_id, user_id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS genshin_binding_challenges (
        group_id INTEGER NOT NULL,
        user_id INTEGER NOT NULL,
        uid TEXT NOT NULL,
        challenge_id TEXT NOT NULL,
        signature_hash TEXT NOT NULL,
        created_at REAL NOT NULL,
        expires_at REAL NOT NULL,
        next_check_at REAL NOT NULL DEFAULT 0,
        PRIMARY KEY(group_id, user_id)
    )
    """,
    """CREATE INDEX IF NOT EXISTS idx_genshin_challenge_expiry
       ON genshin_binding_challenges(expires_at)""",
    """
    CREATE TABLE IF NOT EXISTS genshin_api_state (
        uid TEXT PRIMARY KEY,
        request_id TEXT NOT NULL,
        next_request_at REAL NOT NULL,
        updated_at REAL NOT NULL
    )
    """,
)

AFFINITY_STATEMENTS = (
    """
    CREATE TABLE IF NOT EXISTS affinity_levels (
        group_id INTEGER NOT NULL,
        user_id INTEGER NOT NULL,
        character_id INTEGER NOT NULL,
        points INTEGER NOT NULL DEFAULT 0,
        level INTEGER NOT NULL DEFAULT 1,
        last_gift_date TEXT NOT NULL DEFAULT '',
        last_reunion_date TEXT NOT NULL DEFAULT '',
        delegate_date TEXT NOT NULL DEFAULT '',
        delegate_character_id INTEGER,
        delegate_done INTEGER NOT NULL DEFAULT 0,
        updated_at REAL NOT NULL,
        PRIMARY KEY(group_id, user_id, character_id)
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_affinity_levels_rank
    ON affinity_levels(group_id, user_id, points)
    """,
    """
    CREATE TABLE IF NOT EXISTS affinity_story_progress (
        group_id INTEGER NOT NULL,
        user_id INTEGER NOT NULL,
        character_id INTEGER NOT NULL,
        level INTEGER NOT NULL,
        path TEXT NOT NULL,
        unlocked_at REAL NOT NULL,
        PRIMARY KEY(group_id, user_id, character_id, level, path)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS affinity_daily_totals (
        group_id INTEGER NOT NULL,
        user_id INTEGER NOT NULL,
        local_date TEXT NOT NULL,
        gifts_used INTEGER NOT NULL DEFAULT 0,
        points_gained INTEGER NOT NULL DEFAULT 0,
        updated_at REAL NOT NULL,
        PRIMARY KEY(group_id, user_id, local_date)
    )
    """,
)

MIGRATIONS: tuple[Migration, ...] = (
    Migration(1, "community_core", CORE_STATEMENTS),
    Migration(2, "community_highlights", HIGHLIGHT_STATEMENTS),
    Migration(3, "community_reports", REPORT_STATEMENTS),
    Migration(4, "community_events", EVENT_STATEMENTS),
    Migration(5, "community_engagement", ENGAGEMENT_STATEMENTS),
    Migration(6, "community_knowledge_capsules", KNOWLEDGE_AND_CAPSULE_STATEMENTS),
    Migration(7, "community_games_media", GAME_AND_MEDIA_STATEMENTS),
    Migration(8, "community_delivery_claims", DELIVERY_CLAIM_STATEMENTS),
    Migration(9, "community_group_preferences", GROUP_PREFERENCE_STATEMENTS),
    Migration(10, "achievement_daily_progress_cap", ACHIEVEMENT_DAILY_CAP_STATEMENTS),
    Migration(11, "daily_waifu_results", WAIFU_STATEMENTS),
    Migration(12, "genshin_quiz", GENSHIN_QUIZ_STATEMENTS),
    Migration(13, "daily_husbando_results", HUSBANDO_STATEMENTS),
    Migration(14, "daily_theme_results", THEME_STATEMENTS),
    Migration(15, "partner_collections", COLLECTION_STATEMENTS),
    Migration(16, "birthday_wishes", BIRTHDAY_STATEMENTS),
    Migration(17, "genshin_account_binding", GENSHIN_ACCOUNT_STATEMENTS),
    # Retire pending ownership challenges without guessing a replacement UID.
    # Preserve existing bindings and the old empty table for schema rollback.
    Migration(18, "genshin_direct_binding", ("DELETE FROM genshin_binding_challenges",)),
    Migration(19, "affinity", AFFINITY_STATEMENTS),
)
async def _applied_versions(connection: aiosqlite.Connection) -> set[int]:
    cursor = await connection.execute("SELECT version FROM community_schema_migrations")
    try:
        return {int(row[0]) for row in await cursor.fetchall()}
    finally:
        await cursor.close()


async def run_migrations(*, now: float | None = None) -> tuple[int, ...]:
    """Apply missing migrations in one immediate transaction and return newly applied versions."""
    applied_now: list[int] = []
    timestamp = time() if now is None else now
    async with db.transaction(immediate=True) as connection:
        await connection.execute(MIGRATION_TABLE_SQL)
        applied = await _applied_versions(connection)
        for migration in MIGRATIONS:
            if migration.version in applied:
                continue
            for statement in migration.statements:
                await connection.execute(statement)
            await connection.execute(
                "INSERT INTO community_schema_migrations(version, name, applied_at) VALUES (?, ?, ?)",
                (migration.version, migration.name, timestamp),
            )
            applied_now.append(migration.version)
    return tuple(applied_now)


async def current_version() -> int:
    row = await db.fetch_one("SELECT COALESCE(MAX(version), 0) FROM community_schema_migrations")
    return int(row[0]) if row else 0
