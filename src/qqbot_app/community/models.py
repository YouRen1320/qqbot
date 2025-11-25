"""Typed community domain records shared by repositories and feature services."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class PrivacyPreferences:
    """One user's independently scoped preferences for one group."""

    group_id: int
    user_id: int
    include_in_reports: bool = True
    allow_public_quotes: bool = True
    allow_highlights: bool = True
    allow_public_stats: bool = True
    allow_proactive_interaction: bool = True
    allow_profile_card: bool = True
    updated_at: float = 0.0


@dataclass(frozen=True)
class CommunityJob:
    """A durable job claimed by at most one worker lease at a time."""

    id: int
    group_id: int
    job_type: str
    dedupe_key: str
    payload: dict[str, Any]
    run_at: float
    status: str
    attempt_count: int
    max_attempts: int
    lease_owner: str
    lease_until: float | None
    last_error: str
    created_at: float
    updated_at: float
    completed_at: float | None


@dataclass(frozen=True)
class JobResult:
    """Handler outcome without leaking provider or message content into job errors."""

    success: bool
    retryable: bool = False
    error_type: str = ""


@dataclass(frozen=True)
class CommunityCommand:
    """Deterministic command parse result processed before conversational routing."""

    namespace: str
    action: str
    args: dict[str, Any] = field(default_factory=dict)
    confidence: float = 1.0
    requires_reply_target: bool = False


@dataclass(frozen=True)
class CardSection:
    heading: str
    lines: tuple[str, ...]


@dataclass(frozen=True)
class CommunityCard:
    """Transport-independent card DTO; Pillow and OneBot stay outside feature services."""

    title: str
    subtitle: str = ""
    sections: tuple[CardSection, ...] = ()
    footer: str = ""
    accent: str = "default"


@dataclass(frozen=True)
class CommunityDomainEvent:
    event_id: str
    event_type: str
    group_id: int
    actor_user_id: int
    object_type: str
    object_id: str
    payload: dict[str, Any]
    created_at: float


@dataclass(frozen=True)
class HighlightSource:
    """A bounded, transport-independent snapshot of one replied-to message."""

    message_id: int
    user_id: int
    nick: str
    text: str
    sent_at: float
    media_kind: str = "none"
    media_url: str = ""
    media_summary: str = ""
    file_name: str = ""
    mime_type: str = ""
    file_size: int = 0


@dataclass(frozen=True)
class Highlight:
    """A group-scoped shared-memory candidate or published item."""

    id: int
    group_id: int
    source_message_id: int
    source_user_id: int
    source_nick_snapshot: str
    source_text_snapshot: str
    source_time: float
    media_kind: str
    media_ref: str
    media_summary: str
    category: str
    title: str
    nominator_user_id: int
    status: str
    vote_count: int
    synced_essence: bool
    created_at: float
    published_at: float | None
    deleted_at: float | None
    delete_reason: str


@dataclass(frozen=True)
class HighlightMutation:
    """Outcome used by adapters to announce only newly published items."""

    highlight: Highlight
    created: bool = False
    published_now: bool = False


@dataclass(frozen=True)
class ReportMessage:
    """One safety-reviewed, bounded report-buffer sample."""

    group_id: int
    message_id: int
    user_id: int
    nick_snapshot: str
    content: str
    message_kind: str = "text"
    reply_to_message_id: int = 0
    eligible_for_quote: bool = True
    created_at: float = 0.0


@dataclass(frozen=True)
class GroupReport:
    """A deterministic report draft whose publication is group scoped."""

    id: int
    group_id: int
    report_type: str
    period_start: float
    period_end: float
    status: str
    facts: dict[str, Any]
    content_text: str
    image_path: str
    ai_model: str
    ai_calls: int
    created_at: float
    previewed_at: float | None
    published_at: float | None
    publish_message_id: int


@dataclass(frozen=True)
class CommunityEvent:
    """One group-scoped activity whose state is established only by SQLite facts."""

    id: int
    group_id: int
    creator_user_id: int
    event_type: str
    title: str
    description: str
    timezone: str
    start_at: float
    registration_deadline: float | None
    end_at: float | None
    capacity: int | None
    status: str
    allow_waitlist: bool
    allow_member_signup: bool
    team_mode: str
    team_config: dict[str, Any]
    recurrence_rule: str
    parent_event_id: int | None
    card_message_id: int
    result_text: str
    mvp_user_id: int
    created_at: float
    updated_at: float
    opened_at: float | None
    cancelled_at: float | None
    completed_at: float | None


@dataclass(frozen=True)
class EventTeam:
    event_id: int
    team_key: str
    display_name: str
    capacity: int | None
    sort_order: int
    metadata: dict[str, Any]


@dataclass(frozen=True)
class EventParticipant:
    event_id: int
    user_id: int
    nick_snapshot: str
    signup_status: str
    preference: str
    team_key: str
    team_assignment_source: str
    role_preference: str
    note: str
    registered_by_user_id: int
    registered_at: float
    updated_at: float
    checked_in_at: float | None
    attendance_status: str


@dataclass(frozen=True)
class EventReminderRule:
    event_id: int
    reminder_key: str
    minutes_before: int
    mention_mode: str
    enabled: bool


@dataclass(frozen=True)
class EventTeamDraft:
    event_id: int
    user_id: int
    team_key: str
    created_at: float


@dataclass(frozen=True)
class EventRegistrationResult:
    participant: EventParticipant
    changed: bool
    promoted: EventParticipant | None = None


@dataclass(frozen=True)
class EventSummary:
    """One event plus bounded participant and team facts for cards and reports."""

    event: CommunityEvent
    registered_count: int
    waitlisted_count: int
    leave_count: int
    teams: tuple[EventTeam, ...] = ()
    participants: tuple[EventParticipant, ...] = ()


@dataclass(frozen=True)
class Poll:
    """A group-scoped proposal or choice whose votes are stored deterministically."""

    id: int
    group_id: int
    creator_user_id: int
    title: str
    description: str
    poll_type: str
    anonymous_display: bool
    status: str
    min_voters: int
    pass_ratio: float | None
    closes_at: float
    result: dict[str, Any]
    action_type: str
    action_payload: dict[str, Any]
    created_at: float
    opened_at: float | None
    closed_at: float | None


@dataclass(frozen=True)
class PollOption:
    id: int
    poll_id: int
    option_key: str
    label: str
    sort_order: int


@dataclass(frozen=True)
class PollVote:
    poll_id: int
    voter_user_id: int
    choices: tuple[str, ...]
    ranking: tuple[str, ...]
    created_at: float
    updated_at: float


@dataclass(frozen=True)
class PollSummary:
    poll: Poll
    options: tuple[PollOption, ...]
    counts: dict[str, int]
    voter_count: int
    viewer_vote: PollVote | None = None


@dataclass(frozen=True)
class AchievementDefinition:
    code: str
    name: str
    description: str
    icon: str
    category: str
    threshold: int
    repeatable: bool
    enabled: bool


@dataclass(frozen=True)
class AchievementProgress:
    group_id: int
    user_id: int
    achievement_code: str
    progress: int
    updated_at: float


@dataclass(frozen=True)
class UserAchievement:
    group_id: int
    user_id: int
    achievement_code: str
    season_id: int
    awarded_at: float
    source_event_id: str


@dataclass(frozen=True)
class GroupSeason:
    id: int
    group_id: int
    season_no: int
    name: str
    starts_at: float
    ends_at: float
    status: str
    story_state: dict[str, Any]


@dataclass(frozen=True)
class GroupPetState:
    group_id: int
    level: int
    xp: int
    mood: str
    energy: int
    intimacy: int
    theme: str
    unlocked: tuple[str, ...]
    updated_at: float


@dataclass(frozen=True)
class XpAward:
    group_id: int
    user_id: int
    source_type: str
    source_id: str
    amount: int
    local_date: str
    created_at: float
    applied: bool = True


@dataclass(frozen=True)
class KnowledgeItem:
    id: int
    group_id: int
    creator_user_id: int
    source_message_id: int
    item_type: str
    title: str
    summary: str
    content: str
    source_url: str
    file_ref: str
    file_name: str
    mime_type: str
    file_size: int
    tags: tuple[str, ...]
    status: str
    created_at: float
    updated_at: float


@dataclass(frozen=True)
class TimeCapsule:
    id: int
    group_id: int
    creator_user_id: int
    target_type: str
    target_user_id: int
    content_text: str
    media_ref: str
    deliver_at: float
    status: str
    job_id: int | None
    created_at: float
    delivered_at: float | None
    cancelled_at: float | None


@dataclass(frozen=True)
class GameSession:
    id: str
    group_id: int
    game_type: str
    status: str
    host_user_id: int
    state: dict[str, Any]
    round_no: int
    deadline: float | None
    created_at: float
    updated_at: float
    completed_at: float | None


@dataclass(frozen=True)
class GamePlayer:
    session_id: str
    user_id: int
    nick_snapshot: str
    score: int
    state: dict[str, Any]
    joined_at: float
    updated_at: float


@dataclass(frozen=True)
class PartnerCollection:
    kind: str
    group_id: int
    user_id: int
    character_id: int
    source: str
    meet_count: int
    first_seen_at: float
    last_seen_at: float


@dataclass(frozen=True)
class PartnerRankRow:
    user_id: int
    distinct: int


AFFINITY_LEVELS: tuple[tuple[int, int, str], ...] = (
    (1, 0, "初识"),
    (2, 5, "熟识"),
    (3, 15, "亲近"),
    (4, 30, "挚友"),
    (5, 60, "命定"),
)


def affinity_level_for(points: int) -> int:
    level = 1
    for entry_level, threshold, _name in AFFINITY_LEVELS:
        if points >= threshold:
            level = entry_level
    return level


@dataclass(frozen=True)
class AffinityOverviewRow:
    character_id: int
    points: int
    level: int


@dataclass(frozen=True)
class AffinityStoryRow:
    character_id: int
    level: int
    path: str
    unlocked_at: float


@dataclass(frozen=True)
class DailyWaifuResult:
    group_id: int
    user_id: int
    local_date: str
    character_id: int
    roster_version: str
    query_count: int
    created_at: float
    updated_at: float


@dataclass(frozen=True)
class DailyHusbandoResult:
    group_id: int
    user_id: int
    local_date: str
    character_id: int
    roster_version: str
    query_count: int
    created_at: float
    updated_at: float


@dataclass(frozen=True)
class GenshinQuizSession:
    group_id: int
    host_user_id: int
    status: str
    include_spoiler: bool
    total_questions: int
    round_no: int
    next_action: str
    next_action_at: float
    state: dict[str, Any]
    created_at: float
    updated_at: float
    completed_at: float | None


@dataclass(frozen=True)
class GenshinQuizAnswer:
    group_id: int
    round_no: int
    user_id: int
    picked: str
    correct: bool
    nick_snapshot: str
    created_at: float


@dataclass(frozen=True)
class GenshinQuizScore:
    group_id: int
    user_id: int
    score: int
    correct_count: int
    games_played: int
    last_correct_at: float
    updated_at: float


@dataclass(frozen=True)
class DailyThemeResult:
    kind: str
    group_id: int
    user_id: int
    local_date: str
    theme: str
    character_id: int
    roster_version: str
    query_count: int
    created_at: float
    updated_at: float


@dataclass(frozen=True)
class MediaActionResult:
    success: bool
    path: str = ""
    message: str = ""
    error_type: str = ""


@dataclass(frozen=True)
class VoiceRequest:
    group_id: int
    user_id: int
    text: str
    character: str
    created_at: float
