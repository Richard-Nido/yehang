import gzip
import io
import json
import os
import sqlite3
import tempfile
import threading
import unittest
from datetime import date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

from fastapi.testclient import TestClient
from PIL import Image

from adapters.puls_protocol import BadRequest, MAX_DECODED, TooLarge, gunzip, is_ms, parse_batch
from beta import coaching, provider, service
from beta.health_sync import create_receiver
from beta.rest import recommend
from beta.timebase import ZONE, local
from core.features import Feature
from storage import health_sync, workspace as ws
from studio import app


def _ms(iso_str: str) -> float:
    return datetime.fromisoformat(iso_str).timestamp() * 1000


class Beta4AuditFixTests(unittest.TestCase):
    def setUp(self):
        self.tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.db_path = Path(self.tmp) / "beta4_fixes.sqlite3"
        self.enterContext(patch.dict(os.environ, YEHANG_DB_PATH=str(self.db_path)))
        self.client = self.enterContext(
            TestClient(app, base_url="http://localhost", headers={"X-Yehang": "1"}, raise_server_exceptions=False)
        )

    def _state(self, **params):
        r = self.client.get("/api/state", params={"profile": service.PERSON, **params})
        self.assertEqual(r.status_code, 200, r.text)
        return r.json()

    # 1. PulsHealth boundary timestamps, end=0, and gzip bomb
    def test_puls_boundary_timestamps_end_zero_and_gzip_bomb(self):
        self.assertFalse(is_ms(True))
        self.assertFalse(is_ms(False))
        self.assertFalse(is_ms(0))
        self.assertTrue(is_ms(-62135596800000))
        self.assertTrue(is_ms(253402300799999))

        for bad_end in (0, False, "bad", 1e25, -62135596800001):
            header = {"schemaVersion": 1, "batchID": str(uuid4()), "type": "HKQuantityTypeIdentifierHeartRate", "sampleCount": 1}
            sample = {
                "uuid": str(uuid4()),
                "type": "HKQuantityTypeIdentifierHeartRate",
                "kind": "quantity",
                "value": 70,
                "unit": "bpm",
                "start": _ms("2026-11-10T10:00+08:00"),
                "end": bad_end,
            }
            with self.subTest(bad_end=bad_end), self.assertRaises(BadRequest):
                parse_batch(json.dumps(header) + "\n" + json.dumps(sample) + "\n")

        uid = str(uuid4())
        headers = {"Authorization": "Bearer sec", "X-Puls-Protocol": "1", "X-User-ID": uid, "Content-Encoding": "gzip"}
        with TestClient(create_receiver("sec")) as sync_client:
            # end=0 must return 400 (never silently accepted as 200)
            b_end0 = gzip.compress((
                json.dumps({"schemaVersion": 1, "batchID": str(uuid4()), "type": "HKQuantityTypeIdentifierHeartRate", "sampleCount": 1}) + "\n"
                + json.dumps({"uuid": str(uuid4()), "type": "HKQuantityTypeIdentifierHeartRate", "kind": "quantity", "value": 70, "unit": "bpm", "start": _ms("2026-11-10T10:00+08:00"), "end": 0}) + "\n"
            ).encode())
            self.assertEqual(sync_client.post("/v1/batches", content=b_end0, headers=headers).status_code, 400)

            # Year 0001 min timestamp must not trigger Windows CRT OSError -> 503
            b_min = gzip.compress((
                json.dumps({"schemaVersion": 1, "batchID": str(uuid4()), "type": "HKQuantityTypeIdentifierHeartRate", "sampleCount": 1}) + "\n"
                + json.dumps({"uuid": str(uuid4()), "type": "HKQuantityTypeIdentifierHeartRate", "kind": "quantity", "value": 70, "unit": "bpm", "start": -62135596800000, "end": -62135596800000}) + "\n"
            ).encode())
            r_min = sync_client.post("/v1/batches", content=b_min, headers=headers)
            self.assertEqual(r_min.status_code, 200, r_min.text)

            # Year 9999 max UTC -> +08:00 overflows year 9999 -> must return 400 (never 503)
            b_max = gzip.compress((
                json.dumps({"schemaVersion": 1, "batchID": str(uuid4()), "type": "HKQuantityTypeIdentifierHeartRate", "sampleCount": 1}) + "\n"
                + json.dumps({"uuid": str(uuid4()), "type": "HKQuantityTypeIdentifierHeartRate", "kind": "quantity", "value": 70, "unit": "bpm", "start": 253402300799999, "end": 253402300799999}) + "\n"
            ).encode())
            r_max = sync_client.post("/v1/batches", content=b_max, headers=headers)
            self.assertEqual(r_max.status_code, 400, r_max.text)

            # Gzip bomb (> MAX_DECODED) must return 413
            bomb = gzip.compress(b"\n" * (MAX_DECODED + 4096))
            with self.assertRaises(TooLarge):
                gunzip(bomb)
            r_bomb = sync_client.post("/v1/batches", content=bomb, headers=headers)
            self.assertEqual(r_bomb.status_code, 413)

        # Direct storage.health_sync.instant boundary check
        self.assertIn("0001-01-01", health_sync.instant(-62135596800000))
        with self.assertRaises(ValueError):
            health_sync.instant(253402300799999)
        with self.assertRaises(ValueError):
            health_sync.instant(float("nan"))

    # 2. S4B: 7-day chart 28-day baseline truncation fix
    def test_s4b_7day_chart_28day_baseline_consistent_across_selected_days(self):
        rows = []
        dates = [date(2026, 10, 7) + timedelta(days=i) for i in range(14)] + [
            date(2026, 11, 4) + timedelta(days=i) for i in range(13)
        ]
        for d in dates:
            rows.append({
                "id": f"sl_{d}", "metric": "sleep", "source": "watch_1", "value": "core", "unit": "stage",
                "start": f"{d}T00:00+08:00", "end": f"{d}T07:30+08:00",
            })
            rows.append({
                "id": f"rhr_{d}", "metric": "resting_hr", "source": "watch_1", "value": 58.0, "unit": "bpm",
                "start": f"{d}T08:00+08:00", "end": f"{d}T08:05+08:00",
            })
            for k in (1, 2):
                rows.append({
                    "id": f"hrv_{d}_{k}", "metric": "hrv_sdnn", "source": "watch_1", "value": 55.0, "unit": "ms",
                    "start": f"{d}T02:0{k}+08:00", "end": f"{d}T02:0{k}+08:00",
                })
        with ws.open_workspace() as db:
            service.setup(db)
            ws.confirm(db, service.PERSON, "s4b", rows, {"mode": "personal"})
            snap_10 = service.snapshot(db, service.PERSON, selected="2026-11-10", clock="2026-11-16T10:00+08:00")
            snap_09 = service.snapshot(db, service.PERSON, selected="2026-11-09", clock="2026-11-16T10:00+08:00")

        self.assertEqual(snap_10["days"][0], "2026-11-04")
        self.assertEqual(snap_09["days"][1], "2026-11-04")
        self.assertIsNotNone(snap_10["series"]["recovery"][0])
        self.assertIsNotNone(snap_10["series"]["stress"][0])
        self.assertEqual(snap_10["series"]["recovery"][0], snap_09["series"]["recovery"][1])
        self.assertEqual(snap_10["series"]["stress"][0], snap_09["series"]["stress"][1])

    # 3. S10B: Cross-midnight steps/active_energy on historical selected (>6d ago)
    def test_s10b_cross_midnight_cumulative_on_historical_selected(self):
        rows = [
            {
                "id": "st_cross", "metric": "steps", "source": "watch_1", "value": 1000, "unit": "count",
                "start": "2026-11-01T23:50:00+08:00", "end": "2026-11-02T00:10:00+08:00",
            },
            {
                "id": "ae_cross", "metric": "active_energy", "source": "watch_1", "value": 40.0, "unit": "kcal",
                "start": "2026-11-01T23:40:00+08:00", "end": "2026-11-02T00:20:00+08:00",
            },
            {
                "id": "st_next", "metric": "steps", "source": "watch_1", "value": 300, "unit": "count",
                "start": "2026-11-02T10:00:00+08:00", "end": "2026-11-02T10:10:00+08:00",
            },
            {
                "id": "ae_next", "metric": "active_energy", "source": "watch_1", "value": 10.0, "unit": "kcal",
                "start": "2026-11-02T10:00:00+08:00", "end": "2026-11-02T10:10:00+08:00",
            },
        ]
        with ws.open_workspace() as db:
            service.setup(db)
            ws.confirm(db, service.PERSON, "s10b", rows, {"mode": "personal"})
            s1 = service.snapshot(db, service.PERSON, selected="2026-11-01", clock="2026-11-16T10:00+08:00")
            s2 = service.snapshot(db, service.PERSON, selected="2026-11-02", clock="2026-11-16T10:00+08:00")

        self.assertEqual(s1["series"]["steps"][-1], 500.0)
        self.assertEqual(s1["series"]["active_energy"][-1], 20.0)
        self.assertEqual(s1["series"]["steps"][-1], s2["series"]["steps"][-2])
        self.assertEqual(s2["series"]["steps"][-1], 800.0)

    # 4. S6: Skipped ("跳过") plans excluded from active plans/recommend/windows, kept in reviews
    def test_s6_skipped_plan_does_not_block_recommendations_or_remain_active(self):
        rev = self._state()["revision"]
        pid = self.client.post("/api/plans", json={
            "profile": service.PERSON, "revision": rev,
            "start": "2026-11-05T14:00+08:00", "end": "2026-11-05T14:20+08:00",
        }).json()["id"]

        before = self._state(clock="2026-11-05T10:00+08:00", week="2026-11-05")
        self.assertEqual(len(before["plans"]), 1)
        self.assertNotEqual(before["recommendation"]["start"], "2026-11-05T14:00+08:00")

        # Skip at real wall clock (after 2026-11-05)
        self.assertEqual(self.client.post("/api/feedback", json={
            "profile": service.PERSON, "id": pid, "version": 1, "basisVersion": 1,
            "feedbackRev": 0, "status": "跳过",
        }).status_code, 200)

        # In live view (or clock after plan end), skipped plan is gone from plans & no longer blocks
        # Create a future plan relative to wall-clock so plans[] check exercises active list directly
        future_start = (datetime.now(ZONE) + timedelta(hours=3)).replace(hour=14, minute=0, second=0, microsecond=0)
        if future_start <= datetime.now(ZONE):
            future_start += timedelta(days=1)
        future_end = future_start + timedelta(minutes=20)
        rev = self._state()["revision"]
        pid2 = self.client.post("/api/plans", json={
            "profile": service.PERSON, "revision": rev,
            "start": future_start.isoformat(), "end": future_end.isoformat(),
        }).json()["id"]
        self.assertEqual(self.client.post("/api/feedback", json={
            "profile": service.PERSON, "id": pid2, "version": 1, "basisVersion": 1,
            "feedbackRev": 0, "status": "跳过",
        }).status_code, 200)

        after = self._state(week=future_start.date().isoformat())
        self.assertFalse(any(p["id"] == pid2 for p in after["plans"]))
        rev_item = next(r for r in after["reviews"] if r["id"] == pid2)
        self.assertEqual(rev_item["status"], "跳过")
        self.assertEqual(rev_item["evidence"]["state"], "已跳过")
        # User can still update feedback on #review from 跳过 -> 完成
        self.assertEqual(self.client.post("/api/feedback", json={
            "profile": service.PERSON, "id": pid2, "version": rev_item["version"],
            "basisVersion": rev_item["basisVersion"], "feedbackRev": rev_item["feedbackRev"],
            "status": "完成", "fatigue": 2,
        }).status_code, 200)
        after2 = self._state(week=future_start.date().isoformat())
        self.assertTrue(any(p["id"] == pid2 for p in after2["plans"]))

    # 5. S7: Historical clock isolation (in-progress feedback, future-created/edited plans, target_sleep)
    def test_s7_historical_clock_isolation(self):
        rev = self._state()["revision"]
        # 7A: in-progress plan 10:00..10:30 with feedback recorded later
        p_inprog = self.client.post("/api/plans", json={
            "profile": service.PERSON, "revision": rev,
            "clock": "2026-11-05T09:00+08:00",
            "start": "2026-11-05T10:00+08:00", "end": "2026-11-05T10:30+08:00",
        }).json()["id"]
        self.assertEqual(self.client.post("/api/feedback", json={
            "profile": service.PERSON, "id": p_inprog, "version": 1, "basisVersion": 1,
            "feedbackRev": 0, "status": "完成", "fatigue": 2, "note": "未来填写的已完成反馈",
        }).status_code, 200)

        # 7B: plan edited in the future + plan created in the future
        rev = self._state()["revision"]
        p_edit = self.client.post("/api/plans", json={
            "profile": service.PERSON, "revision": rev,
            "clock": "2026-11-05T09:00+08:00",
            "start": "2026-11-05T14:00+08:00", "end": "2026-11-05T14:20+08:00",
        }).json()["id"]
        rev = self._state()["revision"]
        self.assertEqual(self.client.post("/api/plans", json={
            "profile": service.PERSON, "revision": rev, "id": p_edit,
            "clock": "2026-11-05T13:00+08:00",
            "start": "2026-11-05T15:00+08:00", "end": "2026-11-05T15:20+08:00",
        }).status_code, 200)
        rev = self._state()["revision"]
        p_future = self.client.post("/api/plans", json={
            "profile": service.PERSON, "revision": rev,
            "clock": "2026-11-05T13:00+08:00",
            "start": "2026-11-05T16:00+08:00", "end": "2026-11-05T16:20+08:00",
        }).json()["id"]

        # 7C: target_sleep set at 2026-11-09 for 2026-11-10 (within 7d of Nov 5!)
        rev = self._state()["revision"]
        self.assertEqual(self.client.post("/api/coaching", json={
            "profile": service.PERSON, "revision": rev,
            "clock": "2026-11-09T10:00+08:00",
            "target_sleep": "2026-11-10T23:00+08:00",
            "caffeine_mode": "usual",
        }).status_code, 200)

        past = self._state(clock="2026-11-05T10:15+08:00", week="2026-11-05")
        revs = {r["id"]: r for r in past["reviews"]}
        plans = {p["id"]: p for p in past["plans"]}

        # 7A assertions
        self.assertEqual(revs[p_inprog]["status"], "未反馈")
        self.assertIsNone(revs[p_inprog]["fatigue"])
        self.assertEqual(revs[p_inprog]["note"], "")
        self.assertEqual(revs[p_inprog]["evidence"]["state"], "已开放执行反馈 · 等待设备记录")

        # 7B assertions
        self.assertNotIn(p_future, plans)
        self.assertNotIn(p_future, revs)
        self.assertEqual(plans[p_edit]["start"], "2026-11-05T14:00+08:00")
        self.assertEqual(revs[p_edit]["start"], "2026-11-05T14:00+08:00")
        self.assertEqual(revs[p_edit]["version"], 1)

        # 7C assertions
        self.assertIsNone(past["availability"]["until"])
        self.assertEqual(past["coaching"]["caffeine"]["status"], "needs_sleep_target")
        self.assertIsNone(past["coaching"]["preferences"]["target_sleep"])

        # After completion & edits (13:30), v2 and feedback are visible
        later = self._state(clock="2026-11-05T13:30+08:00", week="2026-11-05")
        later_revs = {r["id"]: r for r in later["reviews"]}
        later_plans = {p["id"]: p for p in later["plans"]}
        self.assertEqual(later_revs[p_inprog]["status"], "完成")
        self.assertEqual(later_plans[p_edit]["start"], "2026-11-05T15:00+08:00")
        self.assertIn(p_future, later_plans)

    # 6. S5B: Pre-night-shift prophylactic nap anchor
    def test_s5b_pre_night_shift_prophylactic_nap_beats_afternoon_1400(self):
        now = local("2026-11-03T10:00+08:00")
        blocks = [{"kind": "night", "start": "2026-11-03T22:00+08:00", "end": "2026-11-04T07:00+08:00"}]
        fs_normal = {m: {} for m in ("sleep", "sleep_hrv", "hrv_sdnn", "resting_hr")}
        rec_normal = recommend(now, blocks, [], fs_normal, {})
        self.assertEqual(rec_normal["start"], "2026-11-03T20:30+08:00")
        self.assertEqual(rec_normal["minutes"], 20)

        fs_short = {m: {} for m in ("sleep", "sleep_hrv", "hrv_sdnn", "resting_hr")}
        fs_short["sleep"][date(2026, 11, 3)] = Feature(300, 1)
        rec_short = recommend(now, blocks, [], fs_short, {})
        self.assertEqual(rec_short["start"], "2026-11-03T20:30+08:00")
        self.assertEqual(rec_short["minutes"], 30)
        self.assertIn("夜班", rec_short["reason"])

    # 7. provider.py & health_sync.py robustness, RGBA PNG, samples_source index, packaging, launch_studio
    def test_provider_models_complete_rgba_and_corrupt_local_json(self):
        # /api/models returning list JSON -> 400 (not 500)
        fake_list_resp = SimpleNamespace(is_success=True, status_code=200, json=lambda: [{"id": "m1"}])
        with patch.object(provider.httpx, "Client") as mock_client:
            mock_client.return_value.__enter__.return_value.request.return_value = fake_list_resp
            r = self.client.post("/api/models", json={"base": "http://127.0.0.1:9999/v1", "protocol": "chat", "key": "k"})
            self.assertEqual(r.status_code, 400)
            self.assertIn("模型列表", r.json()["error"])

        # complete() with content: None or malformed response -> friendly ValueError (no TypeError/KeyError)
        cfg = dict(base="https://example.invalid/v1", model="m", protocol="chat")
        for bad_resp in ({"choices": [{"message": {"content": None}}]}, {"choices": []}, []):
            with (
                self.subTest(bad_resp=bad_resp),
                patch.object(provider, "saved", return_value=cfg),
                patch.object(provider, "secret", return_value="k"),
                patch.object(provider, "request", return_value=bad_resp),
                self.assertRaises(ValueError),
            ):
                provider.complete("hello")

        # Transparent RGBA PNG composites onto white background instead of black
        rgba = Image.new("RGBA", (32, 32), (0, 0, 0, 0))
        for x in range(8, 24):
            rgba.putpixel((x, 16), (0, 0, 0, 255))
        import base64
        decoded = Image.open(io.BytesIO(base64.b64decode(provider.encoded(rgba))))
        self.assertGreater(decoded.getpixel((0, 0))[0], 240)
        self.assertLess(decoded.getpixel((16, 16))[0], 30)

        # Corrupt provider.json and health-sync-token.json -> friendly Chinese 400
        (self.db_path.parent / "provider.json").write_text("{bad json", encoding="utf-8")
        r_prov = self.client.get("/api/provider")
        self.assertEqual(r_prov.status_code, 400)
        self.assertNotIn("Expecting property name", r_prov.json()["error"])

        (self.db_path.parent / "health-sync-token.json").write_text("{corrupt", encoding="utf-8")
        r_sync = self.client.post("/api/health-sync", json={"action": "start", "port": 0})
        self.assertEqual(r_sync.status_code, 400)
        self.assertNotIn("Expecting property name", r_sync.json()["error"])

    def test_samples_source_index_and_packaging_and_launcher(self):
        with ws.open_workspace() as db:
            idxs = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='index'")}
            self.assertIn("samples_source", idxs)
            plan = [r["detail"] for r in db.execute("EXPLAIN QUERY PLAN SELECT DISTINCT source FROM samples WHERE profile_id=?", (service.PERSON,))]
            self.assertTrue(any("samples_source" in d for d in plan), plan)

        root = Path(__file__).resolve().parents[1]
        self.assertIn("0.1.0-beta.4", (root / "packaging" / "build-macos.sh").read_text(encoding="utf-8"))
        macos_spec = (root / "packaging" / "macos.spec").read_text(encoding="utf-8")
        self.assertIn("0.1.0-beta.4", macos_spec)
        self.assertIn("0.1.0.4", macos_spec)
        self.assertIn("controller.stop()", (root / "launch_studio.py").read_text(encoding="utf-8"))

    # 8. Legacy v0->v5 & v4->v5 migrations + concurrent apply_batch & snapshot
    def test_legacy_v0_and_v4_migrations_to_v5(self):
        v0_path = Path(self.tmp) / "v0.sqlite3"
        conn = sqlite3.connect(v0_path)
        conn.executescript("""
            CREATE TABLE profiles (profile_id TEXT PRIMARY KEY, mode TEXT NOT NULL);
            CREATE TABLE imports (profile_id TEXT NOT NULL, token TEXT NOT NULL, batch TEXT NOT NULL);
            CREATE TABLE samples (
                profile_id TEXT NOT NULL, batch TEXT NOT NULL, id TEXT NOT NULL,
                metric TEXT NOT NULL, source TEXT NOT NULL, value TEXT NOT NULL,
                unit TEXT NOT NULL, start TEXT NOT NULL, end TEXT NOT NULL
            );
            INSERT INTO profiles VALUES ('personal-main', 'personal');
            INSERT INTO imports VALUES ('personal-main', 't1', 'b1');
            INSERT INTO samples VALUES (
                'personal-main', 'b1', 'id1', 'heart_rate', 'watch_1',
                '72', 'bpm', '2026-11-01T10:00:00+08:00', '2026-11-01T10:00:00+08:00'
            );
        """)
        conn.close()
        with patch.dict(os.environ, YEHANG_DB_PATH=str(v0_path)):
            with ws.open_workspace() as db:
                self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 5)
                self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(), [])
                self.assertEqual(db.execute("SELECT count(*) FROM samples").fetchone()[0], 1)
                idxs = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='index'")}
                self.assertTrue({"identities_content", "conflicts_identity", "samples_source"}.issubset(idxs))

        # v4 -> v5 + coaching_preferences without set_clock column
        v4_path = Path(self.tmp) / "v4.sqlite3"
        with patch.dict(os.environ, YEHANG_DB_PATH=str(v4_path)):
            with ws.open_workspace() as db:
                db.execute("DROP TABLE IF EXISTS feedback")
                db.execute("DROP TABLE IF EXISTS explanation_replays")
                db.execute("DROP TABLE IF EXISTS coaching_preferences")
                db.execute("CREATE TABLE coaching_preferences (profile_id TEXT PRIMARY KEY REFERENCES profiles, target_sleep TEXT, caffeine_mode TEXT NOT NULL DEFAULT 'off')")
                db.execute("DROP INDEX samples_source")
                db.execute("DROP INDEX identities_content")
                db.execute("PRAGMA user_version = 4")
            with ws.open_workspace() as db:
                service.setup(db)
                self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 5)
                idxs = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='index'")}
                self.assertTrue({"identities_content", "conflicts_identity", "samples_source"}.issubset(idxs))
                cols = {r[1] for r in db.execute("PRAGMA table_info(coaching_preferences)")}
                self.assertIn("set_clock", cols)

    def test_concurrent_apply_batch_and_snapshot_threads(self):
        with ws.open_workspace() as db:
            service.setup(db)
        errors = []
        uid = str(uuid4())

        def writer(idx):
            try:
                batch = {
                    "header": {"schemaVersion": 1, "batchID": str(uuid4()), "type": "HKQuantityTypeIdentifierHeartRate"},
                    "samples": [{
                        "uuid": str(uuid4()),
                        "type": "HKQuantityTypeIdentifierHeartRate",
                        "kind": "quantity",
                        "value": 65 + idx,
                        "unit": "bpm",
                        "start": _ms("2026-11-10T10:00+08:00") + idx * 60000,
                        "end": _ms("2026-11-10T10:00+08:00") + idx * 60000,
                        "sourceName": "Apple Watch",
                        "device": "Apple Watch",
                    }],
                    "deletions": [], "routes": [], "series": [],
                    "aggregates": [], "activitySummaries": [], "profile": None,
                }
                with ws.open_workspace() as db:
                    health_sync.apply_batch(db, batch, uid)
            except Exception as exc:
                errors.append(exc)

        def reader():
            try:
                with ws.open_workspace() as db:
                    service.snapshot(db, service.PERSON)
            except Exception as exc:
                errors.append(exc)

        threads = [threading.Thread(target=writer, args=(i,)) for i in range(6)] + [
            threading.Thread(target=reader) for _ in range(6)
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=15)
        self.assertEqual(errors, [])


if __name__ == "__main__":
    unittest.main()
