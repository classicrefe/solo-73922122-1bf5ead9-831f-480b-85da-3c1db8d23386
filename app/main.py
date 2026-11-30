"""FastAPI service: re-place reusable voice-over takes after a film re-cut."""

from __future__ import annotations

import os
import sqlite3
from contextlib import asynccontextmanager
from typing import Any, Iterator

from fastapi import Depends, FastAPI, HTTPException, Response, status

from . import db
from .engine import Span, build_plan, candidate_slots, line_spans, make_shots, overlaps
from .models import (
    BatchApplyIn,
    BatchApplyOut,
    BatchConfirmIn,
    BatchOpResultOut,
    BatchUndoIn,
    ConfirmIn,
    LineIn,
    LineOut,
    PlanOut,
    RecordingOut,
    ShotOut,
    ShotPatch,
    TrackCreate,
    TrackDetail,
    TrackSummary,
)

DB_PATH = os.environ.get("DB_PATH", "data/tracking.db")
database = db.Database(DB_PATH)

# How many times a batch may re-read its base when another edit lands between
# solving and committing.  A retry re-solves a batch of at most 24 ops, which
# is cheap; five tries keeps spurious 409s rare even under heavy contention.
_BATCH_MAX_ATTEMPTS = 5


@asynccontextmanager
async def lifespan(_: FastAPI):
    database.init()
    yield


app = FastAPI(
    title="重剪配音排轨",
    version="1.0.0",
    description=(
        "把还能用的口述影像录音按源时刻排回重剪后的新片。\n\n"
        "每条录音只会放入同素材、且其源区间完整落在镜头源区间内的镜头；"
        "落点为 `片中起点 + (录音源起点 - 镜头源入点)`，须避开台词与其他录音。"
        "在满足全部已确认搭配的前提下，最大化可复用录音条数。\n\n"
        "改动镜头（PATCH/DELETE）或台词后重新出单；确认项放不下时计划暂停并列出冲突。"
    ),
    lifespan=lifespan,
)


def get_conn() -> Iterator[sqlite3.Connection]:
    conn = database.connect()
    try:
        yield conn
    finally:
        conn.close()


def _load_track(conn: sqlite3.Connection, track_id: int) -> dict[str, Any]:
    track = db.get_track(conn, track_id)
    if track is None:
        raise HTTPException(status_code=404, detail=f"排轨 {track_id} 不存在")
    return track


def _detail(track: dict[str, Any]) -> TrackDetail:
    plan = build_plan(track)
    active = [s for s in track["shots"] if s["active"]]
    active.sort(key=lambda s: (s["film_in_ms"], s["id"]))
    return TrackDetail(
        id=track["id"],
        title=track["title"],
        created_at=track["created_at"],
        shots=[_shot_out(s) for s in active],
        lines=[
            LineOut(**{k: line[k] for k in ("id", "start_ms", "end_ms", "text")})
            for line in track["lines"]
        ],
        recordings=[_recording_out(r) for r in track["recordings"]],
        plan=PlanOut(**plan),
    )


def _shot_out(shot: dict[str, Any]) -> ShotOut:
    duration = shot["src_out_ms"] - shot["src_in_ms"]
    return ShotOut(
        id=shot["id"],
        shot_no=shot["shot_no"],
        material_no=shot["material_no"],
        src_in_ms=shot["src_in_ms"],
        src_out_ms=shot["src_out_ms"],
        film_in_ms=shot["film_in_ms"],
        film_out_ms=shot["film_in_ms"] + duration,
        seq=shot["seq"],
        active=bool(shot["active"]),
    )


def _recording_out(rec: dict[str, Any]) -> RecordingOut:
    return RecordingOut(
        id=rec["id"],
        label=rec["label"],
        material_no=rec["material_no"],
        src_start_ms=rec["src_start_ms"],
        src_end_ms=rec["src_start_ms"] + rec["duration_ms"],
        duration_ms=rec["duration_ms"],
        seq=rec["seq"],
        confirmed_shot_id=rec["confirmed_shot_id"],
    )


@app.get("/health", tags=["运维"])
def health() -> dict[str, str]:
    return {"status": "ok"}


@app.post(
    "/tracks",
    response_model=TrackDetail,
    status_code=status.HTTP_201_CREATED,
    tags=["排轨"],
    summary="录入重剪后的镜头、台词与旧录音",
)
def create_track(
    payload: TrackCreate, conn: sqlite3.Connection = Depends(get_conn)
) -> TrackDetail:
    seen: set[str] = set()
    for shot in payload.shots:
        if shot.shot_no in seen:
            raise HTTPException(status_code=422, detail=f"镜头号 {shot.shot_no} 重复")
        seen.add(shot.shot_no)
    track_id = db.insert_track(
        conn,
        payload.title,
        [s.model_dump() for s in payload.shots],
        [line.model_dump() for line in payload.lines],
        [r.model_dump() for r in payload.recordings],
    )
    return _detail(_load_track(conn, track_id))


@app.get("/tracks", response_model=list[TrackSummary], tags=["排轨"], summary="列出排轨")
def list_tracks(
    conn: sqlite3.Connection = Depends(get_conn),
) -> list[TrackSummary]:
    return [TrackSummary(**t) for t in db.list_tracks(conn)]


@app.get(
    "/tracks/{track_id}",
    response_model=TrackDetail,
    tags=["排轨"],
    summary="读取排轨与当前结果",
)
def read_track(
    track_id: int, conn: sqlite3.Connection = Depends(get_conn)
) -> TrackDetail:
    return _detail(_load_track(conn, track_id))


@app.get(
    "/tracks/{track_id}/plan",
    response_model=PlanOut,
    tags=["排轨"],
    summary="只取排轨结果",
)
def read_plan(
    track_id: int, conn: sqlite3.Connection = Depends(get_conn)
) -> PlanOut:
    return PlanOut(**build_plan(_load_track(conn, track_id)))


@app.delete(
    "/tracks/{track_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    tags=["排轨"],
    summary="删除排轨及其确认",
)
def delete_track(
    track_id: int, conn: sqlite3.Connection = Depends(get_conn)
) -> Response:
    _load_track(conn, track_id)
    with conn:
        conn.execute("DELETE FROM tracks WHERE id = ?", (track_id,))
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@app.patch(
    "/tracks/{track_id}/shots/{shot_id}",
    response_model=TrackDetail,
    tags=["剪辑改动"],
    summary="移动或修改一个镜头",
    description=(
        "可改镜头号、素材号、源入/出点与片中起点。已确认的录音不需要重排，"
        "会随原镜头的新位置/新素材重新核对；放不下则计划暂停并列出冲突。"
    ),
)
def patch_shot(
    track_id: int,
    shot_id: int,
    patch: ShotPatch,
    conn: sqlite3.Connection = Depends(get_conn),
) -> TrackDetail:
    track = _load_track(conn, track_id)
    shot = db.get_shot(conn, track_id, shot_id)
    if shot is None or not shot["active"]:
        raise HTTPException(status_code=404, detail=f"镜头 {shot_id} 不存在")

    merged = {**shot, **patch.model_dump(exclude_none=True)}
    if merged["src_out_ms"] <= merged["src_in_ms"]:
        raise HTTPException(status_code=422, detail="src_out_ms 必须大于 src_in_ms")
    clash = conn.execute(
        "SELECT 1 FROM shots WHERE track_id = ? AND shot_no = ? AND active = 1 AND id <> ?",
        (track_id, merged["shot_no"], shot_id),
    ).fetchone()
    if clash:
        raise HTTPException(status_code=409, detail=f"镜头号 {merged['shot_no']} 已被占用")
    _require_film_time_is_disjoint(conn, track_id, shot_id, merged)
    db.update_shot(
        conn,
        shot_id,
        {
            "shot_no": merged["shot_no"],
            "material_no": merged["material_no"],
            "src_in_ms": merged["src_in_ms"],
            "src_out_ms": merged["src_out_ms"],
            "film_in_ms": merged["film_in_ms"],
        },
    )
    return _detail(_load_track(conn, track_id))


def _require_film_time_is_disjoint(
    conn: sqlite3.Connection, track_id: int, shot_id: int, merged: dict[str, Any]
) -> None:
    """A shot's film range must not overlap another active shot's range.

    Recordings are located by film time, so two shots sharing film time would
    make "inside the shot" ambiguous.
    """
    duration = merged["src_out_ms"] - merged["src_in_ms"]
    new_span = Span(merged["film_in_ms"], merged["film_in_ms"] + duration)
    rows = conn.execute(
        "SELECT id, shot_no, film_in_ms, src_in_ms, src_out_ms FROM shots "
        "WHERE track_id = ? AND active = 1 AND id <> ?",
        (track_id, shot_id),
    ).fetchall()
    for row in rows:
        other = Span(
            row["film_in_ms"],
            row["film_in_ms"] + (row["src_out_ms"] - row["src_in_ms"]),
        )
        if overlaps(new_span, other):
            raise HTTPException(
                status_code=409,
                detail=(
                    f"片中区间 [{new_span.start}, {new_span.end}) 与镜头 "
                    f"{row['shot_no']} 的 [{other.start}, {other.end}) 重叠"
                ),
            )


@app.delete(
    "/tracks/{track_id}/shots/{shot_id}",
    response_model=TrackDetail,
    tags=["剪辑改动"],
    summary="把一个镜头从新片中剪掉",
    description="软删除；挂在该镜头上的确认保留，计划会以 shot_missing 暂停。",
)
def delete_shot(
    track_id: int, shot_id: int, conn: sqlite3.Connection = Depends(get_conn)
) -> TrackDetail:
    _load_track(conn, track_id)
    shot = db.get_shot(conn, track_id, shot_id)
    if shot is None or not shot["active"]:
        raise HTTPException(status_code=404, detail=f"镜头 {shot_id} 不存在")
    db.deactivate_shot(conn, shot_id)
    return _detail(_load_track(conn, track_id))


@app.post(
    "/tracks/{track_id}/shots/{shot_id}/restore",
    response_model=TrackDetail,
    tags=["剪辑改动"],
    summary="把剪掉的镜头放回新片",
    description="恢复曾用 DELETE 剪掉的镜头；若镜头号已被占用则返回 409。",
)
def restore_shot(
    track_id: int, shot_id: int, conn: sqlite3.Connection = Depends(get_conn)
) -> TrackDetail:
    _load_track(conn, track_id)
    shot = db.get_shot(conn, track_id, shot_id)
    if shot is None or shot["active"]:
        raise HTTPException(status_code=404, detail=f"被剪掉的镜头 {shot_id} 不存在")
    _require_film_time_is_disjoint(conn, track_id, shot_id, shot)
    if not db.reactivate_shot(conn, track_id, shot_id):
        raise HTTPException(status_code=409, detail=f"镜头号 {shot['shot_no']} 已被占用")
    return _detail(_load_track(conn, track_id))


@app.post(
    "/tracks/{track_id}/lines",
    response_model=TrackDetail,
    status_code=status.HTTP_201_CREATED,
    tags=["剪辑改动"],
    summary="新增一条台词区间",
)
def add_line(
    track_id: int, line: LineIn, conn: sqlite3.Connection = Depends(get_conn)
) -> TrackDetail:
    _load_track(conn, track_id)
    db.add_line(conn, track_id, line.model_dump())
    return _detail(_load_track(conn, track_id))


@app.delete(
    "/tracks/{track_id}/lines/{line_id}",
    response_model=TrackDetail,
    tags=["剪辑改动"],
    summary="删除一条台词区间",
    description="删掉挡路的台词是解除 dialogue_overlap 冲突的常用办法。",
)
def delete_line(
    track_id: int, line_id: int, conn: sqlite3.Connection = Depends(get_conn)
) -> TrackDetail:
    _load_track(conn, track_id)
    if not db.delete_line(conn, track_id, line_id):
        raise HTTPException(status_code=404, detail=f"台词 {line_id} 不存在")
    return _detail(_load_track(conn, track_id))


def _explain_confirmation(
    track: dict[str, Any], rec: dict[str, Any], shot_id: int
) -> str | None:
    """Return why a confirmation cannot be honoured right now, else None.

    Everything is read from the in-memory track snapshot, so a batch can feed
    each operation the pairings left by the ones before it.
    """
    shots = make_shots(track["shots"])
    target = next((s for s in shots if s.id == shot_id), None)
    if target is None:
        return f"镜头 {shot_id} 不在新片中"
    if target.material_no != rec["material_no"]:
        return (
            f"录音 {rec['label']} 的素材 {rec['material_no']} 与镜头 "
            f"{target.shot_no} 的素材 {target.material_no} 不一致"
        )
    slots = candidate_slots(rec, [target])
    if not slots:
        return (
            f"录音 {rec['label']} 源区间不能完整落在镜头 {target.shot_no} "
            f"源区间 [{target.src_in_ms}, {target.src_out_ms}) 内"
        )
    slot = slots[0]
    span = Span(slot.start, slot.end)
    dialogue = line_spans(track["lines"], shots)
    if any(overlaps(line, span) for line in dialogue):
        return (
            f"录音 {rec['label']} 在镜头 {target.shot_no} 的片中区间 "
            f"[{slot.start}, {slot.end}) 与台词冲突"
        )
    for other in track["recordings"]:
        other_shot_id = other["confirmed_shot_id"]
        if other_shot_id is None or other["id"] == rec["id"]:
            continue
        other_shot = next((s for s in shots if s.id == other_shot_id), None)
        if other_shot is None:
            continue
        other_slots = candidate_slots(other, [other_shot])
        if not other_slots:
            continue
        o = other_slots[0]
        if overlaps(span, Span(o.start, o.end)):
            return (
                f"录音 {rec['label']} 的片中区间 [{slot.start}, {slot.end}) 与已确认录音 "
                f"{other['label']} 的 [{o.start}, {o.end}) 重叠"
            )
    return None


@app.post(
    "/tracks/{track_id}/recordings/{recording_id}/confirm",
    response_model=TrackDetail,
    tags=["确认"],
    summary="确认某条录音固定在某个镜头",
    description="只有现在就排得下的搭配才能确认；确认后该录音随镜头移动。",
    responses={409: {"description": "当前剪辑下该搭配放不下"}},
)
def confirm_recording(
    track_id: int,
    recording_id: int,
    body: ConfirmIn,
    conn: sqlite3.Connection = Depends(get_conn),
) -> TrackDetail:
    track = _load_track(conn, track_id)
    rec = db.get_recording(conn, track_id, recording_id)
    if rec is None:
        raise HTTPException(status_code=404, detail=f"录音 {recording_id} 不存在")
    reason = _explain_confirmation(track, rec, body.shot_id)
    if reason is not None:
        raise HTTPException(status_code=409, detail=reason)
    _commit_pairing_change(conn, track_id, recording_id, body.shot_id)
    return _detail(_load_track(conn, track_id))


@app.delete(
    "/tracks/{track_id}/recordings/{recording_id}/confirmation",
    response_model=TrackDetail,
    tags=["确认"],
    summary="撤销某条录音的确认",
)
def undo_confirmation(
    track_id: int, recording_id: int, conn: sqlite3.Connection = Depends(get_conn)
) -> TrackDetail:
    _load_track(conn, track_id)
    rec = db.get_recording(conn, track_id, recording_id)
    if rec is None:
        raise HTTPException(status_code=404, detail=f"录音 {recording_id} 不存在")
    _commit_pairing_change(conn, track_id, recording_id, None)
    return _detail(_load_track(conn, track_id))


def _commit_pairing_change(
    conn: sqlite3.Connection,
    track_id: int,
    recording_id: int,
    shot_id: int | None,
    attempts: int = 5,
) -> None:
    """Write one pairing, re-validating if the track changed underneath.

    The reason the pairing is allowed was computed from a snapshot; if another
    editor changes the cut or the pairings before this write lands, the
    snapshot no longer applies.  Re-read under the write lock and re-check the
    rule (confirm) instead of blindly writing a pairing that may now clash.
    """
    for _ in range(attempts):
        track = _load_track(conn, track_id)
        snapshot = _schedule_inputs(track)
        if shot_id is not None:
            rec = next((r for r in track["recordings"] if r["id"] == recording_id), None)
            # Another editor may have removed the recording in the meantime.
            if rec is None:
                raise HTTPException(status_code=404, detail=f"录音 {recording_id} 不存在")
            reason = _explain_confirmation(track, rec, shot_id)
            if reason is not None:
                raise HTTPException(status_code=409, detail=reason)
        try:
            _apply_or_detect_moved(conn, track_id, snapshot, {recording_id: shot_id})
            return
        except _BaseMoved:
            continue
    raise HTTPException(status_code=409, detail="排轨正被其他剪辑反复改动，请重试")


@app.post(
    "/tracks/{track_id}/confirmations/batch",
    response_model=BatchApplyOut,
    tags=["确认"],
    summary="批量确认 / 撤销（只重新排轨一次）",
    description=(
        "把编辑连着做的一串确认与撤销合成一次请求，每批最多 24 笔，按列表顺序执行。\n\n"
        "* 起点是整批写入那一刻的镜头、台词与已有搭配；同一录音可在本批内多次操作。\n"
        "* 每一笔都能看到前面**成功**的改动。确认沿用单笔确认的规则"
        "（素材一致、源区间完整入镜、避开台词与其他已确认录音）。\n"
        "* 某一笔被拒只记录原因，并保留处理该笔之前的搭配，继续下一笔。\n"
        "* 全部处理完后，成功的改动在同一事务里一起落库；写库失败整批回退（500）。\n"
        "* 整批只算一次排轨：响应里的 `plan` 是提交后的最新结果。"
    ),
    responses={404: {"description": "排轨或录音/镜头不存在"}},
)
def apply_confirmation_batch(
    track_id: int,
    body: BatchApplyIn,
    conn: sqlite3.Connection = Depends(get_conn),
) -> BatchApplyOut:
    # Scheduling runs without any lock, so other editors can keep submitting
    # while this batch is solved.  The snapshot is re-checked under a write
    # transaction just before committing: if the cut or the pairings moved on
    # meanwhile, the batch is re-solved from the new base so it really starts
    # from "the moment of the write".
    for _ in range(_BATCH_MAX_ATTEMPTS):
        track = _load_track(conn, track_id)
        snapshot = _schedule_inputs(track)
        by_id = {int(r["id"]): r for r in track["recordings"]}
        original = {rec_id: rec["confirmed_shot_id"] for rec_id, rec in by_id.items()}
        working = dict(original)
        touched: list[int] = []
        results: list[BatchOpResultOut] = []

        for index, operation in enumerate(body.operations):
            if isinstance(operation, BatchConfirmIn):
                results.append(
                    _apply_batch_confirm(track, by_id, working, touched, index, operation)
                )
            else:
                results.append(
                    _apply_batch_undo(by_id, working, touched, index, operation)
                )

        changes = {
            rec_id: working[rec_id]
            for rec_id in touched
            if working[rec_id] != original[rec_id]
        }
        try:
            current = _apply_or_detect_moved(conn, track_id, snapshot, changes)
        except _BaseMoved:
            continue
        except Exception as exc:  # noqa: BLE001 - any write failure rolls back
            raise HTTPException(
                status_code=500,
                detail=f"整批写入失败，已全部回退：{exc}",
            ) from exc

        # Only one schedule pass: build the plan once, from exactly the state
        # that was committed.
        committed = {
            **current,
            "recordings": [
                {**row, "confirmed_shot_id": working[int(row["id"])]}
                for row in current["recordings"]
            ],
        }
        plan = PlanOut(**build_plan(committed))
        applied = sum(1 for r in results if r.ok)
        return BatchApplyOut(
            track_id=track_id,
            applied_count=applied,
            rejected_count=len(results) - applied,
            results=results,
            plan=plan,
        )

    raise HTTPException(
        status_code=409,
        detail="排轨在批次处理期间被其他剪辑反复改动，请重试",
    )


class _BaseMoved(Exception):
    """The cut or the stored pairings changed between solving and committing."""


def _schedule_inputs(track: dict[str, Any]) -> tuple:
    """Everything a schedule or a pairing check depends on, for the commit check.

    Confirmed shot ids are compared by value: re-confirming a take onto the
    shot it already has is not a change, so it does not force a re-solve.
    """
    shots = tuple(
        (
            int(s["id"]),
            s["shot_no"],
            s["material_no"],
            int(s["src_in_ms"]),
            int(s["src_out_ms"]),
            int(s["film_in_ms"]),
            int(s["active"]),
        )
        for s in track["shots"]
    )
    lines = tuple(
        (int(line["id"]), int(line["start_ms"]), int(line["end_ms"]))
        for line in track["lines"]
    )
    pairings = tuple(
        (int(rec["id"]), rec["confirmed_shot_id"]) for rec in track["recordings"]
    )
    return shots, lines, pairings


def _apply_or_detect_moved(
    conn: sqlite3.Connection,
    track_id: int,
    snapshot: tuple,
    changes: dict[int, int | None],
) -> dict[str, Any]:
    """Commit the changes iff the base is unchanged since the snapshot.

    Returns the freshly read track on success; raises ``_BaseMoved`` without
    writing anything if another writer got there first.
    """
    try:
        conn.execute("BEGIN IMMEDIATE")
        current = _load_track(conn, track_id)
        if _schedule_inputs(current) != snapshot:
            conn.rollback()
            raise _BaseMoved
        db.apply_confirmations(conn, changes, database.before_commit, in_transaction=True)
        return current
    except _BaseMoved:
        raise
    except BaseException:
        conn.rollback()
        raise


def _mark_touched(touched: list[int], recording_id: int) -> None:
    if recording_id not in touched:
        touched.append(recording_id)


def _apply_batch_confirm(
    track: dict[str, Any],
    by_id: dict[int, dict[str, Any]],
    working: dict[int, int | None],
    touched: list[int],
    index: int,
    operation: BatchConfirmIn,
) -> BatchOpResultOut:
    rec = by_id.get(operation.recording_id)
    previous = working.get(operation.recording_id)
    if rec is None:
        return BatchOpResultOut(
            index=index,
            op="confirm",
            recording_id=operation.recording_id,
            shot_id=operation.shot_id,
            ok=False,
            reason=f"录音 {operation.recording_id} 不存在",
            confirmed_shot_id=previous,
        )
    # Validate against the pairings left by earlier successful operations.
    view = {
        "shots": track["shots"],
        "lines": track["lines"],
        "recordings": [
            {**row, "confirmed_shot_id": working[row["id"]]}
            for row in track["recordings"]
        ],
    }
    reason = _explain_confirmation(view, rec, operation.shot_id)
    if reason is not None:
        return BatchOpResultOut(
            index=index,
            op="confirm",
            recording_id=operation.recording_id,
            shot_id=operation.shot_id,
            ok=False,
            reason=reason,
            confirmed_shot_id=previous,
        )
    working[operation.recording_id] = operation.shot_id
    _mark_touched(touched, operation.recording_id)
    return BatchOpResultOut(
        index=index,
        op="confirm",
        recording_id=operation.recording_id,
        shot_id=operation.shot_id,
        ok=True,
        confirmed_shot_id=previous,
    )


def _apply_batch_undo(
    by_id: dict[int, dict[str, Any]],
    working: dict[int, int | None],
    touched: list[int],
    index: int,
    operation: BatchUndoIn,
) -> BatchOpResultOut:
    previous = working.get(operation.recording_id)
    if operation.recording_id not in by_id:
        return BatchOpResultOut(
            index=index,
            op="undo",
            recording_id=operation.recording_id,
            ok=False,
            reason=f"录音 {operation.recording_id} 不存在",
            confirmed_shot_id=previous,
        )
    working[operation.recording_id] = None
    _mark_touched(touched, operation.recording_id)
    return BatchOpResultOut(
        index=index,
        op="undo",
        recording_id=operation.recording_id,
        ok=True,
        confirmed_shot_id=previous,
    )
