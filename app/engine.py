"""Placement engine for re-used voice-over recordings.

Rules implemented here:

* A recording sits at the film time its source time maps to inside a shot:
  ``film_in + (src_start - src_in)``.  Its whole source range must be inside
  that shot's source range, so it always finishes inside the shot.
* Only shots cut from the same material are candidates.
* Placements must not overlap dialogue intervals in the shot's film range,
  nor any other placement.
* A recording is used at most once, even when the same material was cut in
  several times.
* Confirmed pairings are fixed to their shot.  If the current cut makes one
  impossible (shot gone, material changed, range shrunk, dialogue or another
  confirmed take now on top), the plan is paused: confirmed pairings are kept,
  conflicts are reported, and no new schedule is issued.
* Among the remaining recordings, the engine maximises how many are reused.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Iterable


@dataclass(frozen=True)
class Shot:
    id: int
    shot_no: str
    material_no: str
    src_in_ms: int
    src_out_ms: int
    film_in_ms: int

    @property
    def src_dur_ms(self) -> int:
        return self.src_out_ms - self.src_in_ms

    @property
    def film_out_ms(self) -> int:
        return self.film_in_ms + self.src_dur_ms


@dataclass(frozen=True)
class Span:
    start: int
    end: int


@dataclass(frozen=True)
class Slot:
    recording_id: int
    rec_seq: int
    shot: Shot
    start: int
    end: int


def overlaps(a: Span, b: Span) -> bool:
    return a.start < b.end and b.start < a.end


def make_shots(rows: Iterable[dict[str, Any]]) -> list[Shot]:
    shots = [
        Shot(
            id=int(r["id"]),
            shot_no=r["shot_no"],
            material_no=r["material_no"],
            src_in_ms=int(r["src_in_ms"]),
            src_out_ms=int(r["src_out_ms"]),
            film_in_ms=int(r["film_in_ms"]),
        )
        for r in rows
        if r.get("active", 1)
    ]
    shots.sort(key=lambda s: (s.film_in_ms, s.id))
    return shots


def line_spans(lines: Iterable[dict[str, Any]], shots: Iterable[Shot]) -> list[Span]:
    """Dialogue intervals clipped to each shot's film range."""
    spans: list[Span] = []
    for line in lines:
        start, end = int(line["start_ms"]), int(line["end_ms"])
        for shot in shots:
            lo = max(start, shot.film_in_ms)
            hi = min(end, shot.film_out_ms)
            if lo < hi:
                spans.append(Span(lo, hi))
    return spans


def candidate_slots(
    rec: dict[str, Any], shots: Iterable[Shot]
) -> list[Slot]:
    src_start = int(rec["src_start_ms"])
    src_end = src_start + int(rec["duration_ms"])
    slots: list[Slot] = []
    for shot in shots:
        if shot.material_no != rec["material_no"]:
            continue
        if not (shot.src_in_ms <= src_start and src_end <= shot.src_out_ms):
            continue
        offset = src_start - shot.src_in_ms
        slots.append(
            Slot(
                recording_id=int(rec["id"]),
                rec_seq=int(rec["seq"]),
                shot=shot,
                start=shot.film_in_ms + offset,
                end=shot.film_in_ms + offset + int(rec["duration_ms"]),
            )
        )
    return slots


def _slot_span(slot: Slot) -> Span:
    return Span(slot.start, slot.end)


def _free(slot: Slot, occupied: Iterable[Span], dialogue: Iterable[Span]) -> bool:
    span = _slot_span(slot)
    return not any(overlaps(span, other) for other in occupied) and not any(
        overlaps(span, line) for line in dialogue
    )


@dataclass(frozen=True)
class _State:
    """One Pareto-optimal partial schedule for a subset of recordings."""

    finish: int
    start_sum: int
    parent: "_State | None"
    rec_id: int | None
    slot: Slot | None


def _maximise(
    recordings: list[dict[str, Any]],
    candidates: dict[int, list[Slot]],
    blocked_fixed: list[Span],
    dialogue: list[Span],
) -> dict[int, Slot]:
    """Pick a maximum-cardinality set of non-overlapping candidate slots.

    Exact DP over the subset of recordings already placed.  Each subset keeps
    a Pareto frontier of ``(finish, start_sum)`` schedules: one that finishes
    later and starts later than another can never do better, so only the
    frontier needs carrying.  Slots are appended in start order and any
    feasible set sorts that way, so nothing is missed.

    There are at most ``2**12`` subsets, so the search cannot blow up, and the
    answer is provably optimal rather than greedy.

    Each recording contributes at most one slot; slots that hit dialogue or a
    confirmed take are removed up front.  Ties prefer the smaller total start,
    then the earlier finish.
    """
    order = sorted(recordings, key=lambda r: (int(r["seq"]), int(r["id"])))
    choices: list[list[Slot]] = [
        sorted(
            (s for s in candidates[int(r["id"])] if _free(s, blocked_fixed, dialogue)),
            key=lambda s: (s.start, s.end, s.shot.id),
        )
        for r in order
    ]
    n = len(order)
    if n == 0:
        return {}

    empty = _State(0, 0, None, None, None)
    dp: list[list[_State]] = [[] for _ in range(1 << n)]
    dp[0] = [empty]

    for mask in range(1 << n):
        for state in dp[mask]:
            for rec_i in range(n):
                if mask >> rec_i & 1:
                    continue
                nxt = mask | (1 << rec_i)
                frontier = dp[nxt]
                for slot in choices[rec_i]:
                    if slot.start < state.finish:
                        continue
                    finish = slot.end
                    start_sum = state.start_sum + slot.start
                    if any(
                        e.finish <= finish and e.start_sum <= start_sum for e in frontier
                    ):
                        continue
                    frontier[:] = [
                        e
                        for e in frontier
                        if not (finish <= e.finish and start_sum <= e.start_sum)
                    ]
                    frontier.append(
                        _State(finish, start_sum, state, int(order[rec_i]["id"]), slot)
                    )

    best: _State | None = None
    best_key: tuple | None = None
    for mask in range(1 << n):
        for state in dp[mask]:
            key = (-mask.bit_count(), state.start_sum, state.finish, mask)
            if best_key is None or key < best_key:
                best, best_key = state, key
    assert best is not None

    chosen: dict[int, Slot] = {}
    state: _State | None = best
    while state is not None and state.rec_id is not None:
        chosen[state.rec_id] = state.slot
        state = state.parent
    return chosen


def _blockers(
    slots: Iterable[Slot], fixed: list[Span], dialogue: list[Span]
) -> tuple[int, set[str]]:
    """Count viable slots and the kinds of obstruction for available ones."""
    viable = 0
    kinds: set[str] = set()
    for slot in slots:
        span = _slot_span(slot)
        hit_line = any(overlaps(span, line) for line in dialogue)
        hit_fixed = any(overlaps(span, other) for other in fixed)
        if hit_line:
            kinds.add("dialogue")
        if hit_fixed:
            kinds.add("confirmed")
        if not hit_line and not hit_fixed:
            viable += 1
    return viable, kinds


def build_plan(track: dict[str, Any]) -> dict[str, Any]:
    shots = make_shots(track["shots"])
    shots_by_id = {s.id: s for s in shots}
    recordings = sorted(track["recordings"], key=lambda r: (int(r["seq"]), int(r["id"])))
    dialogue = line_spans(track["lines"], shots)

    conflicts: list[dict[str, Any]] = []
    confirmed_slots: dict[int, Slot] = {}
    confirmed_ids: set[int] = set()
    fixed_spans: list[Span] = []

    # --- Confirmed pairings are pinned first -------------------------------
    for rec in recordings:
        shot_id = rec.get("confirmed_shot_id")
        if shot_id is None:
            continue
        rec_id = int(rec["id"])
        confirmed_ids.add(rec_id)
        label = rec["label"]
        shot = shots_by_id.get(int(shot_id))
        if shot is None:
            conflicts.append(
                {
                    "type": "shot_missing",
                    "recording_ids": [rec_id],
                    "shot_id": int(shot_id),
                    "message": f"录音 {label} 确认的镜头已不在新片中",
                }
            )
            continue
        if shot.material_no != rec["material_no"]:
            conflicts.append(
                {
                    "type": "material_mismatch",
                    "recording_ids": [rec_id],
                    "shot_id": shot.id,
                    "message": (
                        f"录音 {label} 的素材 {rec['material_no']} 与镜头 "
                        f"{shot.shot_no} 现用素材 {shot.material_no} 不一致"
                    ),
                }
            )
            continue
        src_start = int(rec["src_start_ms"])
        src_end = src_start + int(rec["duration_ms"])
        if not (shot.src_in_ms <= src_start and src_end <= shot.src_out_ms):
            conflicts.append(
                {
                    "type": "out_of_shot_range",
                    "recording_ids": [rec_id],
                    "shot_id": shot.id,
                    "message": (
                        f"录音 {label} 源区间 [{src_start}, {src_end}) 不再完整落在镜头 "
                        f"{shot.shot_no} 源区间 [{shot.src_in_ms}, {shot.src_out_ms}) 内"
                    ),
                }
            )
            continue
        offset = src_start - shot.src_in_ms
        slot = Slot(
            recording_id=rec_id,
            rec_seq=int(rec["seq"]),
            shot=shot,
            start=shot.film_in_ms + offset,
            end=shot.film_in_ms + offset + int(rec["duration_ms"]),
        )
        span = _slot_span(slot)
        hit_lines = [line for line in dialogue if overlaps(span, line)]
        if hit_lines:
            conflicts.append(
                {
                    "type": "dialogue_overlap",
                    "recording_ids": [rec_id],
                    "shot_id": shot.id,
                    "message": (
                        f"录音 {label} 在镜头 {shot.shot_no} 的片中区间 "
                        f"[{slot.start}, {slot.end}) 与台词冲突"
                    ),
                }
            )
            continue
        clash = [
            other_id
            for other_id, other in confirmed_slots.items()
            if overlaps(span, _slot_span(other))
        ]
        if clash:
            conflicts.append(
                {
                    "type": "confirmed_overlap",
                    "recording_ids": [rec_id, *clash],
                    "shot_id": shot.id,
                    "message": (
                        f"录音 {label} 的片中区间 [{slot.start}, {slot.end}) 与已确认录音 "
                        + "、".join(str(c) for c in clash)
                        + " 重叠"
                    ),
                }
            )
            continue
        confirmed_slots[rec_id] = slot
        fixed_spans.append(span)

    if conflicts:
        return {
            "track_id": int(track["id"]),
            "status": "paused",
            "shot_count": len(shots),
            "recording_count": len(recordings),
            "placed_count": 0,
            "confirmed_count": len(confirmed_ids),
            "placed_total_ms": 0,
            "placements": [],
            "unplaced": [],
            "conflicts": conflicts,
        }

    # --- Free recordings: maximise reuse -----------------------------------
    candidates = {
        int(rec["id"]): candidate_slots(rec, shots) for rec in recordings
    }
    pool = [rec for rec in recordings if int(rec["id"]) not in confirmed_ids]
    chosen = _maximise(pool, candidates, fixed_spans, dialogue)

    placements: list[dict[str, Any]] = []
    for rec_id, slot in confirmed_slots.items():
        rec = next(r for r in recordings if int(r["id"]) == rec_id)
        placements.append(_placement(rec_id, rec, slot, True))
    for rec_id, slot in chosen.items():
        rec = next(r for r in recordings if int(r["id"]) == rec_id)
        placements.append(_placement(rec_id, rec, slot, False))
    placements.sort(key=lambda p: (p["film_start_ms"], p["recording_id"]))

    used_ids = confirmed_ids | set(chosen)
    unplaced: list[dict[str, Any]] = []
    for rec in recordings:
        rec_id = int(rec["id"])
        if rec_id in used_ids:
            continue
        unplaced.append(
            _unplaced(rec, candidates[rec_id], fixed_spans, dialogue, shots)
        )

    return {
        "track_id": int(track["id"]),
        "status": "ready",
        "shot_count": len(shots),
        "recording_count": len(recordings),
        "placed_count": len(placements),
        "confirmed_count": len(confirmed_ids),
        "placed_total_ms": sum(p["film_end_ms"] - p["film_start_ms"] for p in placements),
        "placements": placements,
        "unplaced": unplaced,
        "conflicts": [],
    }


def _placement(
    rec_id: int, rec: dict[str, Any], slot: Slot, confirmed: bool
) -> dict[str, Any]:
    return {
        "recording_id": rec_id,
        "label": rec["label"],
        "shot_id": slot.shot.id,
        "shot_no": slot.shot.shot_no,
        "film_start_ms": slot.start,
        "film_end_ms": slot.end,
        "src_start_ms": int(rec["src_start_ms"]),
        "src_end_ms": int(rec["src_start_ms"]) + int(rec["duration_ms"]),
        "confirmed": confirmed,
    }


def _unplaced(
    rec: dict[str, Any],
    slots: list[Slot],
    fixed: list[Span],
    dialogue: list[Span],
    shots: list[Shot],
) -> dict[str, Any]:
    rec_id = int(rec["id"])
    src_start = int(rec["src_start_ms"])
    src_end = src_start + int(rec["duration_ms"])
    if not slots:
        same_material = [s for s in shots if s.material_no == rec["material_no"]]
        if not same_material:
            detail = f"素材 {rec['material_no']} 未剪入新片"
        else:
            detail = (
                f"源区间 [{src_start}, {src_end}) 未完整落在任何 {rec['material_no']} "
                "镜头的源区间内"
            )
        return {
            "recording_id": rec_id,
            "label": rec["label"],
            "reason": "no_matching_shot",
            "detail": detail,
        }

    viable, kinds = _blockers(slots, fixed, dialogue)
    if viable == 0 and "confirmed" in kinds and "dialogue" not in kinds:
        reason = "blocked_by_confirmed"
        detail = "所有可用镜位都被已确认录音占用"
    elif viable == 0 and "dialogue" in kinds:
        reason = "blocked_by_dialogue"
        detail = "所有可用镜位都与台词冲突"
    else:
        reason = "no_free_slot"
        detail = "可用镜位已让给其他可复用录音，再排会减少总复用条数"
    return {
        "recording_id": rec_id,
        "label": rec["label"],
        "reason": reason,
        "detail": detail,
    }
