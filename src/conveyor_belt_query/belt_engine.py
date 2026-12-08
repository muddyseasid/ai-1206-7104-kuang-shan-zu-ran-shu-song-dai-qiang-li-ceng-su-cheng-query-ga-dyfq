"""Top-level orchestrator wiring the conveyor belt query modules, rollback orders, and SQLite WAL store."""

from __future__ import annotations

import json
import os
import threading
from pathlib import Path
from typing import Any, Sequence

from conveyor_belt_query.antistatic_gate import (
    UNDERGROUND_GASSY_DOMAINS,
    AntistaticSafetyGate,
    SafetyPolicyWindow,
)
from conveyor_belt_query.belt_rank_cal import BeltRankCalibrator
from conveyor_belt_query.belt_receipt_log import BeltReceiptLogger
from conveyor_belt_query.belt_sqlite_store import BeltSqliteStore, utc_now_iso
from conveyor_belt_query.belt_term_lexer import BeltTermLexer
from conveyor_belt_query.conveyor_recall_probe import ConveyorRecallProbe
from conveyor_belt_query.cover_lexicon_hub import CoverLexiconHub
from conveyor_belt_query.ply_strength_norm import CARCASS_UNKNOWN, PlyStrengthNormalizer
from conveyor_belt_query.rollback_ticket import (
    RecommendationHoldRegistry,
    RollbackTicketRepository,
    build_rollback_ticket,
)
from conveyor_belt_query.rubber_alias_tree import AliasEdge, RubberAliasTreeEngine


def _default_project_root() -> Path:
    return Path(__file__).resolve().parents[2]


def _load_json(path: Path) -> Any:
    with path.open("r", encoding="utf-8") as handle:
        return json.load(handle)


def _to_alias_edges(raw_aliases: Sequence[dict[str, Any]]) -> list[AliasEdge]:
    edges: list[AliasEdge] = []
    for item in raw_aliases:
        edges.append(
            AliasEdge(
                src=str(item["src"]),
                dst=str(item["dst"]),
                weight=float(item.get("weight", 0.9)),
                safety_class=str(item.get("safety_class", "MT914")),
                category=str(item.get("category", "carcass")),
            )
        )
    return edges


def _to_safety_windows(raw_windows: Sequence[dict[str, Any]]) -> list[SafetyPolicyWindow]:
    windows: list[SafetyPolicyWindow] = []
    for item in raw_windows:
        windows.append(
            SafetyPolicyWindow(
                window_id=str(item["window_id"]),
                mine_domain=str(item["mine_domain"]),
                rule_code=str(item["rule_code"]),
                max_surface_ohm=float(item["max_surface_ohm"]),
                allowed_grades=tuple(str(g) for g in item.get("allowed_grades", ())),
                start_utc=str(item["start_utc"]),
                end_utc=str(item["end_utc"]),
                edition_version=int(item.get("edition_version", 1)),
                priority=int(item.get("priority", 100)),
            )
        )
    return windows


class ConveyorBeltEngine:
    """Coordinates query lexing, normalization, rewriting, gating, calibration, and audit."""

    def __init__(
        self,
        db_path: str | Path = ":memory:",
        config_dir: str | Path | None = None,
        sample_data_dir: str | Path | None = None,
    ) -> None:
        root = _default_project_root()
        self.config_dir = Path(config_dir or os.environ.get("BELT_CONFIG_DIR") or (root / "configs"))
        self.sample_data_dir = Path(sample_data_dir or (root / "sample_data"))

        self.store = BeltSqliteStore(db_path)
        self.lexer = BeltTermLexer()
        self.normalizer = PlyStrengthNormalizer()
        self.alias_tree = RubberAliasTreeEngine()
        self.safety_gate = AntistaticSafetyGate()
        self.policy_cfg = _load_json(self.config_dir / "belt_safety_policy.json")
        self.seed_cfg = _load_json(self.config_dir / "cover_lexicon_seed.json")

        self.calibrator = BeltRankCalibrator(
            temperature=float(self.policy_cfg.get("temperature_default", 1.15)),
            ood_energy_threshold=float(self.policy_cfg.get("ood_energy_threshold", -1.2)),
            min_confidence=float(self.policy_cfg.get("min_calibrated_confidence", 0.25)),
        )
        self.lexicon_hub = CoverLexiconHub(self.store)
        self.receipt_log = BeltReceiptLogger(self.store)
        self.recall_probe = ConveyorRecallProbe()

        # Rollback orders (回滚单) and the targeted recommendation-hold registry.
        self.rollback_ticket_repo = RollbackTicketRepository(self.store)
        self.recommendation_holds = RecommendationHoldRegistry()
        self.recommendation_holds.load(self.rollback_ticket_repo.list_active_holds())

        # Serializes config transitions (publish/rollback) against whole retrieval
        # pipelines so a concurrent rewrite never observes a half-switched config.
        self._config_lock = threading.RLock()

        # Wire downstream cache invalidation broadcast from cover_lexicon_hub.
        self.lexicon_hub.register_subscriber(
            "rubber_alias_tree",
            lambda ev: self.alias_tree.invalidate_cache(ev.new_config_hash, ev.reason),
        )
        self.lexicon_hub.register_subscriber(
            "antistatic_gate",
            lambda ev: self.safety_gate.invalidate_cache(ev.new_config_hash, ev.reason),
        )
        self.lexicon_hub.register_subscriber(
            "belt_receipt_log",
            lambda ev: self.receipt_log.invalidate_cache(ev.new_config_hash, ev.reason),
        )

        self.lexicon_hub.ensure_seeded(
            seed_payload=self.seed_cfg,
            safety_windows=list(self.policy_cfg.get("safety_windows", [])),
        )

    def close(self) -> None:
        self.store.close()

    def normalize_query(self, raw_query: str) -> dict[str, Any]:
        """Lex and normalize a belt query without modifying persisted state."""
        lexed = self.lexer.lex(raw_query)
        spec = self.normalizer.normalize(lexed)
        return {
            "lexed": {
                "raw_query": lexed.raw_query,
                "normalized_query": lexed.normalized_query,
                "had_bom": lexed.had_bom,
                "had_cf_controls": lexed.had_cf_controls,
                "had_nfkc_changes": lexed.had_nfkc_changes,
                "removed_controls": [
                    {
                        "codepoint": r.codepoint,
                        "category": r.category,
                        "char_span": [r.char_start, r.char_end],
                        "byte_span": [r.byte_start, r.byte_end],
                    }
                    for r in lexed.removed_controls
                ],
                "tokens": [
                    {
                        "text": t.text,
                        "kind": t.token_kind,
                        "raw_slice": t.raw_slice,
                        "char_span": [t.char_start, t.char_end],
                        "byte_span": [t.byte_start, t.byte_end],
                        "aligned": t.verify_alignment(raw_query),
                    }
                    for t in lexed.tokens
                ],
            },
            "normalized_spec": spec.to_dict(),
        }

    def check_antistatic(
        self,
        raw_query: str,
        mine_zone: str,
        surface_resistance_ohm: float | None = None,
        eval_utc: str | None = None,
    ) -> dict[str, Any]:
        """Evaluate antistatic & flame-retardant compliance for a query in mine_zone."""
        with self._config_lock:
            lexed = self.lexer.lex(raw_query)
            spec = self.normalizer.normalize(lexed)
            snapshot = self.lexicon_hub.load_active_config_snapshot()
            windows = _to_safety_windows(list(snapshot.windows))
            ts = eval_utc or utc_now_iso()
            decision = self.safety_gate.evaluate(
                spec=spec,
                mine_domain=mine_zone,
                windows=windows,
                eval_timestamp=ts,
                config_hash=snapshot.config_hash,
                surface_resistance_ohm=surface_resistance_ohm,
            )
            return {
                "edition_version": snapshot.version_num,
                "config_hash": snapshot.config_hash,
                "normalized_spec": spec.to_dict(),
                "safety_decision": decision.to_dict(),
            }

    def rewrite_query(
        self,
        raw_query: str,
        mine_zone: str = "underground_gassy",
        beam_width: int = 4,
        eval_utc: str | None = None,
        surface_resistance_ohm: float | None = None,
        temperature: float | None = None,
        logits_override: Sequence[float] | None = None,
    ) -> dict[str, Any]:
        """Run full pipeline: lex -> normalize -> safety gate -> rewrite DAG -> calibrate -> log.

        The whole request is pinned to one ``ActiveConfigSnapshot`` (and serialized
        against rollback/publish by ``_config_lock``): the alias edges, safety
        windows, gate decision, rewrite tree and audit receipt all carry the same
        ``config_hash``, so a concurrent rollback cannot mix two config versions.
        """
        with self._config_lock:
            lexed = self.lexer.lex(raw_query)
            spec = self.normalizer.normalize(lexed)
            snapshot = self.lexicon_hub.load_active_config_snapshot()
            windows = _to_safety_windows(list(snapshot.windows))
            edges = _to_alias_edges(snapshot.payload.get("aliases", []))
            ts = eval_utc or utc_now_iso()

            decision = self.safety_gate.evaluate(
                spec=spec,
                mine_domain=mine_zone,
                windows=windows,
                eval_timestamp=ts,
                config_hash=snapshot.config_hash,
                surface_resistance_ohm=surface_resistance_ohm,
            )

            # Rollback-derived targeted recommendation holds (term / grade-delta /
            # coverage-vacuum scoped), evaluated against the same pinned config.
            hold_verdict = self.recommendation_holds.match(
                raw_query=raw_query,
                normalized_query=lexed.normalized_query,
                mine_domain=mine_zone,
                eval_utc=ts,
                flame_grade=spec.flame_grade,
            )

            require_fr = mine_zone in UNDERGROUND_GASSY_DOMAINS
            rewrite_tree = self.alias_tree.build_rewrite_tree(
                tokens=[t.text for t in lexed.tokens],
                edges=edges,
                config_hash=snapshot.config_hash,
                beam_width=beam_width,
                require_flame_retardant=require_fr,
            )

            # Derive domain logits from beam rewrite scores & recognized belt spec unless overridden.
            if logits_override is not None:
                candidate_items = [
                    (f"CAND-{idx + 1}", cand.rewritten_query, float(logits_override[idx]))
                    for idx, cand in enumerate(rewrite_tree.candidates)
                    if idx < len(logits_override)
                ]
                if not candidate_items:
                    candidate_items = [
                        (f"OOD-{idx + 1}", f"item-{idx + 1}", float(val))
                        for idx, val in enumerate(logits_override)
                    ]
            else:
                spec_bonus = 2.6 if spec.carcass_type != CARCASS_UNKNOWN else -3.5
                grade_bonus = 0.8 if spec.is_flame_retardant is True else 0.0
                candidate_items = [
                    (
                        f"RW-{idx + 1}",
                        cand.rewritten_query,
                        spec_bonus + grade_bonus + cand.length_normalized_score,
                    )
                    for idx, cand in enumerate(rewrite_tree.candidates)
                ]

            rank_result = self.calibrator.calibrate_and_rank(
                candidate_items=candidate_items,
                temperature=temperature,
            )

            receipt = self.receipt_log.append_receipt(
                event_type="BELT_QUERY_REWRITE",
                config_hash=snapshot.config_hash,
                payload={
                    "normalized_query": lexed.normalized_query,
                    "mine_zone": mine_zone,
                    "spec_signature": spec.signature,
                    "safety_action": decision.action,
                    "allowed": decision.allowed,
                    "is_ood": rank_result.is_ood,
                    "top_rewrite": rank_result.candidates[0].label if rank_result.candidates else "",
                    "edition_version": snapshot.version_num,
                    "recommendation_suspended": hold_verdict.held,
                    "matched_hold_ids": [h.hold_id for h in hold_verdict.matched_holds],
                    "hold_reason_codes": list(hold_verdict.reason_codes),
                },
            )

            hold_block = hold_verdict.to_dict()
            return {
                "edition_version": snapshot.version_num,
                "config_hash": snapshot.config_hash,
                "normalized_query": lexed.normalized_query,
                "normalized_spec": spec.to_dict(),
                "safety_decision": decision.to_dict(),
                "recommendation_suspended": hold_verdict.held,
                "recommendation_hold": hold_block,
                "recommendation": hold_block,
                "rewrite_tree": rewrite_tree.to_dict(),
                "rank_calibration": rank_result.to_dict(),
                "receipt_hash": receipt.entry_hash,
                "receipt_seq": receipt.seq_no,
            }

    def get_lexicon_state(self) -> dict[str, Any]:
        """Return active cover lexicon edition, history, safety windows, and cache stats."""
        active = self.lexicon_hub.get_active_edition()
        editions = self.lexicon_hub.list_editions()
        windows = self.lexicon_hub.get_safety_windows()
        return {
            "active_edition": active.to_dict(),
            "edition_history": [ed.to_dict() for ed in editions],
            "safety_window_count": len(windows),
            "safety_windows": windows,
            "rollback_tickets": self.rollback_ticket_repo.list_tickets(limit=10),
            "active_recommendation_holds": [h.to_dict() for h in self.recommendation_holds.all_active()],
            "downstream_caches": {
                "rubber_alias_tree": self.alias_tree.cache_stats(),
                "antistatic_gate": self.safety_gate.cache_stats(),
                "belt_receipt_log": self.receipt_log.cache_stats(),
            },
        }

    def list_rollback_tickets(self, limit: int = 20) -> list[dict[str, Any]]:
        """Return persisted rollback orders (newest first)."""
        return self.rollback_ticket_repo.list_tickets(limit=limit)

    def get_rollback_ticket(self, ticket_id: str) -> dict[str, Any] | None:
        """Fetch one rollback order by ticket id."""
        return self.rollback_ticket_repo.get_ticket(ticket_id)

    def list_active_recommendation_holds(self) -> list[dict[str, Any]]:
        """Return the currently enforced targeted recommendation holds."""
        return [h.to_dict() for h in self.recommendation_holds.all_active()]

    def publish_lexicon(
        self,
        expected_version: int,
        payload: dict[str, Any],
        author: str,
        note: str = "",
        edition_tag: str | None = None,
        safety_windows: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """Publish a new cover lexicon edition, invalidate downstream caches, and log receipt."""
        with self._config_lock:
            transition = self.lexicon_hub.publish_edition(
                expected_version=expected_version,
                payload=payload,
                author=author,
                note=note,
                edition_tag=edition_tag,
                safety_windows=safety_windows,
            )
            receipt = self.receipt_log.append_receipt(
                event_type="LEXICON_PUBLISH",
                config_hash=transition.edition.config_hash,
                payload={
                    "previous_version": transition.previous_version,
                    "new_version": transition.edition.version_num,
                    "edition_tag": transition.edition.edition_tag,
                    "invalidated_modules": list(transition.invalidated_modules),
                    "author": author,
                },
            )
            out = transition.to_dict()
            out["receipt_hash"] = receipt.entry_hash
            return out

    def rollback_lexicon(
        self,
        expected_version: int,
        target_version: int,
        author: str,
        note: str = "",
        assessment_utc: str | None = None,
    ) -> dict[str, Any]:
        """Roll back to target_version, restore its regular windows, issue a rollback ticket.

        The returned ``rollback_ticket`` explains the effective safety windows and the
        alias/window diff that changes retrieval results, and carries the targeted
        recommendation-hold plan for searches that must be suspended after rollback.
        """
        with self._config_lock:
            transition = self.lexicon_hub.rollback_edition(
                expected_version=expected_version,
                target_version=target_version,
                author=author,
                note=note,
            )

            from_record = self.lexicon_hub.get_edition(transition.previous_version)
            target_record = self.lexicon_hub.get_edition(target_version)
            from_windows = self.lexicon_hub.get_edition_windows(transition.previous_version)
            target_windows = self.lexicon_hub.get_edition_windows(target_version)

            ticket = build_rollback_ticket(
                author=author,
                note=note,
                from_record=from_record,
                target_record=target_record,
                active_record=transition.edition,
                from_windows=from_windows,
                target_windows=target_windows,
                assessment_utc=assessment_utc,
            )
            self.rollback_ticket_repo.save_ticket(ticket)
            self.recommendation_holds.add(ticket.recommendation_holds)

            receipt = self.receipt_log.append_receipt(
                event_type="LEXICON_ROLLBACK",
                config_hash=transition.edition.config_hash,
                payload={
                    "previous_version": transition.previous_version,
                    "new_version": transition.edition.version_num,
                    "target_version": target_version,
                    "edition_tag": transition.edition.edition_tag,
                    "invalidated_modules": list(transition.invalidated_modules),
                    "author": author,
                    "ticket_id": ticket.ticket_id,
                    "hold_count": len(ticket.recommendation_holds),
                    "suspended_search_terms": list(ticket.suspended_search_terms),
                    "effective_window_ids": [w["window_id"] for w in ticket.effective_safety_windows],
                },
            )
            out = transition.to_dict()
            out["receipt_hash"] = receipt.entry_hash
            ticket_dict = ticket.to_dict()
            out["rollback_ticket"] = ticket_dict
            # Semantic alias for callers that refer to the artifact as a rollback order (回滚单).
            out["rollback_order"] = ticket_dict
            return out

    def run_probe(
        self,
        cases: Sequence[dict[str, Any]] | None = None,
        k: int = 5,
    ) -> dict[str, Any]:
        """Execute offline MRR/NDCG@k/Recall@k evaluation probe."""
        eval_cases = (
            list(cases)
            if cases is not None
            else _load_json(self.sample_data_dir / "belt_eval_cases.json")
        )
        report = self.recall_probe.evaluate_cases(eval_cases, k=k)
        active = self.lexicon_hub.get_active_edition()
        receipt = self.receipt_log.append_receipt(
            event_type="OFFLINE_RECALL_PROBE",
            config_hash=active.config_hash,
            payload={
                "k": k,
                "valid_queries": report.valid_queries,
                "empty_positive_queries": report.empty_positive_queries,
                "rewritten_mrr": round(report.rewritten_mrr, 6),
                "rewritten_ndcg_at_k": round(report.rewritten_ndcg_at_k, 6),
            },
        )
        out = report.to_dict()
        out["receipt_hash"] = receipt.entry_hash
        return out

    def get_receipt_chain(
        self,
        limit: int = 100,
        export_path: str | Path | None = None,
    ) -> dict[str, Any]:
        """Return receipt entries, SHA-256 chain verification, and optional atomic export."""
        active = self.lexicon_hub.get_active_edition()
        summary = self.receipt_log.get_summary(active.config_hash)
        entries = self.receipt_log.list_receipts(limit=limit)
        exported_to = None
        if export_path is not None:
            exported_to = str(self.receipt_log.export_atomic_json(export_path, active.config_hash))
        return {
            "summary": summary.to_dict(),
            "entries": [e.to_dict() for e in entries],
            "exported_to": exported_to,
        }

    def run_demo(self) -> dict[str, Any]:
        """Execute standard operational scenario across all 8 modules."""
        rewrite_ok = self.rewrite_query(
            raw_query="６层ＮＮ２００阻燃输送带 6+4㎜",
            mine_zone="underground_gassy",
            surface_resistance_ohm=4.5e7,
            eval_utc="2026-06-15T10:00:00Z",
        )
        blocked_non_fr = self.rewrite_query(
            raw_query="5层EP300聚酯帆布 丁苯普通胶 6+3",
            mine_zone="underground_gassy",
            surface_resistance_ohm=8.5e10,
            eval_utc="2026-06-15T10:00:00Z",
        )
        active = self.lexicon_hub.get_active_edition()
        merged_aliases = list(active.payload.get("aliases", [])) + [
            {
                "src": "高耐磨氯丁胶",
                "dst": "CR氯丁阻燃抗静电覆胶",
                "weight": 0.96,
                "safety_class": "MT914",
                "category": "cover",
            }
        ]
        published = self.publish_lexicon(
            expected_version=active.version_num,
            payload={
                "aliases": merged_aliases,
                "cover_compounds": active.payload.get("cover_compounds", {}),
            },
            author="chief-belt-engineer",
            note="Add abrasion-resistant CR cover alias",
            edition_tag="demo-v2",
        )
        rolled_back = self.rollback_lexicon(
            expected_version=published["edition"]["version_num"],
            target_version=1,
            author="chief-belt-engineer",
            note="Verify clean rollback and downstream cache invalidation",
        )
        probe = self.run_probe(k=3)
        chain = self.get_receipt_chain(limit=20)
        return {
            "mode": "demo",
            "rewrite_ok": rewrite_ok,
            "blocked_non_fr": blocked_non_fr,
            "published": published,
            "rolled_back": rolled_back,
            "probe": probe,
            "receipt_verification": chain["summary"]["verification"],
            "downstream_caches": self.get_lexicon_state()["downstream_caches"],
        }

    def run_degraded_scenarios(self) -> dict[str, Any]:
        """Execute dirty input, cycle collapse, overlap window, extreme logit, and stale lock scenarios."""
        dirty_queries = _load_json(self.sample_data_dir / "miner_queries_dirty.json")
        dirty_editions = _load_json(self.sample_data_dir / "cover_editions_dirty.json")

        query_results = []
        for item in dirty_queries:
            res = self.rewrite_query(
                raw_query=item["raw_query"],
                mine_zone=item["mine_zone"],
                surface_resistance_ohm=item.get("surface_resistance_ohm"),
                logits_override=item.get("logits_override"),
                eval_utc="2026-06-15T10:00:00Z",
            )
            lexed = self.lexer.lex(item["raw_query"])
            query_results.append(
                {
                    "case_id": item["case_id"],
                    "all_tokens_aligned": all(t.verify_alignment(item["raw_query"]) for t in lexed.tokens),
                    "had_bom": lexed.had_bom,
                    "had_cf_controls": lexed.had_cf_controls,
                    "safety_action": res["safety_decision"]["action"],
                    "is_ood": res["rank_calibration"]["is_ood"],
                    "top_rewrite": res["rewrite_tree"]["candidates"][0]["rewritten_query"],
                }
            )

        # Cyclic alias collapse + overlapping window check.
        cyclic_edges = _to_alias_edges(dirty_editions["cyclic_alias_patch"]["aliases"])
        cycle_tree = self.alias_tree.build_rewrite_tree(
            tokens=["尼龙带", "聚酯带"],
            edges=cyclic_edges,
            config_hash="dirty-cyclic-test",
            beam_width=3,
        )
        overlap_windows = _to_safety_windows(dirty_editions["overlapping_policy_windows"])
        overlaps = self.safety_gate.detect_window_overlaps(overlap_windows)

        # Stale optimistic lock rejection.
        stale_rejected = False
        stale_detail = ""
        try:
            self.lexicon_hub.publish_edition(
                expected_version=int(dirty_editions["stale_version_attempt"]["expected_version"]),
                payload=self.seed_cfg,
                author=str(dirty_editions["stale_version_attempt"]["author"]),
                note=str(dirty_editions["stale_version_attempt"]["note"]),
            )
        except Exception as exc:
            stale_rejected = True
            stale_detail = str(exc)

        # Extreme logits ±500 stability check.
        extreme = self.calibrator.calibrate_and_rank(
            candidate_items=[("EX-HI", "ST2500 MT668", 500.0), ("EX-LO", "SBR", -500.0)],
            temperature=0.5,
        )

        probe = self.run_probe(k=3)
        return {
            "mode": "degraded",
            "dirty_query_results": query_results,
            "cycles_collapsed_count": len(cycle_tree.cycles_collapsed),
            "overlapping_window_count": len(overlaps),
            "stale_version_rejected": stale_rejected,
            "stale_detail": stale_detail,
            "extreme_logit_top_prob": extreme.top_confidence,
            "extreme_logit_lse": extreme.log_sum_exp,
            "probe_empty_positive_queries": probe["empty_positive_queries"],
            "receipt_verification": self.receipt_log.verify_chain().to_dict(),
        }
