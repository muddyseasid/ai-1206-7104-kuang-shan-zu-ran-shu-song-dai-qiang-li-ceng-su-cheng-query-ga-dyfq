"""Rollback order construction, targeted recommendation-hold judgment, and persistence.

The planner turns a lexicon rollback transition into a 回滚单 (``RollbackTicket``)
that explains:

1. which safety windows are effective after rollback (the target edition's own
   regular windows restored with their original UTC half-open periods);
2. why rewrite results change (added/dropped/modified aliases between the active
   and target editions);
3. which concrete search classes must have recommendation suspended
   (``RecommendationHold``) to avoid 漏拦 from removed temporary prohibitions
   and from new-version-only common names, without stopping recommendations for
   an entire mine (emergency-repair grades stay recommendable).
"""

from __future__ import annotations

import json
import threading
import unicodedata
import uuid
from datetime import datetime, timezone
from typing import Any, Callable, Sequence

from conveyor_belt_query.antistatic_gate.service import format_utc_iso, parse_to_utc
from conveyor_belt_query.belt_sqlite_store import BeltSqliteStore, utc_now_iso
from conveyor_belt_query.cover_lexicon_hub.contracts import LexiconEditionRecord
from conveyor_belt_query.rollback_ticket.contracts import (
    HOLD_REASON_NEW_COMMON_NAME_LOST,
    HOLD_REASON_TEMPORARY_WINDOW_REMOVED,
    HOLD_REASON_COVERAGE_VACUUM,
    HOLD_SCOPE_ALIAS_TERM,
    HOLD_SCOPE_WINDOW_GRADE_DELTA,
    HOLD_STATUS_ACTIVE,
    HOLD_STATUS_LIFTED,
    RECOMMENDATION_STATUS_RECOMMENDABLE,
    RECOMMENDATION_STATUS_SUSPENDED,
    RISK_LEVEL_HIGH,
    RISK_LEVEL_NONE,
    TICKET_TYPE_ROLLBACK_ORDER,
    TICKET_SCHEMA_VERSION,
    UNDERGROUND_HOLD_DOMAINS,
    UNDERGROUND_SAFE_GRADES,
    AliasChangeEntry,
    HoldVerdict,
    RecommendationHold,
    RollbackTicket,
    WindowChange,
    WINDOW_CHANGE_CHANGED,
    WINDOW_CHANGE_REMOVED,
    WINDOW_CHANGE_RESTORED,
)

IdFactory = Callable[[str], str]


def new_ticket_id() -> str:
    return f"rb-tkt-{uuid.uuid4().hex[:16]}"


def new_hold_id() -> str:
    return f"hold-{uuid.uuid4().hex[:16]}"


def canonical_match_text(text: str | None) -> str:
    """NFKC-normalize, drop Unicode Cf controls, and collapse whitespace for term matching."""
    if not text:
        return ""
    cleaned = "".join(ch for ch in text if unicodedata.category(ch) != "Cf")
    normalized = unicodedata.normalize("NFKC", cleaned)
    return " ".join(normalized.split())


def term_matches_query(term: str, raw_query: str, normalized_query: str = "") -> bool:
    """Containment match of a registered colloquial term against raw/normalized query."""
    norm_term = canonical_match_text(term)
    if not norm_term:
        return False
    haystacks = [canonical_match_text(raw_query)]
    if normalized_query:
        haystacks.append(canonical_match_text(normalized_query))
    return any(norm_term in hay for hay in haystacks if hay)


def alias_effective_grade(alias: dict[str, Any], compounds: dict[str, Any]) -> str:
    """Resolve the safety grade an alias ultimately binds to (compound grade wins)."""
    dst = str(alias.get("dst", ""))
    compound = compounds.get(dst)
    if isinstance(compound, dict) and compound.get("flame_grade"):
        return str(compound["flame_grade"])
    return str(alias.get("safety_class", "UNSPECIFIED"))


def _window_signature(win: dict[str, Any]) -> tuple[Any, ...]:
    return (
        str(win.get("mine_domain", "")),
        str(win.get("rule_code", "")),
        float(win.get("max_surface_ohm", 0.0)),
        tuple(str(g) for g in win.get("allowed_grades", [])),
        str(win.get("start_utc", "")),
        str(win.get("end_utc", "")),
        str(win.get("window_kind", "regular")),
        int(win.get("priority", 100)),
    )


def _intervals_overlap(a_start: datetime, a_end: datetime, b_start: datetime, b_end: datetime) -> bool:
    return max(a_start, b_start) < min(a_end, b_end)


def build_rollback_ticket(
    *,
    author: str,
    note: str,
    from_record: LexiconEditionRecord,
    target_record: LexiconEditionRecord,
    active_record: LexiconEditionRecord,
    from_windows: Sequence[dict[str, Any]],
    target_windows: Sequence[dict[str, Any]],
    issued_utc: str | None = None,
    assessment_utc: str | None = None,
    ticket_id: str | None = None,
    hold_id_factory: IdFactory | None = None,
) -> RollbackTicket:
    """Build the deterministic rollback order with window/alias diffs and hold judgments."""
    make_hold_id = hold_id_factory or new_hold_id
    issued = issued_utc or utc_now_iso()
    assessed = assessment_utc or issued
    ticket_id_value = ticket_id or new_ticket_id()

    from_wins = [dict(w) for w in from_windows]
    target_wins = [dict(w) for w in target_windows]
    from_by_id = {str(w["window_id"]): w for w in from_wins}
    target_by_id = {str(w["window_id"]): w for w in target_wins}

    # ---- Window changes: target (restored) order first, then from-only removals. ----
    window_changes: list[WindowChange] = []
    for win in target_wins:
        wid = str(win["window_id"])
        kind = str(win.get("window_kind", "regular"))
        old = from_by_id.get(wid)
        if old is None:
            window_changes.append(
                WindowChange(
                    change=WINDOW_CHANGE_RESTORED,
                    window_id=wid,
                    mine_domain=str(win["mine_domain"]),
                    window_kind=kind,
                    detail=(
                        f"回滚恢复目标版 v{target_record.version_num} 登记的{('临时禁令窗' if kind == 'temporary' else '常规安全窗')}，"
                        f"按原时段 [{win['start_utc']}, {win['end_utc']}) UTC 半开区间参与拦截"
                    ),
                    window=dict(win),
                )
            )
        elif _window_signature(old) == _window_signature(win):
            window_changes.append(
                WindowChange(
                    change="UNCHANGED",
                    window_id=wid,
                    mine_domain=str(win["mine_domain"]),
                    window_kind=kind,
                    detail="该安全窗在回滚前后内容与原时段一致，拦截行为不变",
                    window=dict(win),
                )
            )
        else:
            window_changes.append(
                WindowChange(
                    change=WINDOW_CHANGE_CHANGED,
                    window_id=wid,
                    mine_domain=str(win["mine_domain"]),
                    window_kind=kind,
                    detail=(
                        f"回滚将该窗恢复为 v{target_record.version_num} 的登记内容与原时段 "
                        f"[{win['start_utc']}, {win['end_utc']})（回滚前为 "
                        f"[{old['start_utc']}, {old['end_utc']})）"
                    ),
                    window=dict(win),
                )
            )
    for wid, old in from_by_id.items():
        if wid in target_by_id:
            continue
        kind = str(old.get("window_kind", "regular"))
        if kind == "temporary":
            detail = (
                f"回滚移除 v{from_record.version_num} 新增的临时禁令窗，原时段 "
                f"[{old['start_utc']}, {old['end_utc']}) 不再直接参与拦截；"
                "其覆盖缺口已转化为按域/时段/等级或俗称的暂缓推荐清单"
            )
        else:
            detail = (
                f"回滚移除 v{from_record.version_num} 登记、目标版 v{target_record.version_num} 未包含的安全窗；"
                "目标版常规安全窗已按原时段恢复"
            )
        window_changes.append(
            WindowChange(
                change=WINDOW_CHANGE_REMOVED,
                window_id=wid,
                mine_domain=str(old["mine_domain"]),
                window_kind=kind,
                detail=detail,
                window=dict(old),
            )
        )

    # ---- Alias diff and safety-risk annotation. ----
    from_payload = from_record.payload or {}
    target_payload = target_record.payload or {}
    from_aliases = list(from_payload.get("aliases", []))
    target_aliases = list(target_payload.get("aliases", []))
    from_compounds = dict(from_payload.get("cover_compounds", {}) or {})

    from_alias_by_src: dict[str, dict[str, Any]] = {}
    for alias in from_aliases:
        from_alias_by_src.setdefault(str(alias["src"]), alias)
    target_alias_by_src: dict[str, dict[str, Any]] = {}
    for alias in target_aliases:
        target_alias_by_src.setdefault(str(alias["src"]), alias)

    holds: list[RecommendationHold] = []
    dropped_entries: list[AliasChangeEntry] = []
    added_entries: list[dict[str, Any]] = []
    modified_entries: list[dict[str, Any]] = []
    suspended_terms: list[str] = []

    for src, target_alias in target_alias_by_src.items():
        if src not in from_alias_by_src:
            added_entries.append(
                {
                    "src": src,
                    "dst": target_alias.get("dst"),
                    "weight": target_alias.get("weight", 0.9),
                    "safety_class": target_alias.get("safety_class", "UNSPECIFIED"),
                    "category": target_alias.get("category", "carcass"),
                }
            )

    for src, from_alias in from_alias_by_src.items():
        target_alias = target_alias_by_src.get(src)
        grade = alias_effective_grade(from_alias, from_compounds)
        risky = grade not in UNDERGROUND_SAFE_GRADES
        if target_alias is None:
            hold_id: str | None = None
            risk_code = ""
            if risky:
                risk_code = HOLD_REASON_NEW_COMMON_NAME_LOST
                hold_id = make_hold_id()
                hold = RecommendationHold(
                    hold_id=hold_id,
                    hold_key=f"ALIAS-GAP:{src}",
                    scope_type=HOLD_SCOPE_ALIAS_TERM,
                    reason_code=HOLD_REASON_NEW_COMMON_NAME_LOST,
                    title=f"新版俗称「{src}」在回滚后失去词典登记",
                    detail=(
                        f"该俗称仅登记在被回滚版 v{from_record.version_num}（映射至 "
                        f"「{from_alias.get('dst')}」，安全等级 {grade}），目标版 "
                        f"v{target_record.version_num} 无此别名；回滚后含该俗称的检索无法经词典"
                        "改写并核实安全等级，为防漏拦，井下三域命中该词的检索暂缓推荐，"
                        "直至新版俗称与禁令重新发布或人工解除"
                    ),
                    ticket_id=ticket_id_value,
                    mine_domains=UNDERGROUND_HOLD_DOMAINS,
                    match_terms=(src,),
                    source_alias_src=src,
                    status=HOLD_STATUS_ACTIVE,
                    created_utc=issued,
                )
                holds.append(hold)
                suspended_terms.append(src)
            dropped_entries.append(
                AliasChangeEntry(
                    src=src,
                    dst=str(from_alias.get("dst", "")),
                    weight=float(from_alias.get("weight", 0.9)),
                    safety_class=str(from_alias.get("safety_class", "UNSPECIFIED")),
                    category=str(from_alias.get("category", "carcass")),
                    change="DROPPED",
                    risk_level=RISK_LEVEL_HIGH if risky else RISK_LEVEL_NONE,
                    risk_reason_code=risk_code,
                    linked_hold_id=hold_id,
                )
            )
        elif _alias_signature(from_alias) != _alias_signature(target_alias):
            modified_entries.append(
                {
                    "src": src,
                    "before": _alias_brief(from_alias),
                    "after": _alias_brief(target_alias),
                    "rewrite_impact": "同一俗称的改写目标/权重/安全等级发生变化，改写候选排序与安全绑定随之改变",
                }
            )

    # ---- Window-coverage holds for removed temporary prohibition windows. ----
    for change in window_changes:
        if change.change != WINDOW_CHANGE_REMOVED or change.window is None:
            continue
        win = change.window
        if str(win.get("window_kind", "regular")) != "temporary":
            continue
        domain = str(win["mine_domain"])
        w_start = parse_to_utc(str(win["start_utc"]))
        w_end = parse_to_utc(str(win["end_utc"]))
        temp_allowed = {str(g) for g in win.get("allowed_grades", [])}

        overlapping_restored = [
            tw
            for tw in target_wins
            if str(tw["mine_domain"]) == domain
            and _intervals_overlap(
                w_start,
                w_end,
                parse_to_utc(str(tw["start_utc"])),
                parse_to_utc(str(tw["end_utc"])),
            )
        ]
        if overlapping_restored:
            restored_allowed = {
                str(g) for tw in overlapping_restored for g in tw.get("allowed_grades", [])
            }
            reopened_grades = tuple(
                sorted(restored_allowed - temp_allowed, key=lambda g: (g not in UNDERGROUND_SAFE_GRADES, g))
            )
            if reopened_grades:
                hold_id = make_hold_id()
                holds.append(
                    RecommendationHold(
                        hold_id=hold_id,
                        hold_key=f"WINDOW-GAP:{change.window_id}:{','.join(reopened_grades)}",
                        scope_type=HOLD_SCOPE_WINDOW_GRADE_DELTA,
                        reason_code=HOLD_REASON_TEMPORARY_WINDOW_REMOVED,
                        title=(
                            f"临时禁令窗 {change.window_id} 移除后，"
                            f"{domain} 原时段内 {','.join(reopened_grades)} 等级重新放开"
                        ),
                        detail=(
                            f"被回滚版 v{from_record.version_num} 的临时禁令窗 {change.window_id} "
                            f"原时段 [{win['start_utc']}, {win['end_utc']}) 仅允许 "
                            f"{sorted(temp_allowed)}；恢复的目标版常规窗允许 {sorted(restored_allowed)}。"
                            "回滚后该等级组合在原时段内若直接推荐会绕过临时禁令，故对命中这些等级的"
                            "检索暂缓推荐；禁令仍允许的抢修等级（如 MT668/PVG）不受影响，避免整矿停推"
                        ),
                        ticket_id=ticket_id_value,
                        mine_domains=(domain,),
                        affected_grades=reopened_grades,
                        valid_start_utc=str(win["start_utc"]),
                        valid_end_utc=str(win["end_utc"]),
                        source_window_id=change.window_id,
                        status=HOLD_STATUS_ACTIVE,
                        created_utc=issued,
                    )
                )
            continue

        # No restored window covers the domain/time: underground fail-closed gate
        # already blocks; for surface domains emit a bounded coverage-vacuum hold.
        if domain not in UNDERGROUND_HOLD_DOMAINS:
            hold_id = make_hold_id()
            holds.append(
                RecommendationHold(
                    hold_id=hold_id,
                    hold_key=f"COVERAGE-VACUUM:{change.window_id}",
                    scope_type=HOLD_SCOPE_WINDOW_GRADE_DELTA,
                    reason_code=HOLD_REASON_COVERAGE_VACUUM,
                    title=f"回滚后 {domain} 在原临时禁令时段内无任何安全窗覆盖",
                    detail=(
                        f"临时窗 {change.window_id} 被移除且目标版 v{target_record.version_num} "
                        f"在 {domain} 同时段无常规窗；为避免地面域默认放行，"
                        f"在原时段 [{win['start_utc']}, {win['end_utc']}) 内对该域检索暂缓推荐"
                    ),
                    ticket_id=ticket_id_value,
                    mine_domains=(domain,),
                    valid_start_utc=str(win["start_utc"]),
                    valid_end_utc=str(win["end_utc"]),
                    source_window_id=change.window_id,
                    status=HOLD_STATUS_ACTIVE,
                    created_utc=issued,
                )
            )

    holds = tuple(
        sorted(holds, key=lambda h: (h.reason_code, h.hold_key, h.hold_id))
    )
    suspended_terms = tuple(sorted(set(suspended_terms)))

    removed_temp_count = sum(
        1
        for c in window_changes
        if c.change == WINDOW_CHANGE_REMOVED and c.window_kind == "temporary"
    )
    restored_regular_count = sum(
        1 for c in window_changes if c.change == WINDOW_CHANGE_RESTORED and c.window_kind == "regular"
    )
    risky_dropped = sum(1 for e in dropped_entries if e.risk_level == RISK_LEVEL_HIGH)
    mine_wide = any(
        h.scope_type == HOLD_SCOPE_WINDOW_GRADE_DELTA
        and not h.affected_grades
        and not h.match_terms
        and h.reason_code == HOLD_REASON_COVERAGE_VACUUM
        for h in holds
    )

    alias_changes = {
        "added_count": len(added_entries),
        "dropped_count": len(dropped_entries),
        "modified_count": len(modified_entries),
        "added": added_entries,
        "dropped": [e.to_dict() for e in dropped_entries],
        "modified": modified_entries,
        "explanation": (
            f"相对回滚前 v{from_record.version_num}，目标版 v{target_record.version_num} "
            f"新增/恢复 {len(added_entries)} 条俗称、移除 {len(dropped_entries)} 条、"
            f"变更 {len(modified_entries)} 条；别名图与束搜索改写候选按新配置重算，"
            "因此改写结果与排序会发生变化"
        ),
    }

    summary = {
        "from_version": from_record.version_num,
        "target_version": target_record.version_num,
        "active_version": active_record.version_num,
        "effective_window_count": len(target_wins),
        "effective_regular_window_count": sum(
            1 for w in target_wins if str(w.get("window_kind", "regular")) == "regular"
        ),
        "restored_window_change_count": sum(
            1 for c in window_changes if c.change == WINDOW_CHANGE_RESTORED
        ),
        "removed_temporary_window_count": removed_temp_count,
        "restored_regular_window_count": restored_regular_count,
        "added_alias_count": len(added_entries),
        "dropped_alias_count": len(dropped_entries),
        "modified_alias_count": len(modified_entries),
        "risky_dropped_alias_count": risky_dropped,
        "hold_count": len(holds),
        "term_hold_count": sum(1 for h in holds if h.scope_type == HOLD_SCOPE_ALIAS_TERM),
        "window_hold_count": sum(
            1 for h in holds if h.scope_type == HOLD_SCOPE_WINDOW_GRADE_DELTA
        ),
        "suspended_search_term_count": len(suspended_terms),
        "mine_wide_suspension": mine_wide,
        "recommendation_policy": "TARGETED_HOLDS_ONLY",
    }

    return RollbackTicket(
        ticket_id=ticket_id_value,
        issued_utc=issued,
        assessment_utc=assessed,
        author=author,
        note=note,
        from_version=from_record.version_num,
        target_version=target_record.version_num,
        active_version=active_record.version_num,
        from_config_hash=from_record.config_hash,
        config_hash=active_record.config_hash,
        effective_safety_windows=tuple(target_wins),
        window_changes=tuple(window_changes),
        alias_changes=alias_changes,
        recommendation_holds=holds,
        suspended_search_terms=suspended_terms,
        summary=summary,
        ticket_type=TICKET_TYPE_ROLLBACK_ORDER,
        schema_version=TICKET_SCHEMA_VERSION,
    )


def _alias_signature(alias: dict[str, Any]) -> tuple[Any, ...]:
    return (
        str(alias.get("dst", "")),
        round(float(alias.get("weight", 0.9)), 6),
        str(alias.get("safety_class", "UNSPECIFIED")),
        str(alias.get("category", "carcass")),
    )


def _alias_brief(alias: dict[str, Any]) -> dict[str, Any]:
    return {
        "src": alias.get("src"),
        "dst": alias.get("dst"),
        "weight": alias.get("weight", 0.9),
        "safety_class": alias.get("safety_class", "UNSPECIFIED"),
        "category": alias.get("category", "carcass"),
    }


class RecommendationHoldRegistry:
    """In-process active hold index evaluated by the rewrite pipeline."""

    def __init__(self) -> None:
        self._holds: list[RecommendationHold] = []
        self._lock = threading.RLock()

    def load(self, holds: Sequence[RecommendationHold]) -> None:
        with self._lock:
            self._holds = [h for h in holds if h.status == HOLD_STATUS_ACTIVE]

    def add(self, holds: Sequence[RecommendationHold]) -> None:
        with self._lock:
            existing = {h.hold_id for h in self._holds}
            for hold in holds:
                if hold.status == HOLD_STATUS_ACTIVE and hold.hold_id not in existing:
                    self._holds.append(hold)

    def all_active(self) -> tuple[RecommendationHold, ...]:
        with self._lock:
            return tuple(h for h in self._holds if h.status == HOLD_STATUS_ACTIVE)

    def match(
        self,
        *,
        raw_query: str,
        mine_domain: str,
        eval_utc: str,
        flame_grade: str,
        normalized_query: str = "",
    ) -> HoldVerdict:
        """Return the holds matching a live query under its evaluation timestamp."""
        try:
            eval_dt = parse_to_utc(eval_utc)
        except Exception:
            eval_dt = datetime.now(timezone.utc)
        matched: list[RecommendationHold] = []
        with self._lock:
            holds = tuple(self._holds)
        for hold in holds:
            if hold.status != HOLD_STATUS_ACTIVE:
                continue
            if hold.mine_domains and mine_domain not in hold.mine_domains:
                continue
            if hold.valid_start_utc:
                try:
                    if eval_dt < parse_to_utc(hold.valid_start_utc):
                        continue
                except Exception:
                    pass
            if hold.valid_end_utc:
                try:
                    if eval_dt >= parse_to_utc(hold.valid_end_utc):
                        continue
                except Exception:
                    pass
            if hold.scope_type == HOLD_SCOPE_ALIAS_TERM:
                if any(
                    term_matches_query(term, raw_query, normalized_query)
                    for term in hold.match_terms
                ):
                    matched.append(hold)
            elif hold.scope_type == HOLD_SCOPE_WINDOW_GRADE_DELTA:
                if hold.affected_grades:
                    if flame_grade in hold.affected_grades:
                        matched.append(hold)
                elif hold.match_terms:
                    if any(
                        term_matches_query(term, raw_query, normalized_query)
                        for term in hold.match_terms
                    ):
                        matched.append(hold)
                else:
                    # Bounded coverage-vacuum hold for one domain/time interval.
                    matched.append(hold)
        verdict = HoldVerdict(
            held=bool(matched),
            status=RECOMMENDATION_STATUS_SUSPENDED if matched else RECOMMENDATION_STATUS_RECOMMENDABLE,
            evaluated_utc=format_utc_iso(eval_dt),
            matched_holds=tuple(matched),
        )
        return verdict


class RollbackTicketRepository:
    """SQLite persistence for rollback tickets and the recommendation-hold registry."""

    def __init__(self, store: BeltSqliteStore) -> None:
        self.store = store

    def save_ticket(self, ticket: RollbackTicket) -> None:
        with self.store.begin_immediate() as conn:
            conn.execute(
                """
                INSERT INTO rollback_tickets (
                    ticket_id, ticket_json, from_version, target_version,
                    active_version, config_hash, author, issued_utc
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(ticket_id) DO UPDATE SET
                    ticket_json = excluded.ticket_json,
                    from_version = excluded.from_version,
                    target_version = excluded.target_version,
                    active_version = excluded.active_version,
                    config_hash = excluded.config_hash,
                    author = excluded.author,
                    issued_utc = excluded.issued_utc;
                """,
                (
                    ticket.ticket_id,
                    json.dumps(ticket.to_dict(), ensure_ascii=False, sort_keys=True),
                    ticket.from_version,
                    ticket.target_version,
                    ticket.active_version,
                    ticket.config_hash,
                    ticket.author,
                    ticket.issued_utc,
                ),
            )
            conn.execute("DELETE FROM recommendation_holds WHERE ticket_id = ?;", (ticket.ticket_id,))
            for hold in ticket.recommendation_holds:
                conn.execute(
                    """
                    INSERT INTO recommendation_holds (
                        hold_id, ticket_id, hold_key, scope_type, reason_code, status,
                        mine_domains_json, match_terms_json, affected_grades_json,
                        valid_start_utc, valid_end_utc, source_window_id, source_alias_src,
                        created_utc, lifted_utc, lift_reason
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, NULL);
                    """,
                    (
                        hold.hold_id,
                        hold.ticket_id or ticket.ticket_id,
                        hold.hold_key,
                        hold.scope_type,
                        hold.reason_code,
                        hold.status,
                        json.dumps(list(hold.mine_domains), ensure_ascii=False),
                        json.dumps(list(hold.match_terms), ensure_ascii=False),
                        json.dumps(list(hold.affected_grades), ensure_ascii=False),
                        hold.valid_start_utc,
                        hold.valid_end_utc,
                        hold.source_window_id,
                        hold.source_alias_src,
                        hold.created_utc or ticket.issued_utc,
                    ),
                )

    def list_tickets(self, limit: int = 20) -> list[dict[str, Any]]:
        if limit < 1:
            raise ValueError("limit must be >= 1")
        with self.store.connection() as conn:
            rows = conn.execute(
                "SELECT ticket_json FROM rollback_tickets ORDER BY rowid DESC LIMIT ?;",
                (limit,),
            ).fetchall()
        return [json.loads(r["ticket_json"]) for r in rows]

    def get_ticket(self, ticket_id: str) -> dict[str, Any] | None:
        with self.store.connection() as conn:
            row = conn.execute(
                "SELECT ticket_json FROM rollback_tickets WHERE ticket_id = ?;",
                (ticket_id,),
            ).fetchone()
        return json.loads(row["ticket_json"]) if row else None

    def list_active_holds(self) -> tuple[RecommendationHold, ...]:
        with self.store.connection() as conn:
            rows = conn.execute(
                "SELECT * FROM recommendation_holds WHERE status = ? ORDER BY created_utc ASC, hold_id ASC;",
                (HOLD_STATUS_ACTIVE,),
            ).fetchall()
        return tuple(self._row_to_hold(r) for r in rows)

    def lift_hold(self, hold_id: str, reason: str = "manual_lift") -> bool:
        with self.store.begin_immediate() as conn:
            cursor = conn.execute(
                "UPDATE recommendation_holds SET status = ?, lifted_utc = ?, lift_reason = ? "
                "WHERE hold_id = ? AND status = ?;",
                (HOLD_STATUS_LIFTED, utc_now_iso(), reason, hold_id, HOLD_STATUS_ACTIVE),
            )
            return int(cursor.rowcount or 0) > 0

    @staticmethod
    def _row_to_hold(r: Any) -> RecommendationHold:
        return RecommendationHold(
            hold_id=str(r["hold_id"]),
            hold_key=str(r["hold_key"]),
            scope_type=str(r["scope_type"]),
            reason_code=str(r["reason_code"]),
            title="",
            detail="",
            ticket_id=str(r["ticket_id"]),
            mine_domains=tuple(json.loads(r["mine_domains_json"])),
            match_terms=tuple(json.loads(r["match_terms_json"])),
            affected_grades=tuple(json.loads(r["affected_grades_json"])),
            valid_start_utc=r["valid_start_utc"],
            valid_end_utc=r["valid_end_utc"],
            source_window_id=r["source_window_id"],
            source_alias_src=r["source_alias_src"],
            status=str(r["status"]),
            created_utc=str(r["created_utc"]),
        )
