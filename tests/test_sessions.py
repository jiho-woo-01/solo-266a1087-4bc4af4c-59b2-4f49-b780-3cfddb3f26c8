from __future__ import annotations

import csv
import io
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app import storage
from app.config import Config
from app.main import create_app


# ------------------------------------------------------------------ helpers


def make_config(tmp_path: Path, **overrides) -> Config:
    kwargs = dict(
        data_dir=tmp_path / "data",
        state_dir=tmp_path / "state",
        retry_delay=0.2,
        worker_poll=0.05,
    )
    kwargs.update(overrides)
    return Config(**kwargs)


def csv_bytes(rows) -> bytes:
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="\n")
    w.writerow(["user_id", "page", "timestamp"])
    w.writerows(rows)
    return buf.getvalue().encode()


def upload(client: TestClient, date: str, rows):
    return client.post(
        f"/upload/{date}", files={"file": ("clicks.csv", csv_bytes(rows), "text/csv")}
    )


def sessions(client: TestClient, user_id: str):
    return client.get(f"/users/{user_id}/sessions")


def wait_task(client: TestClient, task_id: str, timeout: float = 15.0) -> dict:
    deadline = time.time() + timeout
    body = None
    while time.time() < deadline:
        body = client.get(f"/erasure/{task_id}").json()
        if body["status"] == "completed":
            return body
        time.sleep(0.05)
    raise AssertionError(f"task {task_id} did not complete in time: {body}")


# ------------------------------------------------------------------- tests


def test_sessions_group_by_30_minute_gap(tmp_path):
    with TestClient(create_app(make_config(tmp_path))) as client:
        upload(
            client,
            "2026-11-01",
            [
                ("alice", "/landing", "2026-11-01T10:00:00Z"),
                ("alice", "/pricing", "2026-11-01T10:20:00Z"),
                # exactly 30 minutes after the previous click: same session
                ("alice", "/signup", "2026-11-01T10:50:00Z"),
                # 30m01s after the previous click: a new session starts
                ("alice", "/home", "2026-11-01T11:20:01Z"),
            ],
        )
        r = sessions(client, "alice")
        assert r.status_code == 200
        body = r.json()
        assert body["user_id"] == "alice"
        assert body["version"] == 1
        assert body["sessions"] == [
            {
                "start": "2026-11-01T10:00:00+00:00",
                "end": "2026-11-01T10:50:00+00:00",
                "pages": ["/landing", "/pricing", "/signup"],
                "clicks": 3,
            },
            {
                "start": "2026-11-01T11:20:01+00:00",
                "end": "2026-11-01T11:20:01+00:00",
                "pages": ["/home"],
                "clicks": 1,
            },
        ]


def test_sessions_span_midnight_across_upload_dates(tmp_path):
    """Clicks are merged by user and UTC time across day boundaries."""
    with TestClient(create_app(make_config(tmp_path))) as client:
        upload(client, "2026-11-01", [("alice", "/a", "2026-11-01T23:50:00Z")])
        upload(client, "2026-11-02", [("alice", "/b", "2026-11-02T00:10:00Z")])
        upload(client, "2026-11-02", [("alice", "/c", "2026-11-02T09:00:00Z")])

        body = sessions(client, "alice").json()
        assert [s["pages"] for s in body["sessions"]] == [["/a", "/b"], ["/c"]]
        assert body["sessions"][0]["start"] == "2026-11-01T23:50:00+00:00"
        assert body["sessions"][0]["end"] == "2026-11-02T00:10:00+00:00"


def test_sessions_keep_same_timestamp_and_duplicate_clicks(tmp_path):
    with TestClient(create_app(make_config(tmp_path))) as client:
        upload(
            client,
            "2026-11-01",
            [
                ("alice", "/b", "2026-11-01T10:00:00Z"),
                ("alice", "/a", "2026-11-01T10:00:00Z"),  # same instant
                ("alice", "/a", "2026-11-01T10:00:00Z"),  # exact duplicate
            ],
        )
        # and again in a second upload (duplicates across files)
        upload(client, "2026-11-01", [("alice", "/a", "2026-11-01T10:00:00Z")])

        body = sessions(client, "alice").json()
        assert len(body["sessions"]) == 1
        s = body["sessions"][0]
        assert s["clicks"] == 4
        # deterministic order for same-timestamp clicks
        assert s["pages"] == ["/a", "/a", "/a", "/b"]
        assert s["start"] == s["end"] == "2026-11-01T10:00:00+00:00"


def test_late_clicks_merge_sessions_and_bump_version(tmp_path):
    with TestClient(create_app(make_config(tmp_path))) as client:
        upload(
            client,
            "2026-11-01",
            [
                ("alice", "/landing", "2026-11-01T10:00:00Z"),
                ("alice", "/checkout", "2026-11-01T10:50:00Z"),
            ],
        )
        body = sessions(client, "alice").json()
        assert body["version"] == 1
        assert [s["pages"] for s in body["sessions"]] == [["/landing"], ["/checkout"]]

        # a late-arriving click lands between the two visits and bridges them
        upload(client, "2026-11-01", [("alice", "/pricing", "2026-11-01T10:20:00Z")])

        body = sessions(client, "alice").json()
        assert body["version"] == 2
        assert body["sessions"] == [
            {
                "start": "2026-11-01T10:00:00+00:00",
                "end": "2026-11-01T10:50:00+00:00",
                "pages": ["/landing", "/pricing", "/checkout"],
                "clicks": 3,
            }
        ]


def test_only_one_version_is_published_and_stored(tmp_path):
    """Old and new segments never coexist: one registered version, one file."""
    with TestClient(create_app(make_config(tmp_path))) as client:
        for i in range(3):
            upload(
                client,
                "2026-11-01",
                [("alice", f"/p{i}", f"2026-11-01T10:0{i}:00Z")],
            )
        body = sessions(client, "alice").json()
        assert body["version"] == 3
        assert body["sessions"][0]["pages"] == ["/p0", "/p1", "/p2"]

        files = storage.list_session_files(tmp_path / "data")
        assert len(files) == 1
        assert files[0].endswith("sessions-v3.json")
        # the file on disk is exactly what the API serves
        on_disk = storage.read_session_json(tmp_path / "data", files[0])
        assert on_disk["sessions"] == body["sessions"]


def test_sessions_unknown_user_is_404(tmp_path):
    with TestClient(create_app(make_config(tmp_path))) as client:
        assert sessions(client, "nobody").status_code == 404


def test_failed_rebuild_keeps_previous_version_and_restart_reconciles(
    tmp_path, monkeypatch
):
    """A disk failure during materialization must not change the visible
    sessions; after a restart the sessions catch up with the lake."""
    config = make_config(tmp_path)
    app1 = create_app(config)
    with TestClient(app1) as client:
        upload(client, "2026-11-01", [("alice", "/landing", "2026-11-01T10:00:00Z")])
        assert sessions(client, "alice").json()["sessions"][0]["pages"] == ["/landing"]

        def broken_write(*args, **kwargs):
            raise OSError("disk full")

        monkeypatch.setattr(storage, "write_session_json_atomic", broken_write)
        # the click upload itself still succeeds and is stored in the lake
        r = upload(client, "2026-11-01", [("alice", "/pricing", "2026-11-01T10:10:00Z")])
        assert r.status_code == 200
        assert r.json()["stored"] == 1
        # but the materialized sessions are untouched
        body = sessions(client, "alice").json()
        assert body["version"] == 1
        assert body["sessions"][0]["pages"] == ["/landing"]
        # and the click is really in the lake (per-day download sees it)
        assert "pricing" in client.get("/dates/2026-11-01/download").text
    # restart with a healthy disk: sessions become consistent with the lake
    monkeypatch.undo()
    app2 = create_app(config)
    with TestClient(app2) as client2:
        body = sessions(client2, "alice").json()
        assert body["sessions"] == [
            {
                "start": "2026-11-01T10:00:00+00:00",
                "end": "2026-11-01T10:10:00+00:00",
                "pages": ["/landing", "/pricing"],
                "clicks": 2,
            }
        ]


def test_failed_registration_keeps_previous_version(tmp_path, monkeypatch):
    """If the DB registration fails, the new file is orphaned and invisible;
    a restart cleans it up and rebuilds from the lake."""
    config = make_config(tmp_path)
    app1 = create_app(config)
    with TestClient(app1) as client:
        upload(client, "2026-11-01", [("alice", "/landing", "2026-11-01T10:00:00Z")])

        def broken_commit(*args, **kwargs):
            raise RuntimeError("db down")

        monkeypatch.setattr(
            client.app.state.service.store, "commit_session_set", broken_commit
        )
        r = upload(client, "2026-11-01", [("alice", "/pricing", "2026-11-01T10:10:00Z")])
        assert r.status_code == 200
        body = sessions(client, "alice").json()
        assert body["version"] == 1
        assert body["sessions"][0]["pages"] == ["/landing"]
        # the v2 file was written but never registered
        assert len(storage.list_session_files(tmp_path / "data")) == 2
    monkeypatch.undo()
    app2 = create_app(config)
    with TestClient(app2) as client2:
        body = sessions(client2, "alice").json()
        assert body["sessions"][0]["pages"] == ["/landing", "/pricing"]
        # orphan file cleaned, exactly one version on disk
        assert len(storage.list_session_files(tmp_path / "data")) == 1


def test_sessions_survive_restart(tmp_path):
    config = make_config(tmp_path)
    with TestClient(create_app(config)) as client:
        upload(
            client,
            "2026-11-01",
            [
                ("alice", "/a", "2026-11-01T10:00:00Z"),
                ("alice", "/b", "2026-11-01T10:10:00Z"),
            ],
        )
        before = sessions(client, "alice").json()

    with TestClient(create_app(config)) as client2:
        assert sessions(client2, "alice").json() == before


def test_erasure_hides_sessions_immediately_and_forever(tmp_path):
    with TestClient(create_app(make_config(tmp_path))) as client:
        upload(
            client,
            "2026-11-01",
            [
                ("alice", "/landing", "2026-11-01T10:00:00Z"),
                ("bob", "/home", "2026-11-01T10:05:00Z"),
            ],
        )
        assert sessions(client, "alice").status_code == 200
        assert sessions(client, "bob").status_code == 200

        r = client.post("/erasure", json={"user_id": "alice"})
        assert r.status_code == 201
        task_id = r.json()["task_id"]

        # hidden immediately, before the background rewrite finishes
        assert sessions(client, "alice").status_code == 404
        # her materialized file is gone; bob's is untouched
        remaining = storage.list_session_files(tmp_path / "data")
        assert len(remaining) == 1
        assert remaining[0] == storage.session_rel_path("bob", 1)
        # other users' sessions are unaffected
        assert sessions(client, "bob").status_code == 200

        wait_task(client, task_id)
        assert sessions(client, "alice").status_code == 404

        # later uploads of alice are blocked and cannot rebuild her sessions
        r = upload(client, "2026-11-02", [("alice", "/x", "2026-11-02T09:00:00Z")])
        assert r.json()["blocked"] == 1
        assert sessions(client, "alice").status_code == 404
        assert storage.list_session_files(tmp_path / "data") == remaining

        # bob's sessions and the per-day download keep working
        assert sessions(client, "bob").json()["sessions"][0]["pages"] == ["/home"]
        r = client.get("/dates/2026-11-01/download")
        assert r.status_code == 200
        assert "bob" in r.text and "alice" not in r.text


def test_sessions_stay_hidden_after_restart(tmp_path):
    config = make_config(tmp_path)
    with TestClient(create_app(config)) as client:
        upload(client, "2026-11-01", [("alice", "/a", "2026-11-01T10:00:00Z")])
        task_id = client.post("/erasure", json={"user_id": "alice"}).json()["task_id"]
        wait_task(client, task_id)
        assert sessions(client, "alice").status_code == 404

    with TestClient(create_app(config)) as client2:
        assert sessions(client2, "alice").status_code == 404
        r = upload(client2, "2026-11-02", [("alice", "/b", "2026-11-02T10:00:00Z")])
        assert r.json()["blocked"] == 1
        assert sessions(client2, "alice").status_code == 404


def test_erasure_of_one_user_keeps_other_users_sessions(tmp_path):
    with TestClient(create_app(make_config(tmp_path))) as client:
        upload(
            client,
            "2026-11-01",
            [
                ("alice", "/a", "2026-11-01T10:00:00Z"),
                ("bob", "/x", "2026-11-01T10:00:05Z"),
                ("carol", "/y", "2026-11-01T10:00:10Z"),
            ],
        )
        bob_before = sessions(client, "bob").json()
        carol_before = sessions(client, "carol").json()

        task_id = client.post("/erasure", json={"user_id": "alice"}).json()["task_id"]
        wait_task(client, task_id)

        # same version, same content: the rewrite did not touch them
        assert sessions(client, "bob").json() == bob_before
        assert sessions(client, "carol").json() == carol_before
        assert sessions(client, "alice").status_code == 404
