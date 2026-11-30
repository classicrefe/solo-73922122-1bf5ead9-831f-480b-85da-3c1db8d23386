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
    conn: sqlite3.Connection, track: dict[str, Any], rec: dict[str, Any], shot_id: int
) -> str | None:
    """Return why a confirmation cannot be honoured right now, else None."""
    shot = db.get_shot(conn, track["id"], shot_id)
    if shot is None or not shot["active"]:
        return f"镜头 {shot_id} 不在新片中"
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
    reason = _explain_confirmation(conn, track, rec, body.shot_id)
    if reason is not None:
        raise HTTPException(status_code=409, detail=reason)
    db.set_confirmation(conn, recording_id, body.shot_id)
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
    db.set_confirmation(conn, recording_id, None)
    return _detail(_load_track(conn, track_id))
