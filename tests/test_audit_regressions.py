import gzip
import json
import os
import sqlite3
import tempfile
import time
import unittest
from datetime import date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4
import socket

from fastapi.testclient import TestClient
from keyring.errors import KeyringError

from beta import coaching, history, imports, lan, provider, service
from beta.health_sync import create_receiver
from beta.rest import followup
from beta.timebase import ZONE, local
from core.features import daily_features
from storage import schedule, workspace as ws
from studio import app


def _ms(iso_str: str) -> float:
    return datetime.fromisoformat(iso_str).timestamp() * 1000


class AuditRegressionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.db_path = Path(self.tmp) / "audit.sqlite3"
        self.enterContext(patch.dict(os.environ, YEHANG_DB_PATH=str(self.db_path)))
        self.client = self.enterContext(
            TestClient(app, base_url="http://localhost", headers={"X-Yehang": "1"})
        )

    def _state(self, **params):
        r = self.client.get("/api/state", params={"profile": service.PERSON, **params})
        self.assertEqual(r.status_code, 200, r.text)
        return r.json()

    # 1. Storage, Indexing, WAL & Clear+Resync
    def test_v5_indexes_wal_and_existing_v5_upgrade(self):
        with ws.open_workspace() as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 5)
            self.assertEqual(db.execute("PRAGMA journal_mode").fetchone()[0].lower(), "wal")
            self.assertEqual(db.execute("PRAGMA busy_timeout").fetchone()[0], 30000)
            idxs = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='index'")}
            self.assertIn("identities_content", idxs)
            self.assertIn("conflicts_identity", idxs)
            db.execute("DROP INDEX identities_content")
            db.execute("DROP INDEX conflicts_identity")

        # Existing v5 DB without indexes must acquire them idempotently on reopen.
        with ws.open_workspace() as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 5)
            idxs = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='index'")}
            self.assertIn("identities_content", idxs)
            self.assertIn("conflicts_identity", idxs)

    def test_history_clear_cascade_uses_identities_index(self):
        with ws.open_workspace() as db:
            service.setup(db)
            rows = [
                {
                    "id": f"hr_{i}",
                    "metric": "heart_rate",
                    "source": "watch_1",
                    "value": 60 + (i % 20),
                    "unit": "bpm",
                    "start": (local("2026-11-01T00:00+08:00") + timedelta(minutes=i)).isoformat(),
                    "end": (local("2026-11-01T00:00+08:00") + timedelta(minutes=i)).isoformat(),
                }
                for i in range(4000)
            ]
            ws.confirm(db, service.PERSON, "batch-perf", rows, {"mode": "personal"})
            plan = [
                r["detail"]
                for r in db.execute(
                    "EXPLAIN QUERY PLAN SELECT 1 FROM identities WHERE profile_id=? AND content=?",
                    (service.PERSON, "x"),
                )
            ]
            self.assertTrue(any("identities_content" in d for d in plan), plan)
            rev = ws.revision(db, service.PERSON)
            t0 = time.perf_counter()
            history.clear(db, service.PERSON, "health", rev)
            elapsed = time.perf_counter() - t0
            self.assertLess(elapsed, 2.0)
            self.assertEqual(db.execute("SELECT count(*) FROM samples WHERE profile_id=?", (service.PERSON,)).fetchone()[0], 0)

    def test_history_clear_health_clears_sync_and_allows_resync(self):
        uid = str(uuid4())
        bid = str(uuid4())
        headers = {
            "Authorization": "Bearer sec",
            "X-Puls-Protocol": "1",
            "X-User-ID": uid,
            "Content-Encoding": "gzip",
        }
        header = {
            "schemaVersion": 1,
            "batchID": bid,
            "type": "HKQuantityTypeIdentifierHeartRate",
            "sampleCount": 1,
            "deletionCount": 0,
        }
        sample = {
            "uuid": str(uuid4()),
            "type": "HKQuantityTypeIdentifierHeartRate",
            "kind": "quantity",
            "value": 72,
            "unit": "bpm",
            "start": _ms("2026-11-10T10:00+08:00"),
            "end": _ms("2026-11-10T10:01+08:00"),
            "sourceName": "Apple Watch",
            "device": "Apple Watch",
        }
        payload = gzip.compress((json.dumps(header) + "\n" + json.dumps(sample) + "\n").encode())

        with TestClient(create_receiver("sec")) as sync_client:
            r1 = sync_client.post("/v1/batches", content=payload, headers=headers)
            self.assertEqual(r1.status_code, 200)
            self.assertEqual(r1.json()["accepted"], 1)

            rev = self._state()["revision"]
            clr = self.client.post(
                "/api/history/clear",
                json={"profile": service.PERSON, "group": "health", "revision": rev},
            )
            self.assertEqual(clr.status_code, 200, clr.text)

            with ws.open_workspace() as db:
                self.assertEqual(db.execute("SELECT count(*) FROM samples WHERE profile_id=?", (service.PERSON,)).fetchone()[0], 0)
                self.assertEqual(db.execute("SELECT count(*) FROM health_sync_batches").fetchone()[0], 0)
                self.assertEqual(db.execute("SELECT count(*) FROM health_sync_ids").fetchone()[0], 0)
                self.assertEqual(db.execute("SELECT count(*) FROM health_sync_sources").fetchone()[0], 0)
                self.assertEqual(db.execute("SELECT count(*) FROM health_sync_owner").fetchone()[0], 0)

            r2 = sync_client.post("/v1/batches", content=payload, headers=headers)
            self.assertEqual(r2.status_code, 200)
            self.assertFalse(r2.json().get("replayed", False))
            self.assertEqual(r2.json()["accepted"], 1)
            with ws.open_workspace() as db:
                self.assertEqual(db.execute("SELECT count(*) FROM samples WHERE profile_id=?", (service.PERSON,)).fetchone()[0], 1)

    def test_wal_concurrent_reader_does_not_block_on_writer(self):
        with ws.open_workspace() as writer:
            writer.execute("BEGIN IMMEDIATE")
            writer.execute("INSERT INTO profiles(profile_id, mode) VALUES (?, 'personal') ON CONFLICT DO NOTHING", (service.PERSON,))
            reader = sqlite3.connect(self.db_path, timeout=1)
            try:
                rows = reader.execute("SELECT profile_id FROM profiles").fetchall()
                self.assertEqual(len(rows), 1)
            finally:
                reader.close()
            writer.rollback()

    # 2. Multi-source recency & cumulative overlap
    def test_selected_sources_prefers_recent_and_stage_bearing(self):
        rows = []
        # Older source with more rows (10 days)
        for i in range(10):
            d = f"2026-11-{10 + i:02d}"
            rows.append({
                "metric": "sleep", "source": "watch_2", "value": "core",
                "start": f"{d}T00:00+08:00", "end": f"{d}T07:00+08:00", "excluded": 0,
            })
        # Newer source with fewer rows (3 days)
        for i in range(3):
            d = f"2026-11-{24 + i:02d}"
            rows.append({
                "metric": "sleep", "source": "watch_4", "value": "core",
                "start": f"{d}T00:00+08:00", "end": f"{d}T07:00+08:00", "excluded": 0,
            })
        # Same recent date but in_bed-only with higher count
        for i in range(6):
            rows.append({
                "metric": "sleep", "source": "other_1", "value": "in_bed",
                "start": f"2026-11-26T00:0{i}+08:00", "end": f"2026-11-26T01:0{i}+08:00", "excluded": 0,
            })
        self.assertEqual(service.selected_sources(rows, {})["sleep"], "watch_4")
        self.assertEqual(service.selected_sources(rows, {"sleep": "watch_2"})["sleep"], "watch_2")

    def test_cumulative_overlap_dedup_and_merge(self):
        rows = [
            # Exact duplicate (should dedup, not double)
            {"metric": "steps", "source": "watch_1", "value": 500, "start": "2026-11-16T08:00:00+08:00", "end": "2026-11-16T08:10:00+08:00", "excluded": 0},
            {"metric": "steps", "source": "watch_1", "value": 500, "start": "2026-11-16T08:00:00+08:00", "end": "2026-11-16T08:10:00+08:00", "excluded": 0},
            # Minor boundary overlap (10:00-10:20=1000, 10:15-10:30=600 -> 1000 + 400 = 1400)
            {"metric": "active_energy", "source": "watch_5", "value": 100.0, "start": "2026-11-16T10:00:00+08:00", "end": "2026-11-16T10:20:00+08:00", "excluded": 0},
            {"metric": "active_energy", "source": "watch_5", "value": 60.0, "start": "2026-11-16T10:15:00+08:00", "end": "2026-11-16T10:30:00+08:00", "excluded": 0},
            # Contained sub-interval (should not double count)
            {"metric": "active_energy", "source": "watch_5", "value": 20.0, "start": "2026-11-16T10:02:00+08:00", "end": "2026-11-16T10:04:00+08:00", "excluded": 0},
        ]
        feats = daily_features(rows, {"steps": "watch_1", "active_energy": "watch_5"}, ZONE.key)
        d = date(2026, 11, 16)
        self.assertEqual(feats["steps"][d].value, 500)
        self.assertAlmostEqual(feats["active_energy"][d].value, 140.0, places=5)

    # 3. Historical Clock Isolation & Followup
    def test_clock_masks_future_feedback_and_far_future_target_sleep(self):
        rev = self._state()["revision"]
        p1 = self.client.post("/api/plans", json={
            "profile": service.PERSON, "revision": rev,
            "start": "2026-11-05T14:00+08:00", "end": "2026-11-05T14:20+08:00",
        }).json()["id"]
        rev = self._state()["revision"]
        p2 = self.client.post("/api/plans", json={
            "profile": service.PERSON, "revision": rev,
            "start": "2026-11-05T15:00+08:00", "end": "2026-11-05T15:20+08:00",
        }).json()["id"]
        self.assertEqual(self.client.post("/api/feedback", json={
            "profile": service.PERSON, "id": p1, "version": 1, "basisVersion": 1,
            "feedbackRev": 0, "status": "完成", "fatigue": 5, "note": "未来填写的反馈",
        }).status_code, 200)
        self.assertEqual(self.client.post("/api/feedback", json={
            "profile": service.PERSON, "id": p2, "version": 1, "basisVersion": 1,
            "feedbackRev": 0, "status": "跳过",
        }).status_code, 200)
        rev = self._state()["revision"]
        self.assertEqual(self.client.post("/api/coaching", json={
            "profile": service.PERSON, "revision": rev,
            "clock": "2026-11-14T10:00+08:00",
            "target_sleep": "2026-11-15T23:00+08:00",
            "caffeine_mode": "usual",
        }).status_code, 200)

        past = self._state(clock="2026-11-05T10:00+08:00", week="2026-11-05")
        revs = {r["id"]: r for r in past["reviews"]}
        self.assertEqual(revs[p1]["status"], "未反馈")
        self.assertIsNone(revs[p1]["fatigue"])
        self.assertEqual(revs[p1]["note"], "")
        self.assertEqual(revs[p2]["status"], "未反馈")
        self.assertNotEqual(revs[p2]["evidence"]["state"], "已跳过")
        self.assertIsNone(past["availability"]["until"])
        self.assertEqual(past["coaching"]["caffeine"]["status"], "needs_sleep_target")

    def test_coaching_aligns_yesterday_signals_when_clock_none(self):
        yesterday = date.today() - timedelta(days=1)
        rows = []
        for i in range(1, 16):
            d = yesterday - timedelta(days=i)
            rows.append({
                "id": f"sl_{i}", "metric": "sleep", "source": "watch_1", "value": "core", "unit": "stage",
                "start": f"{d}T00:00+08:00", "end": f"{d}T07:30+08:00",
            })
            rows.append({
                "id": f"rhr_{i}", "metric": "resting_hr", "source": "watch_1", "value": 55.0, "unit": "bpm",
                "start": f"{d}T08:00+08:00", "end": f"{d}T18:00+08:00",
            })
            for k in (1, 2):
                rows.append({
                    "id": f"hrv_{i}_{k}", "metric": "hrv_sdnn", "source": "watch_1", "value": 60.0, "unit": "ms",
                    "start": f"{d}T02:0{k}+08:00", "end": f"{d}T02:0{k}+08:00",
                })
        # Yesterday has elevated RHR (+4 SD) and depressed HRV
        rows.append({
            "id": "sl_y", "metric": "sleep", "source": "watch_1", "value": "core", "unit": "stage",
            "start": f"{yesterday}T00:00+08:00", "end": f"{yesterday}T07:30+08:00",
        })
        rows.append({
            "id": "rhr_y", "metric": "resting_hr", "source": "watch_1", "value": 68.0, "unit": "bpm",
            "start": f"{yesterday}T08:00+08:00", "end": f"{yesterday}T18:00+08:00",
        })
        for k in (1, 2):
            rows.append({
                "id": f"hrv_y_{k}", "metric": "hrv_sdnn", "source": "watch_1", "value": 30.0, "unit": "ms",
                "start": f"{yesterday}T02:0{k}+08:00", "end": f"{yesterday}T02:0{k}+08:00",
            })
        with ws.open_workspace() as db:
            service.setup(db)
            ws.confirm(db, service.PERSON, "b-yest", rows, {"mode": "personal"})
        snap = self._state()
        self.assertEqual(snap["day"], str(yesterday))
        self.assertTrue(any(s["metric"] == "resting_hr" for s in snap["notable_signals"]))
        check_card = next((c for c in snap["coaching"]["cards"] if c["kind"] == "check"), None)
        self.assertIsNotNone(check_card)
        self.assertEqual(check_card["title"], "先核对身体感受")

    def _seed_coaching_baseline(self, start_day: date, count: int, sleep_end_hour="07:30", rhr=60.0, hrv=50.0):
        rows = []
        for i in range(count):
            d = start_day + timedelta(days=i)
            rows.append({
                "id": f"sl_{d}", "metric": "sleep", "source": "watch_1", "value": "core", "unit": "stage",
                "start": f"{d}T00:00+08:00", "end": f"{d}T{sleep_end_hour}+08:00",
            })
            rows.append({
                "id": f"rhr_{d}", "metric": "resting_hr", "source": "watch_1", "value": rhr, "unit": "bpm",
                "start": f"{d}T08:00+08:00", "end": f"{d}T08:05+08:00",
            })
            for k in (1, 2):
                rows.append({
                    "id": f"hrv_{d}_{k}", "metric": "hrv_sdnn", "source": "watch_1", "value": hrv, "unit": "ms",
                    "start": f"{d}T02:0{k}+08:00", "end": f"{d}T02:0{k}+08:00",
                })
        return rows

    def test_coaching_case_a_today_hr_without_today_sleep_aligns_check_to_today(self):
        # Nov 1..15 normal baseline + complete sleep; Nov 16 abnormal RHR/HRV only (no sleep yet).
        rows = self._seed_coaching_baseline(date(2026, 11, 1), 15)
        rows.append({
            "id": "rhr_today", "metric": "resting_hr", "source": "watch_1", "value": 75.0, "unit": "bpm",
            "start": "2026-11-16T08:00+08:00", "end": "2026-11-16T08:05+08:00",
        })
        for k in (1, 2):
            rows.append({
                "id": f"hrv_today_{k}", "metric": "hrv_sdnn", "source": "watch_1", "value": 20.0, "unit": "ms",
                "start": f"2026-11-16T02:0{k}+08:00", "end": f"2026-11-16T02:0{k}+08:00",
            })
        with ws.open_workspace() as db:
            service.setup(db)
            ws.confirm(db, service.PERSON, "case-a", rows, {"mode": "personal"})
            snap = service.snapshot(db, service.PERSON, clock="2026-11-16T10:00:00+08:00")
            snap_selected = service.snapshot(
                db, service.PERSON, selected="2026-11-10", clock="2026-11-16T10:00:00+08:00"
            )
            feats = service.observations(
                db, service.PERSON, local("2026-10-10T00:00+08:00"), local("2026-11-16T10:00+08:00"), {}
            )

        self.assertEqual(snap["day"], "2026-11-16")
        self.assertEqual({s["metric"] for s in snap["notable_signals"]}, {"resting_hr", "hrv_sdnn"})
        assess_card = next(c for c in snap["coaching"]["cards"] if c["kind"] == "assessment")
        self.assertIn("11/15", assess_card["text"])
        check_card = next((c for c in snap["coaching"]["cards"] if c["kind"] == "check"), None)
        self.assertIsNotNone(check_card)
        self.assertEqual(check_card["title"], "先核对身体感受")
        self.assertIn("今天静息心率偏高、HRV 偏低于个人参照", check_card["text"])

        # Even when selected is set (service passes day=None), check card must stay aligned to today.
        sel_check = next((c for c in snap_selected["coaching"]["cards"] if c["kind"] == "check"), None)
        self.assertIsNotNone(sel_check)
        self.assertEqual(sel_check["title"], "先核对身体感受")
        self.assertIn("今天静息心率偏高", sel_check["text"])

        direct = coaching.build(
            "2026-11-16T10:00:00+08:00", feats, {}, [], [], [],
            {"target_sleep": None, "caffeine_mode": "off"}, None, {"assumed": True}, day=None,
        )
        direct_check = next((c for c in direct["cards"] if c["kind"] == "check"), None)
        self.assertIsNotNone(direct_check)
        self.assertEqual(direct_check["title"], "先核对身体感受")
        self.assertIn("今天静息心率偏高", direct_check["text"])

    def test_coaching_case_b_today_sleep_only_falls_back_check_to_yesterday(self):
        # Nov 1..14 normal baseline; Nov 15 abnormal RHR/HRV + sleep; Nov 16 sleep only (no HR/HRV).
        rows = self._seed_coaching_baseline(date(2026, 11, 1), 14)
        rows.append({
            "id": "sl_yest", "metric": "sleep", "source": "watch_1", "value": "core", "unit": "stage",
            "start": "2026-11-15T00:00+08:00", "end": "2026-11-15T07:30+08:00",
        })
        rows.append({
            "id": "rhr_yest", "metric": "resting_hr", "source": "watch_1", "value": 75.0, "unit": "bpm",
            "start": "2026-11-15T08:00+08:00", "end": "2026-11-15T08:05+08:00",
        })
        for k in (1, 2):
            rows.append({
                "id": f"hrv_yest_{k}", "metric": "hrv_sdnn", "source": "watch_1", "value": 20.0, "unit": "ms",
                "start": f"2026-11-15T02:0{k}+08:00", "end": f"2026-11-15T02:0{k}+08:00",
            })
        rows.append({
            "id": "sl_today", "metric": "sleep", "source": "watch_1", "value": "core", "unit": "stage",
            "start": "2026-11-16T00:00+08:00", "end": "2026-11-16T07:30+08:00",
        })
        with ws.open_workspace() as db:
            service.setup(db)
            ws.confirm(db, service.PERSON, "case-b", rows, {"mode": "personal"})
            snap = service.snapshot(db, service.PERSON, clock="2026-11-16T10:00:00+08:00")
            feats = service.observations(
                db, service.PERSON, local("2026-10-10T00:00+08:00"), local("2026-11-16T10:00+08:00"), {}
            )

        self.assertEqual(snap["day"], "2026-11-16")
        assess_card = next(c for c in snap["coaching"]["cards"] if c["kind"] == "assessment")
        self.assertIn("11/16", assess_card["text"])
        check_card = next((c for c in snap["coaching"]["cards"] if c["kind"] == "check"), None)
        self.assertIsNotNone(check_card)
        self.assertEqual(check_card["title"], "先核对身体感受")
        self.assertIn("昨天静息心率偏高、HRV 偏低于个人参照", check_card["text"])

        for explicit_day in (date(2026, 11, 16), None, date(2026, 11, 10)):
            direct = coaching.build(
                "2026-11-16T10:00:00+08:00", feats, {}, [], [], [],
                {"target_sleep": None, "caffeine_mode": "off"}, None, {"assumed": True}, day=explicit_day,
            )
            direct_check = next((c for c in direct["cards"] if c["kind"] == "check"), None)
            self.assertIsNotNone(direct_check)
            self.assertEqual(direct_check["title"], "先核对身体感受")
            self.assertIn("昨天静息心率偏高", direct_check["text"])

    def test_followup_populates_long_apple_watch_resting_hr(self):
        plan = {"start": "2026-11-26T14:00+08:00", "end": "2026-11-26T14:20+08:00", "minutes": 20}
        rows = [
            {"metric": "resting_hr", "source": "watch_4", "value": 53.0, "excluded": 0,
             "start": "2026-11-25T03:28+08:00", "end": "2026-11-25T19:54+08:00"},
            {"metric": "resting_hr", "source": "watch_4", "value": 56.0, "excluded": 0,
             "start": "2026-11-26T01:50+08:00", "end": "2026-11-26T23:56+08:00"},
            {"metric": "resting_hr", "source": "watch_4", "value": 51.0, "excluded": 0,
             "start": "2026-11-27T00:05+08:00", "end": "2026-11-27T17:25+08:00"},
        ]
        ev = followup(plan, rows, {"resting_hr": "watch_4"}, local("2026-11-27T20:00+08:00"))
        self.assertEqual(ev["state"], "已有可对照记录")
        self.assertTrue(any("56 → 51 bpm" in d for d in ev["details"]), ev)

    # 4. Import parity, contexts, planningBlocks
    def test_imports_parity_case_naive_conflicts_bounds_and_early_header(self):
        xml_path = Path(self.tmp) / "EXPORT.XML"
        xml_path.write_text(
            '<HealthData><Record type="HKCategoryTypeIdentifierSleepAnalysis" sourceName="watch_1" '
            'startDate="2026-11-03 22:50:00 +0800" endDate="2026-11-03 23:50:00 +0800" '
            'value="HKCategoryValueSleepAnalysisAsleepCore"/></HealthData>',
            encoding="utf-8",
        )
        with ws.open_workspace() as db:
            service.setup(db)
            res = imports.import_health(xml_path, db, service.PERSON)
            self.assertEqual(res["added"], 1)
            bounds = schedule.import_bounds(db, service.PERSON)
            self.assertTrue(bounds)
            snap = service.snapshot(db, service.PERSON, selected="2026-11-03", clock="2026-11-04T10:00+08:00")
            self.assertTrue(snap["partial"])

        # Naive timestamp rejected + same ID conflict inserted into conflicts table
        j_path = Path(self.tmp) / "naive_conflict.json"
        j_path.write_text(json.dumps({
            "schema_version": "1.0",
            "mode": "personal",
            "records": [
                {"id": "k1", "metric": "heart_rate", "source": "watch_1", "value": 65, "unit": "bpm",
                 "start": "2026-11-03T10:00:00+08:00", "end": "2026-11-03T10:00:00+08:00"},
                {"id": "k1", "metric": "heart_rate", "source": "watch_1", "value": 72, "unit": "bpm",
                 "start": "2026-11-03T10:00:00+08:00", "end": "2026-11-03T10:00:00+08:00"},
                {"id": "naive1", "metric": "heart_rate", "source": "watch_1", "value": 68, "unit": "bpm",
                 "start": "2026-11-03T11:00:00", "end": "2026-11-03T11:00:00"},
            ],
        }), encoding="utf-8")
        with ws.open_workspace() as db:
            res = imports.import_health(j_path, db, service.PERSON)
            self.assertEqual((res["added"], res["conflict"], res["invalid"]), (1, 1, 1))
            self.assertEqual(db.execute("SELECT count(*) FROM conflicts WHERE profile_id=?", (service.PERSON,)).fetchone()[0], 1)

        # Early invalid schema_version fails immediately before streaming records
        bad_json = Path(self.tmp) / "bad_header.json"
        bad_json.write_text('{"schema_version": "9.9", "mode": "personal", "records": [123]}', encoding="utf-8")
        with self.assertRaises(ValueError):
            list(imports.json_rows(bad_json))

    def test_planning_blocks_and_cross_midnight_and_rest_remove(self):
        rev = self._state()["revision"]
        self.assertEqual(self.client.post("/api/events", json={
            "profile": service.PERSON, "revision": rev,
            "events": [
                {"kind": "commute", "start": "2026-11-10T13:30+08:00", "end": "2026-11-10T14:00+08:00", "title": "通勤"},
                {"kind": "night", "start": "2026-11-04T00:30+08:00", "end": "2026-11-04T06:30+08:00", "title": "零点后夜班"},
                {"kind": "night", "start": "2026-11-05T22:00+08:00", "end": "2026-11-06T00:00+08:00", "title": "零点止夜班"},
            ],
        }).status_code, 200)

        snap = self._state(clock="2026-11-10T08:00+08:00", scheduleStart="2026-11-17")
        self.assertEqual(snap["blocks"], [])
        self.assertEqual(len(snap["planningBlocks"]), 1)
        self.assertEqual(snap["planningBlocks"][0]["title"], "通勤")

        with ws.open_workspace() as db:
            ctxs = schedule.contexts(db, service.PERSON, ZONE.key)
            self.assertEqual(ctxs.get(date(2026, 11, 4)), "night")
            self.assertEqual(ctxs.get(date(2026, 11, 5)), "night")
            self.assertNotEqual(ctxs.get(date(2026, 11, 6)), "recovery")

        # Add rest over 2026-11-04 night shift, then remove rest -> restores night
        rev = self._state()["revision"]
        self.assertEqual(self.client.post("/api/events", json={
            "profile": service.PERSON, "revision": rev,
            "events": [{"kind": "rest", "start": "2026-11-04T00:00+08:00", "end": "2026-11-05T00:00+08:00", "title": "休息日"}],
        }).status_code, 200)
        with ws.open_workspace() as db:
            self.assertEqual(schedule.contexts(db, service.PERSON, ZONE.key).get(date(2026, 11, 4)), "rest")

        rev = self._state()["revision"]
        self.assertEqual(self.client.post("/api/events/remove", json={
            "profile": service.PERSON, "revision": rev, "kind": "rest", "start": "2026-11-04T00:00+08:00",
        }).status_code, 200)
        with ws.open_workspace() as db:
            self.assertEqual(schedule.contexts(db, service.PERSON, ZONE.key).get(date(2026, 11, 4)), "night")

    # 5. Engineering, Provider, LAN & Packaging
    def test_health_sync_invalid_port_returns_400(self):
        for bad in (None, True, -1, 70000, "abc"):
            with self.subTest(port=bad):
                r = self.client.post("/api/health-sync", json={"action": "start", "port": bad})
                self.assertEqual(r.status_code, 400)

    def test_provider_errors_proxy_bypass_and_keyring(self):
        # Unconfigured provider gives clear setup guidance before URL syntax error
        with self.assertRaises(ValueError) as ctx:
            provider.complete("hello")
        self.assertIn("模型设置", str(ctx.exception))

        # KeyringError handled cleanly (no HTTP 500)
        with patch.object(provider.keyring, "get_password", side_effect=KeyringError("locked")):
            r = self.client.post("/api/models", json={"base": "http://127.0.0.1:9999/v1", "protocol": "chat"})
            self.assertEqual(r.status_code, 400)
        with patch.object(provider.keyring, "set_password", side_effect=KeyringError("locked")):
            r = self.client.post("/api/provider", json={"base": "http://127.0.0.1:9999/v1", "protocol": "chat", "model": "m", "key": "k"})
            self.assertEqual(r.status_code, 400)

        # Loopback bypasses system proxy (trust_env=False) and non-JSON HTML returns friendly ValueError
        fake_resp = SimpleNamespace(is_success=True, status_code=200, json=lambda: (_ for _ in ()).throw(json.JSONDecodeError("bad", "<html>", 0)))
        with patch.object(provider.httpx, "Client") as mock_client:
            mock_client.return_value.__enter__.return_value.request.return_value = fake_resp
            with self.assertRaises(ValueError) as ctx2:
                provider.request({"base": "http://127.0.0.1:8317", "protocol": "chat"}, "k", "/models")
            self.assertFalse(mock_client.call_args.kwargs["trust_env"])
            self.assertNotIn("Expecting value", str(ctx2.exception))
            self.assertIn("非 JSON", str(ctx2.exception))

    def test_lan_filters_clash_and_fake_ip(self):
        def info(ip):
            return [SimpleNamespace(family=socket.AF_INET, address=ip)]

        addrs = {
            "WLAN": info("192.168.1.13"),
            "FlClash": info("198.18.0.1"),
            "Mihomo": info("10.0.0.2"),
            "sing-box": info("10.0.0.3"),
            "CustomVPN": info("198.19.12.34"),
        }
        stats = {k: SimpleNamespace(isup=True, flags="") for k in addrs}
        with (
            patch.object(lan.psutil, "net_if_addrs", return_value=addrs),
            patch.object(lan.psutil, "net_if_stats", return_value=stats),
        ):
            self.assertEqual(lan.addresses(), [{"interface": "WLAN", "ip": "192.168.1.13"}])

    def test_packaging_and_knowledge_assets(self):
        root = Path(__file__).resolve().parents[1]
        self.assertIn("ROOT / 'knowledge'", (root / "packaging" / "macos.spec").read_text(encoding="utf-8"))
        self.assertIn("knowledge:knowledge", (root / "packaging" / "build.ps1").read_text(encoding="utf-8"))
        self.assertIn('Version "0.1.0-beta.4"', (root / "packaging" / "installer.iss").read_text(encoding="utf-8"))
        for name in ("actions", "health-state"):
            r = self.client.get(f"/assets/{name}.md")
            self.assertEqual(r.status_code, 200)


if __name__ == "__main__":
    unittest.main()
