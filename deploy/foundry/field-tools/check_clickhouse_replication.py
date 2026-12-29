#!/usr/bin/env python3
"""Read-only ClickHouse replication inspection; also shared by the repair tool."""
import argparse
import datetime as dt
import hashlib
import json
import os
from pathlib import Path
import re
import socket
import subprocess
import sys
import time
import textwrap
import tempfile

SCHEMA = "signoz-replication-check/v1"
LOSS = "NO_REPLICA_HAS_PART"
DEFAULT_CONTAINER = "signoz-telemetrystore-clickhouse-0-0"


class Refused(RuntimeError):
    pass


def utc():
    return dt.datetime.now(dt.timezone.utc).isoformat()


def ident(value):
    if not re.fullmatch(r"[A-Za-z_][A-Za-z_0-9]*", value):
        raise Refused("지원하지 않는 DB/테이블 이름: " + str(value))
    return "`" + value + "`"


def literal(value):
    return "'" + value.replace("\\", "\\\\").replace("'", "\\'") + "'"


def target_key(target):
    return "{database}.{table}:{partition_id}".format(**target)


def table_sql(target):
    return ident(target["database"]) + "." + ident(target["table"])


def table_filter(target):
    return "database={} AND table={}".format(literal(target["database"]), literal(target["table"]))


def part_partition(name):
    m = re.fullmatch(r"(\d{8})_\d+_\d+_\d+(?:_\d+)?", name)
    if not m:
        raise Refused("날짜 파티션 형식이 아닌 파트는 자동 조치하지 않습니다: " + name)
    dt.datetime.strptime(m[1], "%Y%m%d")
    return m[1]


def run(args, timeout=120):
    try:
        p = subprocess.run(args, text=True, capture_output=True, timeout=timeout)
    except subprocess.TimeoutExpired as e:
        raise Refused("명령 시간 초과; 적용 중이면 작업 기록으로 상태를 확인하십시오") from e
    if p.returncode:
        error = re.sub(r"https?://[^\s\"']+", "[URL_REDACTED]", p.stderr)
        raise Refused("명령 실패(exit={}): {}".format(p.returncode, error[-1000:]))
    return p.stdout


def save_json(path, value, exclusive=False):
    path = Path(path)
    if path.is_symlink():
        raise Refused("심볼릭 링크에는 기록하지 않습니다: " + str(path))
    data = (json.dumps(value, ensure_ascii=False, indent=2) + "\n").encode()
    if exclusive:
        fd = os.open(str(path), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
    else:
        fd, name = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp", dir=str(path.parent))
        tmp = Path(name)
        try:
            with os.fdopen(fd, "wb") as f:
                f.write(data)
                f.flush()
                os.fsync(f.fileno())
            os.replace(str(tmp), str(path))
        finally:
            if tmp.exists():
                tmp.unlink()


def digest_file(path):
    h = hashlib.sha256()
    with Path(path).open("rb") as f:
        for block in iter(lambda: f.read(1024 * 1024), b""):
            h.update(block)
    return h.hexdigest()


def file_manifest(path):
    path = Path(path)
    if path.is_symlink() or not path.is_dir():
        raise Refused("일반 디렉토리가 아닙니다: " + str(path))
    rows = []
    for child in sorted(path.rglob("*")):
        if child.is_symlink():
            raise Refused("파트 내부 심볼릭 링크 발견: " + str(child))
        if child.is_file():
            rows.append([str(child.relative_to(path)), child.stat().st_size, digest_file(child)])
        elif not child.is_dir():
            raise Refused("파트 내부 특수 파일 발견: " + str(child))
    return rows


class Client:
    def __init__(self, container=DEFAULT_CONTAINER):
        self.container = container

    def docker(self, *args, **kwargs):
        return run(["docker"] + list(args), **kwargs)

    def query(self, sql):
        text = self.docker("exec", self.container, "clickhouse-client", "--query", sql)
        rows = [json.loads(line) for line in text.splitlines() if line.strip()]
        # Stock ClickHouse may quote UInt64 JSON values; arithmetic must remain numeric.
        numbers = {"num_tries", "total_replicas", "active_replicas", "is_leader", "is_readonly",
                   "is_session_expired", "queue_size", "absolute_delay", "rows", "bytes_on_disk",
                   "min_block_number", "max_block_number", "files", "is_passed"}
        for row in rows:
            for key in numbers.intersection(row):
                row[key] = int(row[key])
        return rows

    def inspect(self, names):
        data = json.loads(self.docker("inspect", *names))
        # Never persist Config.Env, credentials, or full inspect output.
        return [{"id": d["Id"], "name": d["Name"].lstrip("/"),
                 "image": d["Image"], "image_tag": d["Config"]["Image"],
                 "running": d["State"]["Running"], "started": d["State"]["StartedAt"],
                 "pid": d["State"]["Pid"],
                 "health": d["State"].get("Health", {}).get("Status"),
                 "oom": d["State"]["OOMKilled"], "restarts": d["RestartCount"],
                 "mounts": [{k: m[k] for k in ("Type", "Source", "Destination", "RW")}
                            for m in d["Mounts"]]} for d in data]

    def collector(self, container):
        pid = self.inspect([container])[0]["pid"]
        if not pid:
            raise Refused("수집기가 실행 중이 아닙니다")
        code = textwrap.dedent('''\
            import json, urllib.request
            with urllib.request.urlopen('http://127.0.0.1:13133/', timeout=5) as r:
                health = r.status
            with urllib.request.urlopen('http://127.0.0.1:8888/metrics', timeout=5) as r:
                text = r.read().decode()
            metrics = {}
            for line in text.splitlines():
                if line.startswith('#'):
                    continue
                fields = line.split()
                if len(fields) < 2:
                    continue
                key = fields[0].split('{')[0]
                if any(s in key for s in ['receiver_accepted', 'receiver_refused', 'exporter_sent', 'exporter_send_failed']):
                    metrics[key] = metrics.get(key, 0) + float(fields[1])
            print(json.dumps({'health': health, 'metrics': metrics}))
        ''')
        return json.loads(run(["nsenter", "-t", str(pid), "-n", sys.executable, "-c", code]))

    def identity(self):
        info = json.loads(self.docker("info", "--format", "{{json .}}"))
        machine = Path("/etc/machine-id")
        version = self.query("SELECT version() AS version FORMAT JSONEachRow")[0]["version"]
        return {"host": socket.gethostname(), "engine_host": info["Name"],
                "engine_id": info["ID"], "machine_id": machine.read_text().strip() if machine.exists() else None,
                "version": version, "container": self.inspect([self.container])[0]}

    def queue(self):
        return self.query("SELECT database,table,type,new_part_name,num_tries,create_time,last_attempt_time,"
                          "substring(last_exception,1,1000) AS last_exception FROM system.replication_queue "
                          "ORDER BY database,table,new_part_name FORMAT JSONEachRow")

    def details(self, target):
        where = table_filter(target)
        replicas = self.query("SELECT replica_name,total_replicas,active_replicas,is_leader,is_readonly,"
                              "is_session_expired,queue_size,absolute_delay FROM system.replicas WHERE "
                              + where + " FORMAT JSONEachRow")
        tables = self.query("SELECT uuid,engine,create_table_query,data_paths FROM system.tables WHERE database="
                            + literal(target["database"]) + " AND name=" + literal(target["table"])
                            + " FORMAT JSONEachRow")
        detached = self.query("SELECT name,reason FROM system.detached_parts WHERE " + where
                              + " FORMAT JSONEachRow")
        if len(tables) != 1:
            raise Refused("테이블을 확정할 수 없습니다: " + target_key(target))
        return {"replicas": replicas, "definition": tables[0], "parts": self.parts(target), "detached": detached}

    def parts(self, target, other=False):
        op = "!=" if other else "="
        return self.query("SELECT name,partition_id,min_block_number,max_block_number,rows,bytes_on_disk,"
                          "hex(hash_of_all_files) AS checksum,path FROM system.parts WHERE active AND "
                          + table_filter(target) + " AND partition_id" + op + literal(target["partition_id"])
                          + " ORDER BY name FORMAT JSONEachRow")


def inspect_report(client, observe=0):
    identity = client.identity()
    first = client.queue()
    if observe:
        print("복제 재시도 관찰: {}초".format(observe), file=sys.stderr, flush=True)
        time.sleep(observe)
    queue = client.queue() if observe else first
    previous = {(r["database"], r["table"], r["new_part_name"]): r for r in first}
    targets, unsupported = {}, []
    for r in queue:
        if r["type"] != "GET_PART" or LOSS not in r["last_exception"] or r["num_tries"] < 2:
            continue
        try:
            partition = part_partition(r["new_part_name"])
            ident(r["database"])
            ident(r["table"])
        except (Refused, ValueError) as e:
            unsupported.append(str(e))
            continue
        key = (r["database"], r["table"], partition)
        target = targets.setdefault(key, {"database": key[0], "table": key[1], "partition_id": key[2], "errors": []})
        old = previous.get((key[0], key[1], r["new_part_name"]))
        target["errors"].append({"part": r["new_part_name"], "tries": r["num_tries"],
                                 "tries_increased": bool(old and r["num_tries"] > old["num_tries"])})
    for target in targets.values():
        target.update(client.details(target))
    replicas = client.query("SELECT database,table,is_readonly,is_session_expired,queue_size,absolute_delay "
                            "FROM system.replicas ORDER BY database,table FORMAT JSONEachRow")
    return {"schema": SCHEMA, "generated_utc": utc(), "identity": identity, "replicas": replicas,
            "observe_seconds": observe, "queue": queue, "targets": list(targets.values()),
            "unsupported": unsupported}


def main(argv=None):
    parser = argparse.ArgumentParser(description="조회 전용: SELECT/docker inspect만 사용하며 DB 상태를 변경하지 않습니다.")
    parser.add_argument("--container", default=DEFAULT_CONTAINER)
    parser.add_argument("--output", type=Path, help="신규 JSON 보고서 경로(덮어쓰기 거부)")
    parser.add_argument("--observe-seconds", type=int, default=0)
    args = parser.parse_args(argv)
    try:
        if args.observe_seconds < 0:
            raise Refused("관찰 시간은 0 이상이어야 합니다")
        report = inspect_report(Client(args.container), args.observe_seconds)
        if args.output:
            save_json(args.output, report, exclusive=True)
            print("보고서: " + str(args.output))
            print("호스트: " + report["identity"]["host"])
            for t in report["targets"]:
                print("대상: {} / 반복 오류 {}건".format(target_key(t), len(t["errors"])))
            print("전체 대기열 {}건 / 조치 후보 {}개".format(len(report["queue"]), len(report["targets"])))
        else:
            print(json.dumps(report, ensure_ascii=False, indent=2))
        unhealthy = any(r["is_readonly"] or r["is_session_expired"] for r in report["replicas"])
        return 2 if unhealthy or report["targets"] or report["unsupported"] or any(r["last_exception"] for r in report["queue"]) else 0
    except (Refused, OSError, ValueError, KeyError) as e:
        print("점검 실패: " + str(e), file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
