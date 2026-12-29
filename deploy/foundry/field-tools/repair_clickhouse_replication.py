#!/usr/bin/env python3
"""Explicit, checkpointed partition re-registration for a verified single replica."""
import argparse
import contextlib
import datetime as dt
import fcntl
import json
import os
from pathlib import Path
import platform
import re
import shutil
import ssl
import sys
import time
import urllib.request
import urllib.error
import urllib.parse

from check_clickhouse_replication import (
    Client, LOSS, SCHEMA, Refused, file_manifest, ident, literal,
    part_partition, save_json, table_filter, table_sql, target_key, utc,
)

LOCK_DIR = Path("/run/lock")


@contextlib.contextmanager
def host_lock(identity):
    name = "signoz-replication-repair-" + identity["container"]["id"][:16] + ".lock"
    fd = os.open(str(LOCK_DIR / name), os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        if os.fstat(fd).st_uid != os.geteuid():
            raise Refused("다른 계정이 만든 작업 잠금 파일입니다")
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as e:
            raise Refused("같은 ClickHouse에서 다른 복제 조치가 실행 중입니다") from e
        yield
    finally:
        os.close(fd)


def contained(root, path):
    root, path = Path(root).resolve(), Path(path)
    if path.is_symlink():
        raise Refused("심볼릭 링크 경로 거부: " + str(path))
    try:
        path.resolve().relative_to(root)
    except ValueError as e:
        raise Refused("데이터 경로 외부 접근 거부: " + str(path)) from e
    return path


def host_path(identity, definition):
    mounts = [m for m in identity["container"]["mounts"] if m["Destination"] == "/var/lib/clickhouse"]
    if len(mounts) != 1 or not mounts[0]["RW"] or mounts[0]["Type"] not in ("bind", "volume"):
        raise Refused("단일 ClickHouse 데이터 마운트를 확정할 수 없습니다")
    if len(definition["data_paths"]) != 1:
        raise Refused("여러 디스크의 테이블은 자동 조치하지 않습니다")
    source = Path(mounts[0]["Source"])
    relative = Path(definition["data_paths"][0]).relative_to("/var/lib/clickhouse")
    path = contained(source, source / relative)
    if source.resolve() == Path("/") or not path.is_dir():
        raise Refused("호스트 데이터 디렉토리를 찾을 수 없습니다")
    return source.resolve(), path


def same_identity(old, now):
    for key in ("host", "engine_host", "engine_id", "machine_id", "version"):
        if not old.get(key) or old[key] != now.get(key):
            raise Refused("점검 보고서와 현재 환경 불일치: " + key)
    for key in ("id", "image", "mounts"):
        if old["container"][key] != now["container"][key]:
            raise Refused("점검 이후 ClickHouse 컨테이너/마운트 변경: " + key)
    if not now["container"]["running"]:
        raise Refused("ClickHouse가 실행 중이 아닙니다")
    if now["host"].split(".")[0] != now["engine_host"].split(".")[0]:
        raise Refused("다른 호스트의 Docker 엔진은 지원하지 않습니다")


def signatures(parts):
    # Empty parts can disappear on ATTACH; compare all nonempty data parts.
    return sorted((int(p["rows"]), int(p["bytes_on_disk"]), p["checksum"])
                  for p in parts if int(p["rows"]) > 0)


def loss_parts(queue, target):
    rows = [r for r in queue if r["database"] == target["database"] and r["table"] == target["table"]
            and r["type"] == "GET_PART" and LOSS in r["last_exception"]
            and part_partition(r["new_part_name"]) == target["partition_id"]]
    return sorted(r["new_part_name"] for r in rows)


def evaluate(client, target, identity):
    ident(target["database"])
    ident(target["table"])
    if not re.fullmatch(r"\d{8}", target["partition_id"]):
        raise Refused("날짜 파티션만 지원합니다")
    dt.datetime.strptime(target["partition_id"], "%Y%m%d")
    current = client.details(target)
    olddef, newdef = target["definition"], current["definition"]
    if olddef["uuid"] != newdef["uuid"] or olddef["create_table_query"] != newdef["create_table_query"]:
        raise Refused("점검 이후 테이블 정의가 변경됐습니다")
    replicas = current["replicas"]
    if len(replicas) != 1 or any(replicas[0][k] != 1 for k in ("total_replicas", "active_replicas", "is_leader")):
        raise Refused("활성 leader replica가 1개인 경우만 자동 조치합니다")
    if replicas[0]["is_readonly"] or replicas[0]["is_session_expired"]:
        raise Refused("readonly/세션 오류를 먼저 해결해야 합니다")
    expected = sorted(e["part"] for e in target["errors"])
    if not expected or loss_parts(client.queue(), target) != expected:
        raise Refused("실패 파트가 점검 이후 변경됐습니다. 다시 점검하십시오")
    if not current["parts"] or not signatures(current["parts"]):
        raise Refused("남아 있는 정상 데이터가 없는 파티션은 자동 재등록하지 않습니다")
    source, path = host_path(identity, newdef)
    inventory, unresolved = [], []
    for row in current["detached"]:
        name = row["name"]
        match = re.search(r"(\d{8}_\d+_\d+_\d+(?:_\d+)?)$", name)
        if not match or part_partition(match[1]) != target["partition_id"]:
            continue
        part = contained(path / "detached", path / "detached" / name)
        files = file_manifest(part)
        size = sum(f[1] for f in files)
        item = {"name": name, "bare_name": match[1], "reason": row["reason"],
                "bytes": size, "files": files}
        if size:
            fields = match[1].split("_")
            lo, hi = int(fields[1]), int(fields[2])
            covers = [p for p in current["parts"] if p["rows"] > 0 and
                      p["min_block_number"] <= lo and p["max_block_number"] >= hi]
            if not covers:
                unresolved.append(name)
            exact = next((p for p in covers if p["name"] == match[1]), None)
            if exact and file_manifest(contained(path, path / exact["name"])) != files:
                unresolved.append(name + " (동일 이름의 실제 데이터와 불일치)")
        inventory.append(item)
    if unresolved:
        raise Refused("추가 복구 가능성 검사가 필요한 비어 있지 않은 격리본: " + ", ".join(unresolved))
    for part in expected:
        copies = [p for p in inventory if p["bare_name"] == part]
        if any(p["bytes"] for p in copies):
            raise Refused("실패 파트에 데이터가 남아 있으므로 별도 복구 검사가 필요합니다: " + part)
    result = dict(target)
    result.update(current)
    result.update({"data_root": str(source), "host_path": str(path), "detached_inventory": inventory})
    return result


def copy_verified(source, destination):
    expected = file_manifest(source)
    shutil.copytree(str(source), str(destination), copy_function=shutil.copy2)
    if file_manifest(destination) != expected:
        raise Refused("백업 파일 검증 실패: " + str(source))


class Repair:
    def __init__(self, client, directory, state):
        self.client, self.directory, self.state = client, Path(directory), state

    def save(self):
        save_json(self.directory / "state.json", self.state)

    def event(self, text):
        print(text, flush=True)
        with (self.directory / "events.log").open("a", encoding="utf-8") as f:
            f.write(utc() + " " + text + "\n")
            f.flush()
            os.fsync(f.fileno())

    def sql(self, text):
        self.event("SQL: " + text)
        return self.client.query(text)

    def stop_and_backup(self):
        s = self.state
        s["phase"] = "stopping"
        s["stop_requested_utc"] = utc()
        self.save()
        self.client.docker("stop", "-t", "90", *s["service_names"], timeout=110)
        for t in s["targets"]:
            key = target_key(t)
            # Write intent before issuing commands; resume knows this lock may exist.
            if key not in s["merges_stopped"]:
                s["merges_stopped"].append(key)
                self.save()
                self.sql("SYSTEM STOP MERGES " + table_sql(t))
        deadline = time.monotonic() + 30
        while True:
            inserts = self.client.query("SELECT query_id FROM system.processes WHERE query_kind='Insert' FORMAT JSONEachRow")
            merges = self.client.query("SELECT database,table FROM system.merges FORMAT JSONEachRow")
            selected = {(t["database"], t["table"]) for t in s["targets"]}
            pending = self.client.query("SELECT sum(data_files) AS files FROM system.distribution_queue FORMAT JSONEachRow")
            if not inserts and not any((m["database"], m["table"]) in selected for m in merges) and not pending[0]["files"]:
                break
            if time.monotonic() >= deadline:
                raise Refused("쓰기/병합/분산 전송이 끝나지 않았습니다")
            time.sleep(1)
        for t in s["targets"]:
            key = target_key(t)
            if t.get("prepared"):
                continue
            # A resumed partial backup must retain its original detached inventory.
            if not t.get("baseline_saved"):
                fresh = evaluate(self.client, t, s["identity"])
                t.update(fresh)
            root = self.directory / "backup" / key
            root.mkdir(parents=True, exist_ok=True)
            if not t.get("baseline_saved"):
                t["before"] = self.client.parts(t)
                t["other_before"] = self.client.parts(t, other=True)
            # Multiple target partitions from the same table are handled independently.
            t["other_before"] = [p for p in t["other_before"] if not any(
                p["partition_id"] == x["partition_id"] and t["database"] == x["database"]
                and t["table"] == x["table"] for x in s["targets"])]
            t["baseline_saved"] = True
            self.save()
            if signatures(self.client.parts(t)) != signatures(t["before"]):
                raise Refused("백업 재개 전 정상 파트가 변경됐습니다")
            active = root / "active"
            active.mkdir(exist_ok=True)
            for part in t["before"]:
                source = contained(t["host_path"], Path(t["host_path"]) / part["name"])
                dest = active / part["name"]
                if part["rows"] and any(not (source / f).is_file() or (source / f).stat().st_size == 0
                                        for f in ("checksums.txt", "columns.txt", "count.txt")):
                    raise Refused("정상 파트의 필수 메타데이터가 없습니다. 별도 복구가 필요합니다")
                if dest.exists():
                    if file_manifest(source) != file_manifest(dest):
                        if part.get("backup_verified"):
                            raise Refused("검증 완료했던 백업과 현재 파트 불일치")
                        shutil.rmtree(str(dest))
                        copy_verified(source, dest)
                else:
                    copy_verified(source, dest)
                part["backup_verified"] = True
                self.save()
            checks = self.sql("CHECK TABLE " + table_sql(t) + " PARTITION ID " + literal(t["partition_id"])
                              + " SETTINGS check_query_single_value_result=0 FORMAT JSONEachRow")
            if not checks or any(p["is_passed"] != 1 for p in checks):
                raise Refused("정상 파트 무결성 검사 실패: " + key)
            isolated = root / "detached"
            isolated.mkdir(exist_ok=True)
            for part in t["detached_inventory"]:
                source = contained(Path(t["host_path"]) / "detached", Path(t["host_path"]) / "detached" / part["name"])
                dest = isolated / part["name"]
                if source.exists():
                    if dest.exists():
                        if file_manifest(dest) != part["files"]:
                            shutil.rmtree(str(dest))
                    if file_manifest(source) != part["files"]:
                        raise Refused("점검 후 격리본 파일 변경: " + part["name"])
                    # copy + verify before removing the original, including cross-device backups.
                    if not dest.exists():
                        copy_verified(source, dest)
                    shutil.rmtree(str(source))
                elif not dest.is_dir() or file_manifest(dest) != part["files"]:
                    raise Refused("격리본을 찾을 수 없습니다: " + part["name"])
            t["prepared"] = True
            t["phase"] = "prepared"
            self.save()
        s["phase"] = "prepared"
        self.save()

    def register_partition(self, target):
        t, s = target, self.state
        if t.get("phase") == "verified":
            return
        before = t["before"]
        if t["phase"] in ("prepared", "detaching"):
            current = self.client.parts(t)
            if current:
                if signatures(current) != signatures(before):
                    raise Refused("DETACH 전 데이터가 기준과 다릅니다")
                t["phase"] = "detaching"
                self.save()
                self.sql("ALTER TABLE " + table_sql(t) + " DETACH PARTITION ID " + literal(t["partition_id"]))
            t["phase"] = "detached"
            self.save()
        if t["phase"] in ("detached", "attaching"):
            current = self.client.parts(t)
            # A previous ATTACH may have completed before interruption.
            if not current:
                t["phase"] = "attaching"
                self.save()
                self.sql("ALTER TABLE " + table_sql(t) + " ATTACH PARTITION ID " + literal(t["partition_id"]))
            t["phase"] = "attached"
            self.save()
        after = self.client.parts(t)
        if sum(p["rows"] for p in before) != sum(p["rows"] for p in after) or signatures(before) != signatures(after):
            raise Refused("재등록 후 행 수/체크섬 불일치: " + target_key(t))
        checks = self.sql("CHECK TABLE " + table_sql(t) + " PARTITION ID " + literal(t["partition_id"])
                          + " SETTINGS check_query_single_value_result=0 FORMAT JSONEachRow")
        if not checks or any(p["is_passed"] != 1 for p in checks):
            raise Refused("재등록 후 CHECK TABLE 실패")
        if loss_parts(self.client.queue(), t):
            raise Refused("재등록 후에도 해당 복제 오류가 남아 있습니다")
        t["phase"] = "verified"
        t["rows_preserved"] = sum(p["rows"] for p in after)
        self.save()
        self.event("검증 완료: {} / {}행".format(target_key(t), t["rows_preserved"]))

    def resume_services(self):
        s = self.state
        for t in s["targets"]:
            if target_key(t) in s["merges_stopped"]:
                self.sql("SYSTEM START MERGES " + table_sql(t))
                s["merges_stopped"].remove(target_key(t))
                self.save()
        self.client.docker("start", *s["service_names"])
        s["phase"] = "services_resumed"
        s["restarted_utc"] = utc()
        self.save()

    def execute(self):
        s = self.state
        if s["phase"] == "complete":
            self.event("이미 완료된 작업입니다. 재등록하지 않습니다.")
            return
        if self.client.query("SELECT query_id FROM system.processes WHERE query_kind='Alter' FORMAT JSONEachRow"):
            raise Refused("진행 중인 ALTER가 있습니다. 완료 여부를 확인한 뒤 재개하십시오")
        if any(t.get("phase") in ("detaching", "detached", "attaching", "attached") for t in s["targets"]):
            if any(d["running"] for d in self.client.inspect(s["service_names"])):
                raise Refused("데이터 재등록 중 서비스가 외부에서 실행됐습니다. 정지 상태를 확인한 뒤 재개하십시오")
        if self.client.query("SELECT query_id FROM system.processes WHERE query_kind='Alter' FORMAT JSONEachRow"):
            raise Refused("진행 중인 ALTER가 있습니다. 완료 여부를 확인한 뒤 재개하십시오")
        if s["phase"] not in ("data_verified", "services_resumed", "verification_pending"):
            if not all(t.get("prepared") for t in s["targets"]):
                self.stop_and_backup()
            for t in s["targets"]:
                self.register_partition(t)
            for t in s["targets"]:
                others = [p for p in self.client.parts(t, other=True) if not any(
                    p["partition_id"] == x["partition_id"] and t["database"] == x["database"]
                    and t["table"] == x["table"] for x in s["targets"])]
                if signatures(others) != signatures(t["other_before"]):
                    raise Refused("다른 파티션이 변경됐습니다. 검증을 중단합니다")
            # Delete only exact failed-part copies proven empty, retaining nonempty forensic backups.
            for t in s["targets"]:
                for part in t["detached_inventory"]:
                    if part["bare_name"] not in [e["part"] for e in t["errors"]] or part["bytes"]:
                        continue
                    path = self.directory / "backup" / target_key(t) / "detached" / part["name"]
                    if path.exists():
                        files = file_manifest(path)
                        if not files or any(f[1] for f in files):
                            raise Refused("삭제 직전 손상 파트가 비어 있지 않습니다")
                        shutil.rmtree(str(path))
                        self.event("0바이트 손상 사본 삭제: " + part["name"])
            s["phase"] = "data_verified"
            self.save()
        if s["phase"] == "data_verified":
            self.resume_services()
        self.verify_runtime()

    def verify_runtime(self):
        s = self.state
        deadline = time.monotonic() + s["health_wait"]
        while True:
            services = self.client.inspect(s["service_names"])
            valid = all(d["running"] and d["health"] not in ("starting", "unhealthy") for d in services)
            if valid:
                try:
                    with urllib.request.urlopen(s["health_url"], timeout=5) as r:
                        ready = r.status == 200 and json.load(r).get("status") == "ok"
                    if ready and self.client.collector(s["ingester"])["health"] == 200:
                        break
                except (OSError, ValueError, Refused):
                    pass
            if time.monotonic() >= deadline:
                s["phase"] = "verification_pending"
                self.save()
                raise Refused("서비스 정상화 검증 대기 시간 초과. 서비스 실행 여부를 확인하고 --resume 하십시오")
            time.sleep(2)
        first = self.client.collector(s["ingester"])
        time.sleep(s["observe_seconds"])
        last = self.client.collector(s["ingester"])
        if not last["metrics"] or last["health"] != 200:
            raise Refused("수집기 상태/내부 메트릭을 검증할 수 없습니다")
        failures = {k: v - first["metrics"].get(k, 0) for k, v in last["metrics"].items()
                    if "receiver_refused" in k or "exporter_send_failed" in k}
        if any(v > 0 for v in failures.values()):
            raise Refused("관찰 구간에 수신 거부/전송 실패가 증가했습니다")
        queue = self.client.queue()
        if any(loss_parts(queue, t) for t in s["targets"]):
            raise Refused("관찰 구간에 대상 복제 오류가 재발했습니다")
        replicas = []
        for t in s["targets"]:
            rows = self.client.query("SELECT is_readonly,is_session_expired,absolute_delay FROM system.replicas WHERE "
                                     + table_filter(t) + " FORMAT JSONEachRow")
            if not rows or any(r["is_readonly"] or r["is_session_expired"] or r["absolute_delay"] for r in rows):
                raise Refused("최종 replica 상태 이상")
            replicas.extend(rows)
        # Prove fresh writes; readiness alone is insufficient after OpAMP startup.
        since = max(dt.datetime.fromisoformat(s["restarted_utc"]),
                    dt.datetime.now(dt.timezone.utc) - dt.timedelta(minutes=2))
        ms = int(since.timestamp() * 1000)
        stamp = literal(since.strftime("%Y-%m-%d %H:%M:%S"))
        metrics = self.client.query("SELECT count() AS rows FROM signoz_metrics.samples_v4 WHERE unix_milli >= "
                                    + str(ms - 60000) + " AND inserted_at_unix_milli >= " + str(ms)
                                    + " SETTINGS max_execution_time=10 FORMAT JSONEachRow")[0]["rows"]
        traces = self.client.query("SELECT count() AS rows FROM signoz_traces.signoz_index_v3 WHERE timestamp >= "
                                   "toDateTime64(" + stamp + ",3,'UTC') AND inserted_at >= toDateTime64("
                                   + stamp + ",3,'UTC') SETTINGS max_execution_time=10 FORMAT JSONEachRow")[0]["rows"]
        if not metrics:
            s["phase"] = "verification_pending"
            self.save()
            raise Refused("신규 메트릭 적재가 아직 없습니다. 수집 경로를 확인한 뒤 --resume 하십시오")
        https = {"checked": False}
        if s.get("https_url"):
            context = ssl.create_default_context(cafile=s["ca_cert"])
            with urllib.request.urlopen(s["https_url"], context=context, timeout=10) as r:
                if r.status != 200:
                    raise Refused("HTTPS 응답이 200이 아닙니다")
                expected_url, actual_url = urllib.parse.urlsplit(s["https_url"]), urllib.parse.urlsplit(r.geturl())
                if actual_url.scheme != "https" or actual_url.hostname != expected_url.hostname:
                    raise Refused("HTTPS가 다른 호스트 또는 HTTP로 리디렉션됐습니다")
                https = {"checked": True, "http": r.status, "certificate_verified": True, "ca_cert": s["ca_cert"]}
        s["phase"] = "complete"
        s["completed_utc"] = utc()
        s["verification"] = {"replicas": replicas, "remaining_queue_count": len(queue),
                             "observe_seconds": s["observe_seconds"],
                             "collector_failure_delta": failures, "metrics_new_rows": metrics,
                             "traces_new_rows": traces, "https": https}
        self.save()
        save_json(self.directory / "result.json", {"phase": "complete", "host": s["identity"]["host"],
                  "targets": [{"target": target_key(t), "rows_preserved": t["rows_preserved"]} for t in s["targets"]],
                  "verification": s["verification"], "backup": str(self.directory)})
        self.event("복제 조치·수집 검증 완료. HTTPS 검증 여부는 result.json을 확인하십시오.")


def parser():
    p = argparse.ArgumentParser(description="기본은 사전 확인만 수행합니다. Linux Docker 호스트에서 실행하십시오.")
    source = p.add_mutually_exclusive_group(required=True)
    source.add_argument("--report", type=Path)
    source.add_argument("--resume", type=Path, help="기존 작업 디렉토리; 완료된 파티션은 다시 처리하지 않음")
    select = p.add_mutually_exclusive_group()
    select.add_argument("--target", action="append", help="DB.TABLE:YYYYMMDD; 여러 번 지정 가능")
    select.add_argument("--all-reported-targets", action="store_true")
    p.add_argument("--apply", action="store_true")
    p.add_argument("--expect-host", required=True)
    p.add_argument("--accept-unrecoverable-loss", action="store_true")
    p.add_argument("--confirm-merges-running", action="store_true", help="다른 작업에서 merges를 정지하지 않았음을 확인")
    p.add_argument("--work-dir", type=Path, help="신규 빈 백업/상태 디렉토리. 데이터 디렉토리 바깥에 지정")
    p.add_argument("--signoz", default="signoz-signoz-0")
    p.add_argument("--ingester", default="signoz-ingester-1")
    p.add_argument("--observe-seconds", type=int, default=60)
    p.add_argument("--health-wait", type=int, default=180)
    p.add_argument("--health-url", default="http://127.0.0.1:8080/api/v1/health")
    p.add_argument("--https-url", help="현장 HTTPS health URL; --ca-cert 필수")
    p.add_argument("--ca-cert", type=Path, help="실제 현장 CA 공개 인증서 경로")
    return p


def main(argv=None):
    args = parser().parse_args(argv)
    job = None
    try:
        if platform.system() != "Linux":
            raise Refused("현장 Linux Docker 호스트에서 실행하십시오. 로컬 Mac은 조치 대상이 아닙니다")
        if args.observe_seconds < 0 or args.health_wait < 1:
            raise Refused("잘못된 대기 시간")
        if args.https_url:
            if not args.https_url.startswith("https://") or not args.ca_cert:
                raise Refused("HTTPS URL에는 --ca-cert를 지정하십시오")
            ssl.create_default_context(cafile=str(args.ca_cert))
        if args.resume:
            directory = args.resume.resolve()
            if args.resume.is_symlink():
                raise Refused("작업 디렉토리 심볼릭 링크 거부")
            state = json.loads((directory / "state.json").read_text())
            if state.get("schema") != "signoz-replication-repair/v1":
                raise Refused("지원하지 않는 작업 기록")
            client = Client(state["container"])
            same_identity(state["identity"], client.identity())
            now_services = client.inspect(state["service_names"])
            if {d["id"] for d in now_services} != {d["id"] for d in state["services_before"]}:
                raise Refused("작업 이후 정지/재개 대상 컨테이너가 교체됐습니다")
            targets = state["targets"]
        else:
            report = json.loads(args.report.read_text())
            if report.get("schema") != SCHEMA:
                raise Refused("지원하지 않는 점검 보고서")
            client = Client(report["identity"]["container"]["name"])
            identity = client.identity()
            same_identity(report["identity"], identity)
            selected = set(args.target or [])
            if not args.all_reported_targets and not selected:
                raise Refused("--target 또는 --all-reported-targets로 대상을 명시하십시오")
            known = {target_key(t) for t in report["targets"]}
            if selected - known:
                raise Refused("보고서에 없는 대상: " + ", ".join(sorted(selected - known)))
            targets = [evaluate(client, t, identity) for t in report["targets"]
                       if args.all_reported_targets or target_key(t) in selected]
            if not targets:
                raise Refused("조치 대상이 없습니다")
            services = client.inspect([args.signoz, args.ingester])
            if len({d["id"] for d in services}) != 2 or any(not d["running"] for d in services):
                raise Refused("SigNoZ/수집기 컨테이너 2개가 실행 중이어야 합니다")
            if client.container in [d["name"] for d in services]:
                raise Refused("ClickHouse를 정지 대상으로 지정할 수 없습니다")
            repositories = [d["image_tag"].rsplit(":", 1)[0].rsplit("/", 1)[-1] for d in services]
            if repositories != ["signoz", "signoz-otel-collector"]:
                raise Refused("SigNoZ/Collector 이미지가 아닌 컨테이너는 정지하지 않습니다")
            state = {"schema": "signoz-replication-repair/v1", "identity": identity,
                     "container": client.container, "targets": targets, "phase": "preflight",
                     "service_names": [args.signoz, args.ingester], "services_before": services,
                     "signoz": args.signoz, "merges_stopped": [], "observe_seconds": args.observe_seconds,
                     "health_wait": args.health_wait, "health_url": args.health_url,
                     "ingester": args.ingester, "https_url": args.https_url,
                     "ca_cert": str(args.ca_cert.resolve()) if args.ca_cert else None}
            directory = args.work_dir
        if state["identity"]["host"] != args.expect_host:
            raise Refused("--expect-host와 실제 호스트 불일치")
        print("대상 호스트: " + state["identity"]["host"])
        for t in targets:
            print("대상: {} / 오류 {}건".format(target_key(t), len(t["errors"])))
        if not args.apply:
            print("사전 확인 완료. 서버 상태를 변경하지 않았습니다. 실제 적용에는 --apply가 필요합니다.")
            return 0
        if os.geteuid() != 0:
            raise Refused("sudo python3로 실행하십시오")
        if not shutil.which("nsenter"):
            raise Refused("수집기 검증에 필요한 nsenter(util-linux)가 없습니다. 아직 서비스를 정지하지 않았습니다")
        if not args.accept_unrecoverable_loss or not args.confirm_merges_running:
            raise Refused("--accept-unrecoverable-loss 및 --confirm-merges-running 확인이 필요합니다")
        if not args.resume:
            # Validate post-repair checks before causing an outage.
            with urllib.request.urlopen(state["health_url"], timeout=5) as r:
                if r.status != 200 or json.load(r).get("status") != "ok":
                    raise Refused("사전 SigNoZ health 확인 실패")
            if client.collector(state["ingester"])["health"] != 200:
                raise Refused("사전 수집기 health 확인 실패")
            client.query("SELECT unix_milli,inserted_at_unix_milli FROM signoz_metrics.samples_v4 LIMIT 0 FORMAT JSONEachRow")
            client.query("SELECT timestamp,inserted_at FROM signoz_traces.signoz_index_v3 LIMIT 0 FORMAT JSONEachRow")
            if not directory:
                raise Refused("--work-dir로 신규 백업 위치를 지정하십시오")
            if directory.exists() or directory.is_symlink():
                raise Refused("작업 디렉토리가 이미 존재합니다. 이어가려면 --resume을 사용하십시오")
            directory = directory.absolute()
            for t in targets:
                try:
                    directory.resolve().relative_to(Path(t["data_root"]).resolve())
                except ValueError:
                    continue
                raise Refused("백업 위치는 ClickHouse 데이터 디렉토리 바깥이어야 합니다")
            estimate = sum(p["bytes_on_disk"] for t in targets for p in t["parts"]) + sum(
                p["bytes"] for t in targets for p in t["detached_inventory"])
            if shutil.disk_usage(directory.parent).free < estimate:
                raise Refused("백업 여유 공간 부족")
            directory.mkdir(mode=0o700)
            save_json(directory / "state.json", state, exclusive=True)
        with host_lock(state["identity"]), (directory / "repair.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            job = Repair(client, directory, state)
            job.execute()
        return 0
    except (Refused, OSError, ValueError, KeyError, KeyboardInterrupt) as e:
        print("조치 중단: " + str(e), file=sys.stderr)
        if job:
            job.state["last_error"] = str(e)
            job.save()
            print("기록: " + str(job.directory / "state.json"), file=sys.stderr)
            print("현재 파티션 단계와 컨테이너 상태를 확인하고 --resume으로 이어가십시오. "
                  "데이터 미등록 상태에서 서비스를 자동 재개하지 않습니다.", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
