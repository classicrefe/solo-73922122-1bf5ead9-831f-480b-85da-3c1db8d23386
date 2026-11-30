"""Batch confirm / undo: many editorial decisions, one scheduling pass."""

import copy
import itertools
import json
import threading
import time

import pytest
from fastapi.testclient import TestClient

from app import db
from app.main import app, database

SAMPLE = json.load(open("examples/sample_track.json"))


@pytest.fixture()
def client(tmp_path):
    database.path = str(tmp_path / "batch.db")
    database.before_commit = None
    database.init()
    with TestClient(app) as c:
        yield c
    database.before_commit = None


def make_track(client, payload=None):
    r = client.post("/tracks", json=payload or copy.deepcopy(SAMPLE))
    assert r.status_code == 201, r.text
    return r.json()


def ids(detail):
    recs = {r["label"]: r["id"] for r in detail["recordings"]}
    shots = {s["shot_no"]: s["id"] for s in detail["shots"]}
    return recs, shots


def batch(client, track_id, operations):
    return client.post(
        f"/tracks/{track_id}/confirmations/batch", json={"operations": operations}
    )


def confirm(rec_id, shot_id):
    return {"op": "confirm", "recording_id": rec_id, "shot_id": shot_id}


def undo(rec_id):
    return {"op": "undo", "recording_id": rec_id}


def stored(conn, track_id):
    rows = conn.execute(
        "SELECT id, confirmed_shot_id FROM recordings WHERE track_id = ?", (track_id,)
    ).fetchall()
    return {int(r["id"]): r["confirmed_shot_id"] for r in rows}


def test_batch_confirms_many_with_one_result_per_op(client):
    detail = make_track(client)
    recs, shots = ids(detail)
    r = batch(
        client,
        detail["id"],
        [
            confirm(recs["R1"], shots["S01"]),
            confirm(recs["R2"], shots["S02"]),
            confirm(recs["R5"], shots["S02"]),
        ],
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["applied_count"] == 3 and body["rejected_count"] == 0
    assert [x["ok"] for x in body["results"]] == [True, True, True]
    assert [x["index"] for x in body["results"]] == [0, 1, 2]
    assert body["plan"]["status"] == "ready"
    assert body["plan"]["confirmed_count"] == 3
    placed = {p["label"]: p for p in body["plan"]["placements"]}
    assert placed["R1"]["confirmed"] and placed["R1"]["shot_no"] == "S01"
    assert placed["R2"]["confirmed"] and placed["R2"]["shot_no"] == "S02"
    assert placed["R5"]["confirmed"] and placed["R5"]["shot_no"] == "S02"


def test_later_operations_see_earlier_successes(client):
    """The base is the start of the batch, but ops build on each other."""
    detail = make_track(client)
    recs, shots = ids(detail)
    # R6 (M1 11000..14000) and R4 (M1 16000..19000) both fit S03, far apart;
    # pick two takes that overlap once confirmed: R1 (1000..5000) then a second
    # confirmation of R1 must see R1 already pinned in S01.
    r = batch(
        client,
        detail["id"],
        [
            confirm(recs["R1"], shots["S01"]),
            undo(recs["R1"]),  # same recording again, clears what op 0 did
        ],
    )
    body = r.json()
    assert body["applied_count"] == 2
    assert body["results"][1]["confirmed_shot_id"] == shots["S01"]
    assert body["plan"]["confirmed_count"] == 0
    assert stored(db.Database(database.path).connect(), detail["id"])[recs["R1"]] is None


def test_moving_confirmation_within_one_batch_is_rejected_when_overlapping(client):
    """Op 1 is validated against the pairing op 0 left behind."""
    detail = make_track(client)
    recs, shots = ids(detail)
    # R1 sits at 1000..5000 in S01; R4 sits at 16000..19000 in S01.  R6 at
    # 11000..14000 in S01 does not overlap R4?  It does not, so use two that do:
    payload = {
        "title": "同镜重叠",
        "shots": [
            {"shot_no": "A", "material_no": "M", "src_in_ms": 0,
             "src_out_ms": 20000, "film_in_ms": 0}
        ],
        "lines": [],
        "recordings": [
            {"label": "X", "material_no": "M", "src_start_ms": 1000, "duration_ms": 4000},
            {"label": "Y", "material_no": "M", "src_start_ms": 3000, "duration_ms": 4000},
        ],
    }
    detail = make_track(client, payload)
    recs, shots = ids(detail)
    r = batch(
        client,
        detail["id"],
        [
            confirm(recs["X"], shots["A"]),
            confirm(recs["Y"], shots["A"]),
        ],
    )
    body = r.json()
    assert body["applied_count"] == 1 and body["rejected_count"] == 1
    first, second = body["results"]
    assert first["ok"] is True
    assert second["ok"] is False and "重叠" in second["reason"]
    # the rejected op keeps the pairing it had before it: Y stays unconfirmed
    assert second["confirmed_shot_id"] is None
    stored_now = stored(db.Database(database.path).connect(), detail["id"])
    assert stored_now[recs["X"]] == shots["A"]
    assert stored_now[recs["Y"]] is None


def test_rejected_op_keeps_previous_pairing_and_batch_continues(client):
    detail = make_track(client)
    recs, shots = ids(detail)
    # R1 is M1, S02 is M2 -> material mismatch; R2 (M2) fits S02.
    r = batch(
        client,
        detail["id"],
        [
            confirm(recs["R1"], shots["S02"]),
            confirm(recs["R2"], shots["S02"]),
        ],
    )
    body = r.json()
    assert body["applied_count"] == 1 and body["rejected_count"] == 1
    bad, good = body["results"]
    assert bad["ok"] is False and bad["shot_id"] == shots["S02"]
    assert "不一致" in bad["reason"]
    assert bad["confirmed_shot_id"] is None
    assert good["ok"] is True
    assert body["plan"]["confirmed_count"] == 1
    assert stored(db.Database(database.path).connect(), detail["id"])[recs["R2"]] == shots[
        "S02"
    ]


def test_missing_ids_are_rejected_per_op_not_whole_batch(client):
    detail = make_track(client)
    recs, shots = ids(detail)
    r = batch(
        client,
        detail["id"],
        [
            confirm(99999, shots["S01"]),
            undo(99999),
            confirm(recs["R1"], 99999),
            confirm(recs["R1"], shots["S01"]),
        ],
    )
    assert r.status_code == 200
    body = r.json()
    assert body["applied_count"] == 1 and body["rejected_count"] == 3
    assert body["results"][3]["ok"] is True


def test_undo_then_confirm_again_in_one_batch(client):
    """The demo flow: a take is moved by undoing and re-confirming."""
    payload = {
        "title": "移确认",
        "shots": [
            {"shot_no": "A", "material_no": "M", "src_in_ms": 0,
             "src_out_ms": 10000, "film_in_ms": 0},
            {"shot_no": "B", "material_no": "M", "src_in_ms": 0,
             "src_out_ms": 10000, "film_in_ms": 20000},
        ],
        "lines": [],
        "recordings": [
            {"label": "R", "material_no": "M", "src_start_ms": 1000, "duration_ms": 2000}
        ],
    }
    detail = make_track(client, payload)
    recs, shots = ids(detail)
    # first pin it on A with a normal single-op call
    assert (
        client.post(
            f"/tracks/{detail['id']}/recordings/{recs['R']}/confirm",
            json={"shot_id": shots["A"]},
        ).status_code
        == 200
    )
    r = batch(
        client,
        detail["id"],
        [undo(recs["R"]), confirm(recs["R"], shots["B"])],
    )
    body = r.json()
    assert body["applied_count"] == 2
    assert body["results"][0]["confirmed_shot_id"] == shots["A"]
    assert body["results"][1]["confirmed_shot_id"] is None
    assert body["plan"]["confirmed_count"] == 1
    placed = body["plan"]["placements"][0]
    assert placed["shot_no"] == "B" and placed["film_start_ms"] == 21000


def test_batch_max_is_24_and_empty_is_rejected(client):
    detail = make_track(client)
    recs, shots = ids(detail)
    one = confirm(recs["R1"], shots["S01"])
    assert batch(client, detail["id"], [one] * 24).status_code != 422
    assert batch(client, detail["id"], [one] * 25).status_code == 422
    assert client.post(
        f"/tracks/{detail['id']}/confirmations/batch", json={"operations": []}
    ).status_code == 422


def test_confirm_requires_shot_id_undo_forbids_extra_fields(client):
    detail = make_track(client)
    recs, shots = ids(detail)
    # confirm without shot_id
    r = client.post(
        f"/tracks/{detail['id']}/confirmations/batch",
        json={"operations": [{"op": "confirm", "recording_id": recs["R1"]}]},
    )
    assert r.status_code == 422
    # unknown op
    r = client.post(
        f"/tracks/{detail['id']}/confirmations/batch",
        json={"operations": [{"op": "move", "recording_id": recs["R1"]}]},
    )
    assert r.status_code == 422
    # undo must not carry a shot id
    r = client.post(
        f"/tracks/{detail['id']}/confirmations/batch",
        json={"operations": [undo(recs["R1"]) | {"shot_id": shots["S01"]}]},
    )
    assert r.status_code == 422


def test_batch_unknown_track_is_404(client):
    r = client.post(
        "/tracks/999/confirmations/batch",
        json={"operations": [{"op": "undo", "recording_id": 1}]},
    )
    assert r.status_code == 404


def test_all_rejected_batch_changes_nothing(client):
    detail = make_track(client)
    recs, shots = ids(detail)
    conn = db.Database(database.path).connect()
    before = stored(conn, detail["id"])
    conn.close()
    r = batch(
        client,
        detail["id"],
        [confirm(recs["R1"], shots["S02"]), confirm(recs["R2"], shots["S01"])],
    )
    body = r.json()
    assert body["applied_count"] == 0 and body["rejected_count"] == 2
    assert body["plan"]["status"] == "ready"
    assert body["plan"]["confirmed_count"] == 0
    conn = db.Database(database.path).connect()
    assert stored(conn, detail["id"]) == before
    conn.close()


def test_reconfirm_same_pairing_is_a_successful_noop(client):
    detail = make_track(client)
    recs, shots = ids(detail)
    assert (
        client.post(
            f"/tracks/{detail['id']}/recordings/{recs['R1']}/confirm",
            json={"shot_id": shots["S01"]},
        ).status_code
        == 200
    )
    body = batch(client, detail["id"], [confirm(recs["R1"], shots["S01"])]).json()
    assert body["applied_count"] == 1
    assert body["results"][0]["confirmed_shot_id"] == shots["S01"]
    assert body["plan"]["confirmed_count"] == 1


def test_write_failure_rolls_back_whole_batch(client):
    detail = make_track(client)
    recs, shots = ids(detail)
    conn = db.Database(database.path).connect()
    before = stored(conn, detail["id"])
    conn.close()

    def boom(_conn):
        raise RuntimeError("disk full")

    database.before_commit = boom
    try:
        r = batch(
            client,
            detail["id"],
            [
                confirm(recs["R1"], shots["S01"]),
                confirm(recs["R2"], shots["S02"]),
            ],
        )
    finally:
        database.before_commit = None
    assert r.status_code == 500
    assert "回退" in r.json()["detail"]
    conn = db.Database(database.path).connect()
    assert stored(conn, detail["id"]) == before
    conn.close()


def test_batch_is_one_schedule_pass(client, monkeypatch):
    """A 24-op batch solves the schedule exactly once."""
    from app import main as main_module

    calls = {"n": 0}
    original = main_module.build_plan

    def counting(track):
        calls["n"] += 1
        return original(track)

    detail = make_track(client)
    recs, shots = ids(detail)
    monkeypatch.setattr(main_module, "build_plan", counting)
    ops = []
    for i in range(24):
        label = f"R{i % 6 + 1}"
        ops.append(undo(recs[label]) if i % 5 == 4 else confirm(recs[label], shots["S01"]))
    r = batch(client, detail["id"], ops)
    assert r.status_code == 200, r.text
    assert calls["n"] == 1


def test_other_editors_can_write_while_batch_solves(client, monkeypatch):
    """Scheduling holds no lock: a normal confirm lands mid-solve."""
    from app import main as main_module

    detail = make_track(client)
    recs, shots = ids(detail)
    other_track = make_track(client)
    other_recs, other_shots = ids(other_track)

    started = threading.Event()
    release = threading.Event()
    original = main_module.build_plan

    def slow(track):
        if not started.is_set():
            started.set()
            # Another editor confirms a take on a different track mid-solve.
            assert release.wait(5)
        return original(track)

    monkeypatch.setattr(main_module, "build_plan", slow)
    outcome = {}

    def run_batch():
        outcome["r"] = batch(
            client,
            detail["id"],
            [confirm(recs["R1"], shots["S01"]), confirm(recs["R2"], shots["S02"])],
        )

    worker = threading.Thread(target=run_batch)
    worker.start()
    assert started.wait(5)
    # TestClient shares one connection pool? Use a fresh TestClient/connection
    # via direct HTTP call from another client instance.
    with TestClient(app) as other:
        r = other.post(
            f"/tracks/{other_track['id']}/recordings/{other_recs['R5']}/confirm",
            json={"shot_id": other_shots["S02"]},
        )
        assert r.status_code == 200, r.text
    release.set()
    worker.join(10)
    monkeypatch.setattr(main_module, "build_plan", original)
    assert outcome["r"].status_code == 200, outcome["r"].text
    assert outcome["r"].json()["applied_count"] == 2


def test_batch_rebases_when_base_moved_during_solving(client, monkeypatch):
    """If the same track changes mid-solve, the batch re-reads and re-solves."""
    from app import main as main_module

    detail = make_track(client)
    recs, shots = ids(detail)
    original = main_module.build_plan
    state = {"first": True, "seen_bases": []}

    def racing(track):
        state["seen_bases"].append(
            tuple(
                sorted(
                    (r["confirmed_shot_id"] for r in track["recordings"]),
                    key=lambda v: (v is None, v or 0),
                )
            )
        )
        if state["first"]:
            state["first"] = False
            # Land a confirmation on the same track while the batch runs.
            conn = db.Database(database.path).connect()
            db.set_confirmation(conn, recs["R5"], shots["S02"])
            conn.close()
        return original(track)

    monkeypatch.setattr(main_module, "build_plan", racing)
    r = batch(
        client,
        detail["id"],
        [confirm(recs["R1"], shots["S01"]), confirm(recs["R2"], shots["S02"])],
    )
    assert r.status_code == 200, r.text
    body = r.json()
    # The late R5 confirmation was part of the base the batch actually saw.
    assert body["results"][0]["confirmed_shot_id"] is None
    conn = db.Database(database.path).connect()
    now = stored(conn, detail["id"])
    conn.close()
    assert now[recs["R5"]] == shots["S02"]
    assert now[recs["R1"]] == shots["S01"]
    assert now[recs["R2"]] == shots["S02"]


def test_batch_plan_matches_single_confirm_calls(client):
    """Same end state as doing the operations one by one."""
    detail = make_track(client)
    recs, shots = ids(detail)
    ops = [
        confirm(recs["R1"], shots["S01"]),
        confirm(recs["R2"], shots["S02"]),
        confirm(recs["R5"], shots["S02"]),
    ]
    batched = batch(client, detail["id"], ops).json()["plan"]

    other = make_track(client)
    orecs, oshots = ids(other)
    for label, shot_no in (("R1", "S01"), ("R2", "S02"), ("R5", "S02")):
        r = client.post(
            f"/tracks/{other['id']}/recordings/{orecs[label]}/confirm",
            json={"shot_id": oshots[shot_no]},
        )
        assert r.status_code == 200, r.text
    one_by_one = client.get(f"/tracks/{other['id']}/plan").json()

    def normalise(plan):
        def strip(p):
            return {k: v for k, v in p.items() if k not in ("track_id", "recording_id", "shot_id")}

        return {
            "status": plan["status"],
            "confirmed_count": plan["confirmed_count"],
            "placed_count": plan["placed_count"],
            "placements": [strip(p) for p in plan["placements"]],
            "unplaced": [
                {k: v for k, v in u.items() if k not in ("recording_id",)}
                for u in plan["unplaced"]
            ],
        }

    assert normalise(batched) == normalise(one_by_one)


def test_batch_does_not_overlap_placements_or_dialogue(client):
    detail = make_track(client)
    recs, shots = ids(detail)
    body = batch(
        client,
        detail["id"],
        [
            confirm(recs["R1"], shots["S01"]),
            confirm(recs["R2"], shots["S02"]),
            confirm(recs["R5"], shots["S02"]),
            confirm(recs["R6"], shots["S03"]),
        ],
    ).json()
    plan = body["plan"]
    spans = [(p["film_start_ms"], p["film_end_ms"]) for p in plan["placements"]]
    for (a0, a1), (b0, b1) in itertools.combinations(spans, 2):
        assert not (a0 < b1 and b0 < a1)
    dialogue = [(l["start_ms"], l["end_ms"]) for l in detail["lines"]]
    for s0, s1 in spans:
        for d0, d1 in dialogue:
            assert not (s0 < d1 and d0 < s1)
