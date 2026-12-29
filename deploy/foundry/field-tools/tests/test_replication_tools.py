"""Failure-path tests: fake Docker/ClickHouse and real temporary backup files."""
import copy
import contextlib
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import check_clickhouse_replication as check
import repair_clickhouse_replication as repair


class Response(io.BytesIO):
    status = 200

    def __init__(self):
        super().__init__(b'{"status":"ok"}')


class FakeClient:
    def __init__(self, root):
        self.root = Path(root)
        self.container = "clickhouse"
        self.table_path = self.root / "data/store/u/table"
        self.table_path.mkdir(parents=True)
        self.detached = self.table_path / "detached"
        self.detached.mkdir()
        self.part = {"name": "20261113_0_5_1", "partition_id": "20261113", "min_block_number": 0,
                     "max_block_number": 5, "rows": 100, "bytes_on_disk": 1000, "checksum": "ABC", "path": "unused"}
        self.active = [copy.deepcopy(self.part)]
        self.make_part(self.table_path / self.part["name"], empty=False)
        self.make_part(self.detached / "broken-on-start_20261113_0_10_2", empty=True)
        self.queue_rows = [{"database": "signoz_metrics", "table": "samples_v4", "type": "GET_PART",
                            "new_part_name": "20261113_0_10_2", "num_tries": 20,
                            "create_time": "2026-11-13 00:00:00", "last_attempt_time": "2026-11-17 00:00:00",
                            "last_exception": check.LOSS}]
        self.replica = {"replica_name": "r1", "total_replicas": 1, "active_replicas": 1, "is_leader": 1,
                        "is_readonly": 0, "is_session_expired": 0, "queue_size": 1, "absolute_delay": 0}
        self.definition = {"uuid": "uuid", "engine": "ReplicatedMergeTree",
                           "create_table_query": "CREATE TABLE stable schema", "data_paths": ["/var/lib/clickhouse/store/u/table/"]}
        self.services_running = True
        self.mutations = []
        self.fail_after = None
        self.bad_checksum = False
        self.health_rows = 8

    @staticmethod
    def make_part(path, empty=False):
        path.mkdir()
        for name in ("checksums.txt", "columns.txt", "count.txt", "data.bin"):
            (path / name).write_bytes(b"" if empty else ("data:" + name).encode())

    def identity(self):
        return {"host": "field01", "engine_host": "field01", "engine_id": "docker1", "machine_id": "machine1",
                "version": "25.12.5.44", "container": self.inspect([self.container])[0]}

    def inspect(self, names):
        return [{"name": name, "id": name + "-id", "image": "sha-image",
                 "image_tag": "signoz/signoz-otel-collector:v1" if "ingester" in name else "signoz/signoz:v1",
                 "running": True if name == self.container else self.services_running,
                 "health": "healthy" if name != "ingester" else None, "started": "now", "pid": 42,
                 "oom": False, "restarts": 0,
                 "mounts": [{"Type": "bind", "Source": str(self.root / "data"), "Destination": "/var/lib/clickhouse", "RW": True}]
                 if name == self.container else []} for name in names]

    def queue(self):
        return copy.deepcopy(self.queue_rows)

    def parts(self, target, other=False):
        return [] if other else copy.deepcopy(self.active)

    def details(self, target):
        return {"replicas": [copy.deepcopy(self.replica)], "definition": copy.deepcopy(self.definition),
                "parts": self.parts(target), "detached": [{"name": p.name, "reason": p.name.split("_")[0]}
                                                         for p in self.detached.iterdir() if p.is_dir()]}

    def docker(self, action, *args, **kwargs):
        if action in ("stop", "start"):
            self.mutations.append(action)
            self.services_running = action == "start"
        return ""

    def collector(self, name):
        return {"health": 200, "metrics": {"otelcol_receiver_accepted_metric_points": 10,
                "otelcol_receiver_refused_metric_points": 0, "otelcol_exporter_send_failed_metric_points": 0}}

    def query(self, sql):
        if "FROM system.processes" in sql or "FROM system.merges" in sql:
            return []
        if "FROM system.distribution_queue" in sql:
            return [{"files": 0}]
        if "FROM system.replicas" in sql:
            return [copy.deepcopy(self.replica)]
        if "FROM signoz_metrics.samples_v4" in sql:
            return [{"rows": self.health_rows}]
        if "FROM signoz_traces.signoz_index_v3" in sql:
            return [{"rows": 0}]
        if sql.startswith("CHECK TABLE"):
            return [{"part_path": p["name"], "is_passed": 1, "message": ""} for p in self.active]
        if sql.startswith("SYSTEM "):
            self.mutations.append(sql)
            return []
        if sql.startswith("ALTER TABLE"):
            if " DETACH " in sql:
                self.mutations.append("DETACH")
                for p in self.active:
                    (self.table_path / p["name"]).rename(self.detached / p["name"])
                self.active = []
                self.queue_rows = []
                self.replica["queue_size"] = 0
                action = "DETACH"
            else:
                self.mutations.append("ATTACH")
                for p in list(self.detached.iterdir()):
                    p.rename(self.table_path / p.name)
                self.active = [copy.deepcopy(self.part)]
                if self.bad_checksum:
                    self.active[0]["checksum"] = "CORRUPT"
                action = "ATTACH"
            if self.fail_after == action:
                self.fail_after = None
                raise check.Refused("simulated lost reply after " + action)
            return []
        raise AssertionError("Unexpected SQL: " + sql)


class ToolsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.client = FakeClient(self.root)
        self.target = {"database": "signoz_metrics", "table": "samples_v4", "partition_id": "20261113",
                       "errors": [{"part": "20261113_0_10_2", "tries": 20}], "definition": self.client.definition}

    def report(self):
        return {"schema": check.SCHEMA, "identity": self.client.identity(), "targets": [self.target]}

    def job(self):
        target = repair.evaluate(self.client, self.target, self.client.identity())
        directory = self.root / "job"
        directory.mkdir()
        state = {"schema": "signoz-replication-repair/v1", "phase": "preflight", "targets": [target],
                 "identity": self.client.identity(), "container": "clickhouse", "service_names": ["signoz", "ingester"],
                 "services_before": self.client.inspect(["signoz", "ingester"]),
                 "signoz": "signoz", "ingester": "ingester", "merges_stopped": [],
                 "observe_seconds": 0, "health_wait": 1, "health_url": "http://localhost/health", "https_url": None}
        result = repair.Repair(self.client, directory, state)
        result.save()
        return result

    def execute(self, job):
        with patch.object(repair.urllib.request, "urlopen", side_effect=lambda *a, **k: Response()):
            job.execute()

    def test_dry_run_has_no_mutations_or_backup(self):
        report = self.root / "check.json"
        report.write_text(json.dumps(self.report()))
        with patch.object(repair.platform, "system", return_value="Linux"), patch.object(repair, "Client", return_value=self.client):
            self.assertEqual(repair.main(["--report", str(report), "--all-reported-targets", "--expect-host", "field01"]), 0)
        self.assertEqual(self.client.mutations, [])
        self.assertFalse((self.root / "job").exists())

    def test_apply_cli_runs_guarded_workflow(self):
        report = self.root / "check.json"
        report.write_text(json.dumps(self.report()))
        work = self.root / "cli-job"
        with patch.object(repair.platform, "system", return_value="Linux"), \
                patch.object(repair.os, "geteuid", return_value=0), \
                patch.object(repair.shutil, "which", return_value="/usr/bin/nsenter"), \
                patch.object(repair, "Client", return_value=self.client), \
                patch.object(repair, "host_lock", side_effect=lambda _: contextlib.nullcontext()), \
                patch.object(repair.urllib.request, "urlopen", side_effect=lambda *a, **k: Response()):
            rc = repair.main(["--report", str(report), "--all-reported-targets", "--expect-host", "field01",
                              "--apply", "--accept-unrecoverable-loss", "--confirm-merges-running",
                              "--work-dir", str(work), "--observe-seconds", "0"])
        self.assertEqual(rc, 0)
        self.assertEqual(json.loads((work / "state.json").read_text())["phase"], "complete")

    def test_mac_refuses_without_docker_or_files(self):
        with patch.object(repair.platform, "system", return_value="Darwin"), patch.object(repair, "Client") as client:
            rc = repair.main(["--report", str(self.root / "absent.json"), "--all-reported-targets",
                              "--expect-host", "field01", "--apply"])
        self.assertEqual(rc, 1)
        client.assert_not_called()

    def test_wrong_host_refuses(self):
        old, now = self.client.identity(), self.client.identity()
        now["machine_id"] = "another-host"
        with self.assertRaises(check.Refused):
            repair.same_identity(old, now)

    def test_multiple_replicas_refuse(self):
        self.client.replica["total_replicas"] = 2
        with self.assertRaises(check.Refused):
            repair.evaluate(self.client, self.target, self.client.identity())
        self.assertFalse(self.client.mutations)

    def test_nonempty_broken_part_refuses(self):
        (self.client.detached / "broken-on-start_20261113_0_10_2/data.bin").write_text("recoverable")
        with self.assertRaises(check.Refused):
            repair.evaluate(self.client, self.target, self.client.identity())

    def test_uncovered_nonempty_detached_refuses(self):
        self.client.make_part(self.client.detached / "covered-by-broken_20261113_6_8_1")
        with self.assertRaises(check.Refused):
            repair.evaluate(self.client, self.target, self.client.identity())

    def test_symlink_refuses(self):
        (self.client.detached / "broken-on-start_20261113_0_10_2/link").symlink_to(self.root)
        with self.assertRaises(check.Refused):
            repair.evaluate(self.client, self.target, self.client.identity())

    def test_complete_preserves_data_and_removes_only_zero_copy(self):
        job = self.job()
        self.execute(job)
        self.assertEqual(job.state["phase"], "complete")
        self.assertEqual(job.state["targets"][0]["rows_preserved"], 100)
        self.assertTrue(self.client.services_running)
        self.assertEqual(self.client.queue(), [])
        self.assertTrue((job.directory / "backup/signoz_metrics.samples_v4:20261113/active/20261113_0_5_1/data.bin").is_file())
        self.assertFalse((job.directory / "backup/signoz_metrics.samples_v4:20261113/detached/broken-on-start_20261113_0_10_2").exists())
        self.assertTrue((job.directory / "result.json").is_file())

    def test_lost_detach_reply_resumes_without_second_detach(self):
        job = self.job()
        self.client.fail_after = "DETACH"
        with self.assertRaises(check.Refused):
            self.execute(job)
        self.assertFalse(self.client.services_running)
        self.assertEqual(job.state["targets"][0]["phase"], "detaching")
        self.execute(job)
        self.assertEqual(self.client.mutations.count("DETACH"), 1)
        self.assertEqual(job.state["phase"], "complete")

    def test_lost_attach_reply_resumes_without_second_attach(self):
        job = self.job()
        self.client.fail_after = "ATTACH"
        with self.assertRaises(check.Refused):
            self.execute(job)
        self.assertFalse(self.client.services_running)
        self.execute(job)
        self.assertEqual(self.client.mutations.count("ATTACH"), 1)

    def test_checksum_mismatch_does_not_restart_services(self):
        job = self.job()
        self.client.bad_checksum = True
        with self.assertRaises(check.Refused):
            self.execute(job)
        self.assertNotIn("start", self.client.mutations)
        self.assertTrue((job.directory / "backup/signoz_metrics.samples_v4:20261113/active/20261113_0_5_1/data.bin").is_file())

    def test_backup_failure_never_detaches(self):
        job = self.job()
        with patch.object(repair, "copy_verified", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                self.execute(job)
        self.assertNotIn("DETACH", self.client.mutations)
        self.execute(job)
        self.assertEqual(job.state["phase"], "complete")

    def test_missing_ingestion_keeps_services_running_and_can_resume(self):
        job = self.job()
        self.client.health_rows = 0
        with self.assertRaises(check.Refused):
            self.execute(job)
        self.assertTrue(self.client.services_running)
        self.assertEqual(job.state["phase"], "verification_pending")
        self.client.health_rows = 5
        self.execute(job)
        self.assertEqual(self.client.mutations.count("DETACH"), 1)
        self.assertEqual(job.state["phase"], "complete")

    def test_completed_job_is_idempotent(self):
        job = self.job()
        self.execute(job)
        mutations = list(self.client.mutations)
        self.execute(job)
        self.assertEqual(mutations, self.client.mutations)

    def test_quoted_numbers_are_normalized(self):
        client = check.Client()
        with patch.object(client, "docker", return_value='{"rows":"100","bytes_on_disk":"300","checksum":"0012"}\n'):
            result = client.query("SELECT")
        self.assertEqual(result[0]["rows"], 100)
        self.assertEqual(result[0]["checksum"], "0012")

    def test_parallel_host_lock_refuses_another_job(self):
        with patch.object(repair, "LOCK_DIR", self.root):
            with repair.host_lock(self.client.identity()):
                with self.assertRaises(check.Refused):
                    with repair.host_lock(self.client.identity()):
                        pass

    def test_check_report_is_select_only(self):
        with patch.object(self.client, "query", wraps=self.client.query) as query:
            report = check.inspect_report(self.client, observe=0)
        self.assertEqual(len(report["targets"]), 1)
        self.assertTrue(all(c.args[0].startswith("SELECT ") for c in query.call_args_list))
        self.assertFalse(self.client.mutations)

    def test_resume_after_partial_isolation_preserves_inventory(self):
        job = self.job()
        original_remove = repair.shutil.rmtree
        calls = [0]
        def fail_once(path, *args, **kwargs):
            if str(path).startswith(str(self.client.detached)) and not calls[0]:
                calls[0] += 1
                raise OSError("interrupted after detached backup")
            return original_remove(path, *args, **kwargs)
        with patch.object(repair.shutil, "rmtree", side_effect=fail_once):
            with self.assertRaises(OSError):
                self.execute(job)
        self.execute(job)
        self.assertEqual(job.state["phase"], "complete")

    def test_atomic_save_preserves_valid_state_with_stale_temp(self):
        path = self.root / "state.json"
        check.save_json(path, {"phase": "before"}, exclusive=True)
        (self.root / "state.json.tmp").write_text("interrupted")
        check.save_json(path, {"phase": "after"})
        self.assertEqual(json.loads(path.read_text())["phase"], "after")


if __name__ == "__main__":
    unittest.main()
