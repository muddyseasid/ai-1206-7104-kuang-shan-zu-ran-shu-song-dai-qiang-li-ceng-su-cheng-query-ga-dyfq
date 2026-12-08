"""Underground antistatic/FR gate with UTC half-open window evaluation & overlap detection."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from conveyor_belt_query.antistatic_gate.contracts import (
    ACTION_ALLOW,
    ACTION_BLOCK,
    ACTION_DOWNGRADE_REJECTED,
    DEFAULT_UNDERGROUND_MAX_OHM,
    UNDERGROUND_GASSY_DOMAINS,
    VALID_WINDOW_KINDS,
    WINDOW_KIND_REGULAR,
    PolicyWindowTimestampError,
    SafetyGateDecision,
    SafetyPolicyWindow,
    SafetyWindowPublishError,
    WindowConflict,
)
from conveyor_belt_query.ply_strength_norm.contracts import (
    CARCASS_STEEL_CORD,
    GRADE_GB_ORDINARY,
    GRADE_MT914,
    GRADE_UNSPECIFIED,
    NormalizedBeltSpec,
)


def parse_to_utc(ts_text: str) -> datetime:
    """Parse an ISO-8601 timestamp with timezone offset or Z into canonical UTC."""
    if not isinstance(ts_text, str) or not ts_text.strip():
        raise PolicyWindowTimestampError("Timestamp must be a non-empty ISO-8601 string")
    raw = ts_text.strip()
    if raw.endswith("Z") or raw.endswith("z"):
        raw = raw[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(raw)
    except ValueError as exc:
        raise PolicyWindowTimestampError(f"Malformed ISO timestamp: {ts_text}") from exc
    if dt.tzinfo is None:
        raise PolicyWindowTimestampError(f"Timezone offset required for timestamp: {ts_text}")
    return dt.astimezone(timezone.utc)


def format_utc_iso(dt: datetime) -> str:
    """Format a UTC datetime canonically with trailing Z."""
    return dt.astimezone(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _window_mapping(raw_window: Any) -> dict[str, Any]:
    """Normalize a SafetyPolicyWindow or dict window into a plain mutable mapping."""
    if isinstance(raw_window, SafetyPolicyWindow):
        return {
            "window_id": raw_window.window_id,
            "mine_domain": raw_window.mine_domain,
            "rule_code": raw_window.rule_code,
            "max_surface_ohm": raw_window.max_surface_ohm,
            "allowed_grades": list(raw_window.allowed_grades),
            "start_utc": raw_window.start_utc,
            "end_utc": raw_window.end_utc,
            "window_kind": WINDOW_KIND_REGULAR,
            "edition_version": raw_window.edition_version,
            "priority": raw_window.priority,
        }
    if isinstance(raw_window, dict):
        return dict(raw_window)
    raise SafetyWindowPublishError(
        "Each safety window must be a JSON object",
        "SAFETY_WINDOW_INVALID_PAYLOAD",
    )


def validate_publish_windows(windows: Any) -> list[dict[str, Any]]:
    """Validate a publish-time window set and return canonical window dicts.

    Rules enforced at publish time (the request is rejected with HTTP 400 on
    violation):

    * timestamps must be explicit ISO-8601 with timezone and parse to UTC;
    * every window must satisfy the strict half-open bound ``start < end``
      (起止倒挂 rejected for both regular and temporary windows);
    * ``regular`` windows in the same ``mine_domain`` must not overlap over
      ``[start, end)`` (adjacent endpoints are allowed). Temporary prohibition
      windows may layer on top of regular windows and are adjudicated by the
      gate's priority/edition tie-break with an explicit ``WindowConflict``.
    """
    if not isinstance(windows, (list, tuple)):
        raise SafetyWindowPublishError(
            "Field 'safety_windows' must be a list of window objects",
            "SAFETY_WINDOW_INVALID_PAYLOAD",
        )

    normalized: list[dict[str, Any]] = []
    parsed: list[tuple[dict[str, Any], datetime, datetime]] = []
    seen_ids: set[str] = set()

    for index, raw_window in enumerate(windows):
        win = _window_mapping(raw_window)
        wid = str(win.get("window_id") or "").strip()
        domain = str(win.get("mine_domain") or "").strip()
        if not wid:
            raise SafetyWindowPublishError(
                f"safety_windows[{index}] is missing 'window_id'",
                "SAFETY_WINDOW_MISSING_FIELD",
                details={"index": index, "field": "window_id"},
            )
        if not domain:
            raise SafetyWindowPublishError(
                f"Window {wid} is missing 'mine_domain'",
                "SAFETY_WINDOW_MISSING_FIELD",
                window_id=wid,
                details={"field": "mine_domain"},
            )
        if wid in seen_ids:
            raise SafetyWindowPublishError(
                f"Duplicate window_id '{wid}' in publish payload",
                "SAFETY_WINDOW_DUPLICATE_ID",
                window_id=wid,
            )
        seen_ids.add(wid)

        start_text = win.get("start_utc")
        end_text = win.get("end_utc")
        if not isinstance(start_text, str) or not isinstance(end_text, str):
            raise SafetyWindowPublishError(
                f"Window {wid} requires string 'start_utc' and 'end_utc'",
                "SAFETY_WINDOW_MISSING_FIELD",
                window_id=wid,
            )
        try:
            start_dt = parse_to_utc(start_text)
            end_dt = parse_to_utc(end_text)
        except PolicyWindowTimestampError as exc:
            raise SafetyWindowPublishError(
                str(exc),
                "SAFETY_WINDOW_TIMESTAMP_INVALID",
                window_id=wid,
            ) from exc
        if end_dt <= start_dt:
            raise SafetyWindowPublishError(
                f"Window {wid} has inverted or empty bounds [{start_text}, {end_text}); "
                "start_utc must be strictly earlier than end_utc",
                "SAFETY_WINDOW_BOUNDS_INVERTED",
                window_id=wid,
                details={
                    "start_utc": format_utc_iso(start_dt),
                    "end_utc": format_utc_iso(end_dt),
                },
            )

        kind = str(win.get("window_kind") or WINDOW_KIND_REGULAR).strip().lower()
        if kind not in VALID_WINDOW_KINDS:
            raise SafetyWindowPublishError(
                f"Window {wid} has unsupported window_kind '{kind}'",
                "SAFETY_WINDOW_INVALID_KIND",
                window_id=wid,
                details={"allowed": sorted(VALID_WINDOW_KINDS)},
            )

        grades = win.get("allowed_grades", ())
        if not isinstance(grades, (list, tuple)) or not all(
            isinstance(grade, str) and grade.strip() for grade in grades
        ):
            raise SafetyWindowPublishError(
                f"Window {wid} requires 'allowed_grades' as a non-empty list of strings",
                "SAFETY_WINDOW_INVALID_GRADES",
                window_id=wid,
            )
        try:
            max_ohm = float(win.get("max_surface_ohm", DEFAULT_UNDERGROUND_MAX_OHM))
            priority = int(win.get("priority", 100))
            edition_version = int(win.get("edition_version", 1))
        except (TypeError, ValueError) as exc:
            raise SafetyWindowPublishError(
                f"Window {wid} has invalid numeric field: {exc}",
                "SAFETY_WINDOW_INVALID_NUMBER",
                window_id=wid,
            ) from exc

        canonical = {
            "window_id": wid,
            "mine_domain": domain,
            "rule_code": str(win.get("rule_code") or ""),
            "max_surface_ohm": max_ohm,
            "allowed_grades": [str(g).strip() for g in grades],
            "start_utc": start_text.strip(),
            "end_utc": end_text.strip(),
            "window_kind": kind,
            "edition_version": edition_version,
            "priority": priority,
        }
        normalized.append(canonical)
        parsed.append((canonical, start_dt, end_dt))

    for i in range(len(parsed)):
        wa, sa, ea = parsed[i]
        if wa["window_kind"] != WINDOW_KIND_REGULAR:
            continue
        for j in range(i + 1, len(parsed)):
            wb, sb, eb = parsed[j]
            if wb["window_kind"] != WINDOW_KIND_REGULAR:
                continue
            if wa["mine_domain"] != wb["mine_domain"]:
                continue
            overlap_start = max(sa, sb)
            overlap_end = min(ea, eb)
            if overlap_start < overlap_end:
                raise SafetyWindowPublishError(
                    f"Regular windows {wa['window_id']} and {wb['window_id']} overlap in "
                    f"mine_domain '{wa['mine_domain']}' over "
                    f"[{format_utc_iso(overlap_start)}, {format_utc_iso(overlap_end)}); "
                    "publish rejects overlapping regular windows in the same mining area",
                    "SAFETY_WINDOW_REGULAR_OVERLAP",
                    window_id=wa["window_id"],
                    details={
                        "mine_domain": wa["mine_domain"],
                        "window_a": wa["window_id"],
                        "window_b": wb["window_id"],
                        "overlap_start_utc": format_utc_iso(overlap_start),
                        "overlap_end_utc": format_utc_iso(overlap_end),
                    },
                )

    return normalized


class AntistaticSafetyGate:
    """Blocks unsafe non-FR or high-resistance belts under UTC [start, end) policy windows."""

    def __init__(self) -> None:
        self._active_config_hash = ""
        self._window_cache: dict[str, tuple[tuple[SafetyPolicyWindow, datetime, datetime], ...]] = {}
        self._conflict_cache: dict[str, tuple[WindowConflict, ...]] = {}
        self._invalidation_count = 0
        self._last_reason = ""

    @property
    def invalidation_count(self) -> int:
        return self._invalidation_count

    def invalidate_cache(self, new_config_hash: str, reason: str = "lexicon_update") -> int:
        """Invalidate cached compiled windows and overlap indices on lexicon changes."""
        cleared = len(self._window_cache)
        self._window_cache.clear()
        self._conflict_cache.clear()
        self._active_config_hash = new_config_hash
        self._invalidation_count += 1
        self._last_reason = reason
        return cleared

    def cache_stats(self) -> dict[str, object]:
        return {
            "active_config_hash": self._active_config_hash,
            "cached_editions": len(self._window_cache),
            "invalidation_count": self._invalidation_count,
            "last_reason": self._last_reason,
        }

    def detect_window_overlaps(
        self, windows: list[SafetyPolicyWindow] | tuple[SafetyPolicyWindow, ...]
    ) -> tuple[WindowConflict, ...]:
        """Detect same-domain overlaps over strict half-open UTC intervals [start, end)."""
        parsed: list[tuple[SafetyPolicyWindow, datetime, datetime]] = []
        for win in windows:
            start_dt = parse_to_utc(win.start_utc)
            end_dt = parse_to_utc(win.end_utc)
            if end_dt <= start_dt:
                raise PolicyWindowTimestampError(
                    f"Window {win.window_id} has invalid half-open bounds [{win.start_utc}, {win.end_utc})"
                )
            parsed.append((win, start_dt, end_dt))

        conflicts: list[WindowConflict] = []
        n = len(parsed)
        for i in range(n):
            wa, sa, ea = parsed[i]
            for j in range(i + 1, n):
                wb, sb, eb = parsed[j]
                if wa.mine_domain != wb.mine_domain:
                    continue
                ov_start = max(sa, sb)
                ov_end = min(ea, eb)
                # Strict half-open: ov_start < ov_end means non-empty overlap; adjacent endpoints do not overlap.
                if ov_start < ov_end:
                    winner = max(
                        (wa, wb),
                        key=lambda w: (w.priority, w.edition_version, w.window_id),
                    )
                    conflicts.append(
                        WindowConflict(
                            mine_domain=wa.mine_domain,
                            window_a=wa.window_id,
                            window_b=wb.window_id,
                            overlap_start_utc=format_utc_iso(ov_start),
                            overlap_end_utc=format_utc_iso(ov_end),
                            winning_window_id=winner.window_id,
                        )
                    )
        return tuple(conflicts)

    def _compile_windows(
        self, windows: list[SafetyPolicyWindow] | tuple[SafetyPolicyWindow, ...], config_hash: str
    ) -> tuple[tuple[tuple[SafetyPolicyWindow, datetime, datetime], ...], tuple[WindowConflict, ...], bool]:
        if config_hash and self._active_config_hash and config_hash != self._active_config_hash:
            self.invalidate_cache(config_hash, reason="config_hash_drift_detected")
        elif config_hash and not self._active_config_hash:
            self._active_config_hash = config_hash

        if config_hash in self._window_cache:
            return self._window_cache[config_hash], self._conflict_cache[config_hash], True

        compiled: list[tuple[SafetyPolicyWindow, datetime, datetime]] = []
        for win in windows:
            start_dt = parse_to_utc(win.start_utc)
            end_dt = parse_to_utc(win.end_utc)
            if end_dt <= start_dt:
                raise PolicyWindowTimestampError(
                    f"Window {win.window_id} has invalid half-open bounds [{win.start_utc}, {win.end_utc})"
                )
            compiled.append((win, start_dt, end_dt))
        conflicts = self.detect_window_overlaps(windows)
        compiled_tuple = tuple(compiled)
        if config_hash:
            self._window_cache[config_hash] = compiled_tuple
            self._conflict_cache[config_hash] = conflicts
        return compiled_tuple, conflicts, False

    def evaluate(
        self,
        spec: NormalizedBeltSpec,
        mine_domain: str,
        windows: list[SafetyPolicyWindow] | tuple[SafetyPolicyWindow, ...],
        eval_timestamp: str,
        config_hash: str = "",
        surface_resistance_ohm: float | None = None,
    ) -> SafetyGateDecision:
        """Evaluate whether belt spec may be recommended into mine_domain at eval_timestamp."""
        eval_dt = parse_to_utc(eval_timestamp)
        eval_utc_str = format_utc_iso(eval_dt)
        compiled, all_conflicts, cache_hit = self._compile_windows(windows, config_hash)

        active: list[SafetyPolicyWindow] = [
            win
            for win, start_dt, end_dt in compiled
            if win.mine_domain == mine_domain and start_dt <= eval_dt < end_dt
        ]

        active_ids = {w.window_id for w in active}
        relevant_conflicts = tuple(
            c
            for c in all_conflicts
            if c.mine_domain == mine_domain and (c.window_a in active_ids or c.window_b in active_ids)
        )

        eff_resistance = (
            surface_resistance_ohm
            if surface_resistance_ohm is not None
            else spec.surface_resistance_ohm
        )
        reasons: list[str] = []
        if relevant_conflicts:
            reasons.append("OVERLAPPING_POLICY_WINDOW_DETECTED")

        if not active:
            if mine_domain in UNDERGROUND_GASSY_DOMAINS:
                reasons.append("NO_ACTIVE_POLICY_WINDOW_FAIL_CLOSED")
                return SafetyGateDecision(
                    allowed=False,
                    action=ACTION_BLOCK,
                    mine_domain=mine_domain,
                    eval_utc=eval_utc_str,
                    flame_grade=spec.flame_grade,
                    surface_resistance_ohm=eff_resistance,
                    matched_window_id=None,
                    config_hash=config_hash,
                    reason_codes=tuple(reasons),
                    conflicts=relevant_conflicts,
                    cache_hit=cache_hit,
                )
            reasons.append("NO_ACTIVE_SURFACE_WINDOW_DEFAULT_ALLOW")
            return SafetyGateDecision(
                allowed=True,
                action=ACTION_ALLOW,
                mine_domain=mine_domain,
                eval_utc=eval_utc_str,
                flame_grade=spec.flame_grade,
                surface_resistance_ohm=eff_resistance,
                matched_window_id=None,
                config_hash=config_hash,
                reason_codes=tuple(reasons),
                conflicts=relevant_conflicts,
                cache_hit=cache_hit,
            )

        selected = max(active, key=lambda w: (w.priority, w.edition_version, w.window_id))
        blocked = False
        downgraded = False

        if mine_domain in UNDERGROUND_GASSY_DOMAINS:
            if spec.is_flame_retardant is False or spec.flame_grade == GRADE_GB_ORDINARY:
                blocked = True
                downgraded = True
                reasons.append("UNDERGROUND_NON_FR_BELT_BLOCKED")
            elif spec.flame_grade == GRADE_UNSPECIFIED:
                blocked = True
                reasons.append("UNDERGROUND_UNVERIFIED_FLAME_GRADE")
            elif spec.flame_grade not in selected.allowed_grades:
                blocked = True
                downgraded = True
                reasons.append("GRADE_NOT_PERMITTED_IN_POLICY_WINDOW")

            if spec.carcass_type == CARCASS_STEEL_CORD and spec.flame_grade == GRADE_MT914:
                blocked = True
                reasons.append("STEEL_CORD_REQUIRES_MT668_NOT_MT914")

            max_ohm = min(selected.max_surface_ohm, DEFAULT_UNDERGROUND_MAX_OHM)
            if eff_resistance is not None and eff_resistance > max_ohm:
                blocked = True
                reasons.append("SURFACE_RESISTANCE_EXCEEDS_3E8_OHM")
        else:
            if spec.flame_grade not in selected.allowed_grades and spec.flame_grade != GRADE_UNSPECIFIED:
                blocked = True
                reasons.append("GRADE_OUTSIDE_SURFACE_WINDOW")
            if eff_resistance is not None and eff_resistance > selected.max_surface_ohm:
                blocked = True
                reasons.append("SURFACE_RESISTANCE_EXCEEDS_WINDOW_LIMIT")

        if not blocked:
            reasons.append("ANTISTATIC_AND_FR_COMPLIANT")
            action = ACTION_ALLOW
        elif downgraded:
            action = ACTION_DOWNGRADE_REJECTED
        else:
            action = ACTION_BLOCK

        return SafetyGateDecision(
            allowed=not blocked,
            action=action,
            mine_domain=mine_domain,
            eval_utc=eval_utc_str,
            flame_grade=spec.flame_grade,
            surface_resistance_ohm=eff_resistance,
            matched_window_id=selected.window_id,
            config_hash=config_hash,
            reason_codes=tuple(dict.fromkeys(reasons)),
            conflicts=relevant_conflicts,
            cache_hit=cache_hit,
        )
