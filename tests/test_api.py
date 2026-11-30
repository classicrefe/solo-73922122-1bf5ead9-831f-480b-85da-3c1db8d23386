import copy
import itertools
import json

import pytest
from fastapi.testclient import TestClient

from app import db
from app.engine import build_plan, candidate_slots, overlaps, Span
from app.main import app, database

SAMPLE = json.load(open("examples/sample_track.json"))


@pytest.fixture()
def client(tmp_path, monkeypatch):
    database.path = str(tmp_path / "test.db")
    database.init()
    with TestClient(app) as c:
        yield c


def make_track(client, payload=None):
    r = client.post("/tracks", json=payload or copy.deepcopy(SAMPLE))
    assert r.status_code == 201, r.text
    return r.json()


def placements_by_label(detail):
    return {p["label"]: p for p in detail["plan"]["placements"]}


def test_sample_plan_reuses_five_and_reports_r3(client):
    detail = make_track(client)
    plan = detail["plan"]
    assert plan["status"] == "ready"
    assert plan["placed_count"] == 5
    assert plan["placed_total_ms"] == 20000
    placed = placements_by_label(detail)
    assert placed["R1"]["film_start_ms"] == 1000 and placed["R1"]["film_end_ms"] == 5000
    assert placed["R2"]["film_start_ms"] == 25000  # 20s + (55s-50s)
    assert placed["R2"]["film_end_ms"] == 31000
    assert placed["R5"]["film_start_ms"] == 40000
    assert [u["label"] for u in plan["unplaced"]] == ["R3"]
    assert plan["unplaced"][0]["reason"] == "blocked_by_dialogue"


def test_placements_never_overlap_dialogue_or_each_other(client):
    detail = make_track(client)
    spans = [(p["film_start_ms"], p["film_end_ms"]) for p in detail["plan"]["placements"]]
    for (a0, a1), (b0, b1) in itertools.combinations(spans, 2):
        assert not (a0 < b1 and b0 < a1)
    dialogue = [(l["start_ms"], l["end_ms"]) for l in detail["lines"]]
    for s0, s1 in spans:
        for d0, d1 in dialogue:
            assert not (s0 < d1 and d0 < s1)


def test_each_recording_used_at_most_once(client):
    detail = make_track(client)
    ids = [p["recording_id"] for p in detail["plan"]["placements"]]
    assert len(ids) == len(set(ids))


def test_same_material_cut_twice_uses_one_slot_only(client):
    payload = {
        "title": "同素材双剪",
        "shots": [
            {"shot_no": "A", "material_no": "M", "src_in_ms": 0, "src_out_ms": 10000, "film_in_ms": 0},
            {"shot_no": "B", "material_no": "M", "src_in_ms": 0, "src_out_ms": 10000, "film_in_ms": 20000},
        ],
        "lines": [],
        "recordings": [
            {"label": "R", "material_no": "M", "src_start_ms": 1000, "duration_ms": 2000}
        ],
    }
    detail = make_track(client, payload)
    assert detail["plan"]["placed_count"] == 1
    # tie between 1000 and 21000 -> earlier start wins
    assert detail["plan"]["placements"][0]["film_start_ms"] == 1000


def test_confirm_moves_with_shot(client):
    detail = make_track(client)
    by_label = {r["label"]: r for r in detail["recordings"]}
    shots = {s["shot_no"]: s for s in detail["shots"]}
    r = client.post(
        f"/tracks/{detail['id']}/recordings/{by_label['R1']['id']}/confirm",
        json={"shot_id": shots["S01"]["id"]},
    )
    assert r.status_code == 200, r.text
    assert r.json()["plan"]["confirmed_count"] == 1

    # 5s later would run into S02 at 20000, so push S02 out by the same 5s
    r = client.patch(
        f"/tracks/{detail['id']}/shots/{shots['S02']['id']}", json={"film_in_ms": 25000}
    )
    assert r.status_code == 200
    r = client.patch(
        f"/tracks/{detail['id']}/shots/{shots['S01']['id']}", json={"film_in_ms": 5000}
    )
    assert r.status_code == 200, r.text
    detail = r.json()
    placed = placements_by_label(detail)
    assert placed["R1"]["confirmed"] is True
    assert placed["R1"]["film_start_ms"] == 6000  # moved by +5000
    assert placed["R6"]["film_start_ms"] == 16000
    assert all(
        p["film_start_ms"] >= 25000 for p in detail["plan"]["placements"]
        if p["shot_no"] == "S02"
    )
    assert detail["plan"]["status"] == "ready"
    assert detail["plan"]["placed_count"] == 5


def test_shot_film_time_overlap_is_rejected(client):
    detail = make_track(client)
    by_label = {r["label"]: r for r in detail["recordings"]}
    shots = {s["shot_no"]: s for s in detail["shots"]}
    r = client.patch(
        f"/tracks/{detail['id']}/shots/{shots['S02']['id']}", json={"film_in_ms": 15000}
    )
    assert r.status_code == 409
    assert "重叠" in r.json()["detail"]


def test_deleted_shot_can_be_restored_and_confirmation_comes_back(client):
    detail = make_track(client)
    by_label = {r["label"]: r for r in detail["recordings"]}
    shots = {s["shot_no"]: s for s in detail["shots"]}
    client.post(
        f"/tracks/{detail['id']}/recordings/{by_label['R2']['id']}/confirm",
        json={"shot_id": shots["S02"]["id"]},
    )
    assert client.delete(f"/tracks/{detail['id']}/shots/{shots['S02']['id']}").json()["plan"]["status"] == "paused"
    r = client.post(f"/tracks/{detail['id']}/shots/{shots['S02']['id']}/restore")
    assert r.status_code == 200, r.text
    detail = r.json()
    assert detail["plan"]["status"] == "ready"
    placed = placements_by_label(detail)
    assert placed["R2"]["confirmed"] is True
    assert placed["R2"]["film_start_ms"] == 25000
    # restoring an active shot is a 404
    assert client.post(f"/tracks/{detail['id']}/shots/{shots['S02']['id']}/restore").status_code == 404


def test_confirm_rejects_pairing_that_does_not_fit(client):
    detail = make_track(client)
    by_label = {r["label"]: r for r in detail["recordings"]}
    shots = {s["shot_no"]: s for s in detail["shots"]}
    # R1 is material M1, S03 is M1 but source starts at 10000 -> R1 (1000..5000) does not fit
    r = client.post(
        f"/tracks/{detail['id']}/recordings/{by_label['R1']['id']}/confirm",
        json={"shot_id": shots["S03"]["id"]},
    )
    assert r.status_code == 409
    # R2 is M2, S01 is M1 -> material mismatch
    r = client.post(
        f"/tracks/{detail['id']}/recordings/{by_label['R2']['id']}/confirm",
        json={"shot_id": shots["S01"]["id"]},
    )
    assert r.status_code == 409


def test_undo_confirmation_restores_free_placement(client):
    detail = make_track(client)
    by_label = {r["label"]: r for r in detail["recordings"]}
    shots = {s["shot_no"]: s for s in detail["shots"]}
    client.post(
        f"/tracks/{detail['id']}/recordings/{by_label['R1']['id']}/confirm",
        json={"shot_id": shots["S01"]["id"]},
    )
    r = client.delete(f"/tracks/{detail['id']}/recordings/{by_label['R1']['id']}/confirmation")
    assert r.status_code == 200
    assert r.json()["plan"]["confirmed_count"] == 0


def test_dialogue_added_over_confirmed_pauses_plan(client):
    detail = make_track(client)
    by_label = {r["label"]: r for r in detail["recordings"]}
    shots = {s["shot_no"]: s for s in detail["shots"]}
    client.post(
        f"/tracks/{detail['id']}/recordings/{by_label['R1']['id']}/confirm",
        json={"shot_id": shots["S01"]["id"]},
    )
    r = client.post(
        f"/tracks/{detail['id']}/lines",
        json={"start_ms": 2000, "end_ms": 3000, "text": "新台词"},
    )
    plan = r.json()["plan"]
    assert plan["status"] == "paused"
    assert plan["placements"] == []
    assert plan["confirmed_count"] == 1
    assert [c["type"] for c in plan["conflicts"]] == ["dialogue_overlap"]
    assert by_label["R1"]["id"] in plan["conflicts"][0]["recording_ids"]

    # resolve: drop the blocking line, plan resumes with the confirmation intact
    line_id = r.json()["lines"][0]["id"]  # sorted by start_ms, the new 2000ms line is first
    r = client.delete(f"/tracks/{detail['id']}/lines/{line_id}")
    plan = r.json()["plan"]
    assert plan["status"] == "ready"
    assert plan["confirmed_count"] == 1
    assert placements_by_label(r.json())["R1"]["confirmed"] is True


def test_deleted_shot_pauses_and_keeps_confirmation(client):
    detail = make_track(client)
    by_label = {r["label"]: r for r in detail["recordings"]}
    shots = {s["shot_no"]: s for s in detail["shots"]}
    client.post(
        f"/tracks/{detail['id']}/recordings/{by_label['R2']['id']}/confirm",
        json={"shot_id": shots["S02"]["id"]},
    )
    r = client.delete(f"/tracks/{detail['id']}/shots/{shots['S02']['id']}")
    detail = r.json()
    assert detail["plan"]["status"] == "paused"
    assert [c["type"] for c in detail["plan"]["conflicts"]] == ["shot_missing"]
    stored = {x["label"]: x for x in detail["recordings"]}
    assert stored["R2"]["confirmed_shot_id"] == shots["S02"]["id"]
    assert "S02" not in [s["shot_no"] for s in detail["shots"]]


def test_material_change_on_confirmed_shot_pauses(client):
    detail = make_track(client)
    by_label = {r["label"]: r for r in detail["recordings"]}
    shots = {s["shot_no"]: s for s in detail["shots"]}
    client.post(
        f"/tracks/{detail['id']}/recordings/{by_label['R1']['id']}/confirm",
        json={"shot_id": shots["S01"]["id"]},
    )
    r = client.patch(
        f"/tracks/{detail['id']}/shots/{shots['S01']['id']}", json={"material_no": "M9"}
    )
    plan = r.json()["plan"]
    assert plan["status"] == "paused"
    assert [c["type"] for c in plan["conflicts"]] == ["material_mismatch"]


def test_shrunk_shot_source_range_pauses(client):
    detail = make_track(client)
    by_label = {r["label"]: r for r in detail["recordings"]}
    shots = {s["shot_no"]: s for s in detail["shots"]}
    client.post(
        f"/tracks/{detail['id']}/recordings/{by_label['R1']['id']}/confirm",
        json={"shot_id": shots["S01"]["id"]},
    )
    r = client.patch(
        f"/tracks/{detail['id']}/shots/{shots['S01']['id']}", json={"src_in_ms": 3000}
    )
    plan = r.json()["plan"]
    assert plan["status"] == "paused"
    assert [c["type"] for c in plan["conflicts"]] == ["out_of_shot_range"]


def test_conflicting_confirmations_pause(client):
    payload = {
        "title": "两确认互撞",
        "shots": [
            {"shot_no": "A", "material_no": "M", "src_in_ms": 0, "src_out_ms": 20000, "film_in_ms": 0}
        ],
        "lines": [],
        "recordings": [
            {"label": "R1", "material_no": "M", "src_start_ms": 1000, "duration_ms": 4000},
            {"label": "R2", "material_no": "M", "src_start_ms": 3000, "duration_ms": 4000},
        ],
    }
    detail = make_track(client, payload)
    shot = detail["shots"][0]["id"]
    recs = {r["label"]: r["id"] for r in detail["recordings"]}
    assert (
        client.post(
            f"/tracks/{detail['id']}/recordings/{recs['R1']}/confirm", json={"shot_id": shot}
        ).status_code
        == 200
    )
    r = client.post(
        f"/tracks/{detail['id']}/recordings/{recs['R2']}/confirm", json={"shot_id": shot}
    )
    assert r.status_code == 409
    # force the overlapping pairing straight into storage, as a stale DB would have it
    conn = db.Database(database.path).connect()
    db.set_confirmation(conn, recs["R2"], shot)
    conn.close()
    plan = client.get(f"/tracks/{detail['id']}/plan").json()
    assert plan["status"] == "paused"
    assert [c["type"] for c in plan["conflicts"]] == ["confirmed_overlap"]
    assert plan["confirmed_count"] == 2


def test_persistence_across_restart(tmp_path):
    database.path = str(tmp_path / "persist.db")
    database.init()
    with TestClient(app) as c:
        detail = make_track(c)
        recs = {r["label"]: r for r in detail["recordings"]}
        shot = next(s for s in detail["shots"] if s["shot_no"] == "S01")
        c.post(
            f"/tracks/{detail['id']}/recordings/{recs['R6']['id']}/confirm",
            json={"shot_id": shot["id"]},
        )
    with TestClient(app) as c:
        again = c.get(f"/tracks/{detail['id']}").json()
        assert again["recordings"][5]["confirmed_shot_id"] == shot["id"]
        assert again["plan"]["confirmed_count"] == 1


def test_limits_and_validation(client):
    too_many_shots = copy.deepcopy(SAMPLE)
    too_many_shots["shots"] = [
        {
            "shot_no": f"S{i:02d}",
            "material_no": "M1",
            "src_in_ms": 0,
            "src_out_ms": 1000,
            "film_in_ms": i * 1000,
        }
        for i in range(25)
    ]
    assert client.post("/tracks", json=too_many_shots).status_code == 422

    too_many_recs = copy.deepcopy(SAMPLE)
    too_many_recs["recordings"] = [
        {"material_no": "M1", "src_start_ms": 0, "duration_ms": 100} for _ in range(13)
    ]
    assert client.post("/tracks", json=too_many_recs).status_code == 422

    bad_shot = copy.deepcopy(SAMPLE)
    bad_shot["shots"][0]["src_out_ms"] = bad_shot["shots"][0]["src_in_ms"]
    assert client.post("/tracks", json=bad_shot).status_code == 422

    dup = copy.deepcopy(SAMPLE)
    dup["shots"][1]["shot_no"] = dup["shots"][0]["shot_no"]
    assert client.post("/tracks", json=dup).status_code == 422

    assert client.get("/tracks/999").status_code == 404


def test_optimality_against_bruteforce():
    """Engine card count matches exhaustive search on random small instances."""
    import random

    rng = random.Random(20261130)
    for case in range(60):
        shots = []
        film = 0
        for s in range(rng.randint(1, 4)):
            dur = rng.choice([5000, 10000, 15000])
            shots.append(
                {
                    "id": s + 1,
                    "shot_no": f"S{s}",
                    "material_no": rng.choice(["M1", "M2"]),
                    "src_in_ms": rng.choice([0, 2000]),
                    "src_out_ms": rng.choice([0, 2000]) + dur,
                    "film_in_ms": film,
                    "active": 1,
                    "seq": s + 1,
                }
            )
            film += dur + rng.choice([0, 1000])
        lines = []
        for _ in range(rng.randint(0, 3)):
            start = rng.randint(0, film)
            lines.append({"start_ms": start, "end_ms": start + rng.randint(1, 4000)})
        recs = []
        for i in range(rng.randint(1, 6)):
            recs.append(
                {
                    "id": i + 1,
                    "label": f"R{i + 1}",
                    "material_no": rng.choice(["M1", "M2"]),
                    "src_start_ms": rng.randint(0, 12000),
                    "duration_ms": rng.randint(500, 5000),
                    "seq": i + 1,
                    "confirmed_shot_id": None,
                }
            )
        track = {"id": 1, "shots": shots, "lines": lines, "recordings": recs}
        plan = build_plan(track)

        from app.engine import line_spans, make_shots

        active = make_shots(shots)
        dialogue = line_spans(lines, active)
        cands = {r["id"]: candidate_slots(r, active) for r in recs}
        best = 0
        options = [cands[r["id"]] + [None] for r in recs]
        for combo in itertools.product(*options):
            picked = [c for c in combo if c is not None]
            if len({c.recording_id for c in picked}) != len(picked):
                continue
            spans = [Span(c.start, c.end) for c in picked]
            if any(overlaps(a, b) for a, b in itertools.combinations(spans, 2)):
                continue
            if any(overlaps(s, l) for s in spans for l in dialogue):
                continue
            best = max(best, len(picked))
        assert plan["placed_count"] == best, (case, track, plan)
