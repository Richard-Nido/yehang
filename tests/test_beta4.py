import json
import os
import socket
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

from fastapi.testclient import TestClient
from beta import lan
from beta.health_sync import create_receiver
from beta.sync_progress import SyncProgress
from studio import app


class Beta4Tests(unittest.TestCase):
    def setUp(self):
        temp = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(
            patch.dict(os.environ, YEHANG_DB_PATH=str(Path(temp) / "qa.db"))
        )
        self.c = self.enterContext(
            TestClient(app, base_url="http://localhost", headers={"X-Yehang": "1"})
        )

    def test_clock_scope_and_future_health_data(self):
        xml = """<HealthData><Record type="HKQuantityTypeIdentifierStepCount" sourceName="watch_1"
          startDate="2023-08-06 04:00:00 +0000" endDate="2023-08-06 04:01:00 +0000" value="80" unit="count"/></HealthData>"""
        self.assertEqual(
            self.c.post("/api/upload/health?ext=xml", content=xml).status_code, 200
        )
        before = self.c.get(
            "/api/state", params={"clock": "2023-08-06T11:15+08:00"}
        ).json()
        self.assertIsNone(before["series"]["steps"][-1])
        self.assertEqual(
            (before["day"], before["weekEnd"], before["scheduleStart"]),
            ("2023-08-06",) * 3,
        )
        self.assertEqual(before["coaching"]["generated_at"], before["now"])
        after = self.c.get(
            "/api/state",
            params={
                "clock": "2023-08-06T04:15Z",
                "week": "2023-08-09",
                "scheduleStart": "2023-08-04",
            },
        ).json()
        self.assertEqual(after["now"], "2023-08-06T12:15+08:00")
        self.assertEqual(after["series"]["steps"][-1], 80)
        self.assertEqual(
            (after["weekEnd"], after["scheduleStart"]), ("2023-08-09", "2023-08-04")
        )
        self.assertIsNone(self.c.get("/api/state").json()["testClock"])

    def test_upload_limit_applies_only_to_schedules(self):
        with patch("studio.MAX_SCHEDULE_UPLOAD", 8):
            self.assertEqual(
                self.c.post(
                    "/api/upload/schedule?ext=pdf", content=b"0123456789"
                ).status_code,
                413,
            )
            r = self.c.post(
                "/api/upload/health?ext=xml", content=b"<HealthData></HealthData>"
            )
            self.assertEqual(r.status_code, 200)

    def test_progress_only_counts_commits_once(self):
        progress = SyncProgress()
        c = self.enterContext(
            TestClient(
                create_receiver("local-test", progress),
                headers={"Authorization": "Bearer local-test"},
            )
        )
        body = json.dumps({"batchID": str(uuid4()), "type": "test", "sampleCount": 0})
        self.assertEqual(c.post("/v1/batches", content=body).status_code, 200)
        change = progress.snapshot()["change"]
        self.assertTrue(c.post("/v1/batches", content=body).json()["replayed"])
        self.assertEqual(c.post("/v1/batches", content=b"broken").status_code, 400)
        s = progress.snapshot()
        self.assertEqual(
            (s["completed"], s["failed"], s["replayed"], s["active"], s["change"]),
            (1, 1, 1, 0, change),
        )

    def test_overlapping_batches_have_independent_totals(self):
        p = SyncProgress()
        first, second = p.start(100), p.start(None)
        p.update(first, "receiving", 50, 100)
        p.update(second, "decoding")
        self.assertEqual(
            (p.snapshot()["done"], p.snapshot()["total"], p.snapshot()["active"]),
            (50, 100, 2),
        )
        p.finish(first, {"accepted": 8})
        self.assertEqual(
            (p.snapshot()["stage"], p.snapshot()["active"]), ("decoding", 1)
        )
        p.finish(second, None)
        self.assertEqual(p.snapshot()["accepted"], 8)

    def test_address_order_and_inactive_interfaces(self):
        def info(ip):
            return [SimpleNamespace(family=socket.AF_INET, address=ip)]

        addrs = {
            "Ethernet": info("192.168.2.9"),
            "Wi-Fi": info("192.168.1.8"),
            "tun0": info("10.2.3.4"),
            "en9": info("10.1.1.1"),
        }
        stats = {k: SimpleNamespace(isup=k != "en9", flags="") for k in addrs}
        with (
            patch.object(lan.psutil, "net_if_addrs", return_value=addrs),
            patch.object(lan.psutil, "net_if_stats", return_value=stats),
        ):
            self.assertEqual(
                [x["ip"] for x in lan.addresses()], ["192.168.1.8", "192.168.2.9"]
            )
