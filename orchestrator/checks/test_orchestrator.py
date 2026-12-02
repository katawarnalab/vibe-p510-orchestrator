import copy
import time
import unittest
from unittest.mock import call, patch

from orchestrator import orchestrator as orch


class OrchestratorTests(unittest.TestCase):
    def setUp(self):
        for name in ("state", "mem"):
            self.start_patch(patch.object(orch, name, copy.deepcopy(getattr(orch, name))))
        self.pve = self.start_patch(patch.object(orch, "pve"))
        self.amt = self.start_patch(patch.object(orch, "amt"))
        self.ssh_run = self.start_patch(patch.object(orch, "ssh_run"))
        self.start_patch(patch.object(orch, "save_state"))
        self.now = 1_800_000_000
        self.start_patch(patch.object(orch.time, "time", side_effect=lambda: self.now))
        self.start_patch(patch.object(orch.time, "sleep", side_effect=self.advance))

    def start_patch(self, patcher):
        self.addCleanup(patcher.stop)
        return patcher.start()

    def advance(self, seconds):
        self.now += seconds

    def sample_pair(self, first_net, second_net):
        self.pve.side_effect = [
            {"status": "running", "netin": first_net},
            {"status": "running", "netin": second_net},
        ]
        orch.sample_vm()
        self.advance(60)
        orch.sample_vm()

    def test_counter_reset_is_busy(self):
        self.sample_pair(1000, 1)
        self.assertEqual(orch.evaluate(), (True, ["VM restarted during the window"]))

    def test_failed_poll_retries_and_active_backup_blocks_shutdown(self):
        self.start_patch(patch.object(orch, "DRY_RUN", False))
        self.start_patch(patch.object(orch, "BACKUP_WAIT_MIN", 0.5))
        heartbeat = self.start_patch(patch.object(orch, "publish"))
        started = self.now
        orch.state["last_busy_at"] = started
        self.pve.side_effect = [
            "backup",
            orch.PveError("temporary failure"),
            {"status": "running"},
            [{"type": "vzdump"}],
        ]
        with self.assertLogs("orch", level="INFO"):
            orch.finish_shutdown()
        status_path = orch.n("/tasks/backup/status")
        self.assertEqual(self.pve.call_args_list, [
            call("POST", orch.n("/vzdump"), {
                "vmid": orch.VMID, "storage": orch.BACKUP_STORAGE, "mode": "snapshot",
            }),
            call("GET", status_path),
            call("GET", status_path),
            call("GET", orch.n("/tasks?source=active")),
        ])
        self.assertEqual(heartbeat.call_args_list, [call(started, True), call(started + 15, True)])

    def test_ttyless_session_is_busy(self):
        self.sample_pair(0, 0)
        self.start_patch(patch.object(orch, "ssh_enabled", return_value=True))
        self.ssh_run.return_value = ("sessions=1 min_idle_s=- load15=0", "")
        self.assertEqual(orch.evaluate(), (True, ["SSH session without TTY idle data"]))

    def nightly_start(self):
        self.start_patch(patch.object(orch, "NIGHTLY", "01:15"))
        return time.mktime((2026, 12, 2, 1, 15, 0, 0, 0, -1))

    def test_nightly_window_opens_at_start_and_excludes_end(self):
        start = self.nightly_start()
        self.pve.return_value = []
        orch.nightly(start - 1, True)
        orch.nightly(start + orch.NIGHTLY_WINDOW_MIN * 60, True)
        self.pve.assert_not_called()
        orch.nightly(start, True)
        self.pve.assert_called_once()
        self.assertEqual(orch.state["nightly_done"], "2026-12-02")

    def test_unknown_amt_output_is_rate_limited_and_logged_once(self):
        self.now = self.nightly_start()
        self.pve.return_value = []
        self.amt.return_value = ("Unexpected state", "")
        with self.assertLogs("orch", level="WARNING") as logs:
            orch.nightly(self.now, False)
            self.advance(60)
            orch.nightly(self.now, False)
            self.amt.assert_called_once_with()
            self.advance(orch.AMT_POLL_SEC - 60)
            orch.nightly(self.now, False)
        self.assertEqual(self.amt.call_count, 2)
        self.assertEqual(sum("Unexpected state" in msg for msg in logs.output), 1)
        self.assertIsNone(orch.state["nightly_done"])
