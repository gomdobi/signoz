# ClickHouse 데이터 저장소 운영 런북

이 문서는 100.203과 100.204의 SigNoZ ClickHouse 데이터를 Docker named volume에서 호스트 LVM의 `/data/sayit-clickhouse`로 운영하기 위한 절차다. 정상 업그레이드와 기존 named volume에서의 초기 이전·롤백을 구분한다.

## 저장소 전환 당시 상태

확인일은 2026-09-01이다. 표의 사용량·장치 정보는 전환 당시 값이며 현재 용량으로 재사용하지 않는다. 이후 배포·복제 오류 정리·보관본 삭제 이력은 [배포 메모](GOMDOBI_DEPLOY_NOTES.md)를 확인한다.

| 서버 | 블록 장치 | LVM | 파일시스템 | 영구 mount | ClickHouse 호스트 경로 | 전환 직후 사용량 |
| --- | --- | --- | --- | --- | --- | --- |
| 100.203 | `/dev/sdc1` | `vg_data/lv_data` | ext4 | `/data` | `/data/sayit-clickhouse` | 약 119GB, 여유 68GB |
| 100.204 | `/dev/sdc1` | `vg_data/lv_data` | ext4 | `/data` | `/data/sayit-clickhouse` | 약 1.8GB, 여유 185GB |

- 100.203 `/data` UUID: `d48f504d-9e47-425f-a169-2adc0833be7a`
- 100.204 `/data` UUID: `f2157163-5ec1-4063-a220-c8737e5efa29`
- 컨테이너 경로: `/var/lib/clickhouse`
- 전환 시 확인한 숫자 소유권·모드: `101:101:777`
- 이전 Docker 볼륨: `signoz-clickhouse`
- 이전 볼륨 데이터 경로: `/app/docker/volumes/signoz-clickhouse/_data`
- 롤백 Compose: `/app/signoz-runtime/compose.clickhouse-volume.rollback.yaml`

숫자 소유권과 모드는 새 정책값이 아니라 전환 당시 원본과 일치시킨 검증값이다. 변경이 필요하면 ClickHouse 이미지의 실제 실행 UID/GID와 기존 데이터 권한을 다시 확인한다.

## 형상관리 기준

운영 기준은 `deploy/foundry/casting.yaml`이다. Foundry가 생성한 ClickHouse named volume mount를 JSON Patch `test`로 확인한 다음 `/data/sayit-clickhouse:/var/lib/clickhouse`로 교체하고, 더 이상 쓰지 않는 ClickHouse top-level volume 선언을 제거한다.

```yaml
- op: test
  path: /services/signoz-telemetrystore-clickhouse-0-0/volumes/0
  value: signoz-telemetrystore-0-0-data:/var/lib/clickhouse
- op: replace
  path: /services/signoz-telemetrystore-clickhouse-0-0/volumes/0
  value: /data/sayit-clickhouse:/var/lib/clickhouse
- op: remove
  path: /volumes/signoz-telemetrystore-0-0-data
```

Foundry patch는 생성 후 `pours`에 쓰기 전에 적용된다. `test`가 실패하면 upstream 생성 구조가 바뀐 것이므로 patch를 제거하거나 생성 Compose를 직접 수정하지 말고 새 생성물을 비교한다.

공식 근거:

- [SigNoZ Foundry patches](https://github.com/SigNoz/foundry/blob/main/docs/concepts/patches.md)
- [SigNoZ Foundry casting](https://github.com/SigNoz/foundry/blob/main/docs/concepts/casting.md)

## 정상 SigNoZ 업그레이드

정상 업그레이드에서는 데이터 복사나 이전 볼륨 재연결을 수행하지 않는다.

1. 로컬 전용 브랜치에서 upstream 정식 릴리즈와 `casting.yaml` 변경을 반영한다.
2. `foundryctl forge`로 Compose를 다시 생성한다.
3. ClickHouse bind mount가 정확히 한 건이고 이전 named volume mount가 없는지 확인한다.
4. 승인된 대상 서버에서 `/data` LVM mount와 여유 공간을 확인한 뒤 배포한다. 한 서버의 승인을 다른 서버 배포로 확대하지 않는다.
5. 100.204에서는 기존 runtime override를 함께 적용한다.

```bash
foundryctl forge --no-updater --no-ledger \
  -f deploy/foundry/casting.yaml \
  -p deploy/foundry/pours

docker compose \
  -f deploy/foundry/pours/deployment/compose.yaml \
  config --quiet

test "$(grep -Fc '/data/sayit-clickhouse:/var/lib/clickhouse' deploy/foundry/pours/deployment/compose.yaml)" -eq 1
! grep -qE 'signoz-clickhouse|signoz-telemetrystore-0-0-data:/var/lib/clickhouse' deploy/foundry/pours/deployment/compose.yaml
```

서버 배포 전 확인:

```bash
test "$(findmnt -n -o TARGET -T /data/sayit-clickhouse)" = "/data"
test "$(findmnt -n -o SOURCE -T /data/sayit-clickhouse)" = "/dev/mapper/vg_data-lv_data"
df -hT /data
stat -c '%u:%g:%a %n' /data/sayit-clickhouse
```

ClickHouse 이미지 버전이 바뀌면 공식 릴리즈의 지원 업그레이드 경로와 디스크 여유 공간을 추가로 확인한다.

## 기존 named volume에서 초기 이전

이 절차는 ClickHouse 컨테이너의 현재 mount가 `volume signoz-clickhouse ... /var/lib/clickhouse`로 확인된 경우에만 사용한다. 현재 운영 상태처럼 이미 `/data/sayit-clickhouse` bind mount를 사용하는 서버에는 반복 실행하지 않는다. 다른 저장소로 다시 이동하려면 실제 현재 mount를 새 원본으로 정하고 별도 이전 계획을 검증한다. 정상 버전 업그레이드에는 이 절차를 사용하지 않는다.

### 1. 사전 검증

```bash
source_dir=$(sudo docker volume inspect -f '{{.Mountpoint}}' signoz-clickhouse)
target_dir=/data/sayit-clickhouse

sudo test -d "$source_dir"
test -d "$target_dir"
test "$(findmnt -n -o TARGET -T "$target_dir")" = "/data"
test "$(findmnt -n -o SOURCE -T "$target_dir")" = "/dev/mapper/vg_data-lv_data"
df -hT /data
sudo docker volume inspect signoz-clickhouse
```

이하 이전 명령은 같은 shell에서 `source_dir`와 `target_dir` 값을 유지하거나 각 명령 전에 두 값을 다시 선언한다. `source_dir`는 Docker 조회 결과로 고정하며 경로를 추정하지 않는다.

ClickHouse가 기존 볼륨을 사용 중인지, 미완료 mutation이 없는지, SigNoZ API가 정상인지 확인한다.

```bash
sudo docker inspect signoz-telemetrystore-clickhouse-0-0 \
  --format '{{range .Mounts}}{{if eq .Destination "/var/lib/clickhouse"}}{{.Type}} {{.Name}} {{.Source}} {{.Destination}}{{end}}{{end}}'
sudo docker exec signoz-telemetrystore-clickhouse-0-0 \
  clickhouse-client --query "SELECT count() FROM system.mutations WHERE NOT is_done"
curl -fsS http://127.0.0.1:8080/api/v1/health
```

### 2. 롤백 Compose 보존

100.203:

```bash
sudo install -d -m 0755 /app/signoz-runtime
sudo install -m 0644 \
  /app/signoz/deploy/foundry/pours/deployment/compose.yaml \
  /app/signoz-runtime/compose.clickhouse-volume.rollback.yaml
sudo docker compose \
  --project-directory /app/signoz/deploy/foundry/pours/deployment \
  -f /app/signoz-runtime/compose.clickhouse-volume.rollback.yaml \
  config --quiet
```

100.204는 검증 명령에 아래 파일을 추가한다.

```text
-f /app/signoz-runtime/docker-compose.204.override.yaml
```

### 3. 온라인 선복사

서비스를 유지한 상태에서 1차 복사를 수행한다. 이 단계에서는 ClickHouse 파일이 생성·정리되므로 rsync 종료 코드 24가 발생할 수 있다. 완료 판정은 서비스 정지 후 최종 동기화로 한다.

```bash
sudo rsync -aHAX --numeric-ids --delete-delay --stats \
  "$source_dir/" "$target_dir/"
```

### 4. 서비스 정지와 최종 동기화

Compose를 내릴 때 `-v` 또는 `--volumes`를 사용하지 않는다. 100.204는 runtime override를 함께 지정한다.

Docker 공식 문서상 `docker compose down`의 `-v`/`--volumes` 옵션은 Compose에 선언된 named volume과 컨테이너의 anonymous volume을 제거한다. 이 절차에서는 해당 옵션을 사용하지 않는다: [docker compose down](https://docs.docker.com/reference/cli/docker/compose/down/).

```bash
cd /app/signoz
sudo docker compose \
  -f deploy/foundry/pours/deployment/compose.yaml \
  down

test -z "$(sudo docker ps -q --filter name='^/signoz-telemetrystore-clickhouse-0-0$')"

sudo rsync -aHAX --numeric-ids --delete --stats \
  "$source_dir/" "$target_dir/"

sudo rsync -aHAXn --numeric-ids --delete --itemize-changes \
  "$source_dir/" "$target_dir/"
```

최종 rsync는 종료 코드 `0`이어야 하고, 바로 뒤 dry-run은 출력이 없어야 한다. 원본과 대상의 `stat -c '%u:%g:%a'`와 `du -sh`도 비교한다.

### 5. 단계별 기동

ClickHouse 서비스를 지정하여 bind mount와 데이터 조회를 검증한 뒤 전체 스택을 기동한다. 현재 Compose의 `depends_on`은 ClickHouse Keeper의 정상 상태와 user-scripts 준비 서비스의 성공 종료를 요구한다.

```bash
sudo docker compose \
  -f deploy/foundry/pours/deployment/compose.yaml \
  up -d signoz-telemetrystore-clickhouse-0-0

sudo docker inspect signoz-telemetrystore-clickhouse-0-0 \
  --format '{{.State.Health.Status}}'
sudo docker inspect signoz-telemetrystore-clickhouse-0-0 \
  --format '{{range .Mounts}}{{if eq .Destination "/var/lib/clickhouse"}}{{.Type}} {{.Source}} {{.Destination}}{{end}}{{end}}'
sudo docker exec signoz-telemetrystore-clickhouse-0-0 \
  clickhouse-client --query "SELECT version()"

sudo docker compose \
  -f deploy/foundry/pours/deployment/compose.yaml \
  up -d
```

100.204는 두 명령 모두 runtime override를 함께 지정한다.

## 전환 후 검증

```bash
curl -fsS http://127.0.0.1:8080/api/v1/health
sudo docker inspect signoz-signoz-0 --format '{{.State.Health.Status}}'
sudo docker inspect signoz-telemetrystore-clickhouse-0-0 --format '{{.State.Health.Status}}'
sudo docker inspect signoz-telemetrystore-migrator --format '{{.State.Status}} {{.State.ExitCode}}'
sudo docker exec signoz-telemetrystore-clickhouse-0-0 \
  clickhouse-client --query "SELECT count() FROM system.mutations WHERE NOT is_done"
sudo docker exec signoz-telemetrystore-clickhouse-0-0 \
  clickhouse-client --query "SELECT count(), sum(rows), sum(bytes_on_disk) FROM system.parts WHERE active"
sudo docker volume inspect signoz-clickhouse
df -hT /data
```

완료 기준:

- SigNoZ와 ClickHouse health가 `healthy`다.
- SigNoZ API가 `{"status":"ok"}`를 반환한다.
- ClickHouse mount가 `bind /data/sayit-clickhouse /var/lib/clickhouse`다.
- migrator 종료 코드가 `0`이다.
- 미완료 mutation이 `0`이다.
- 전환 전후 데이터 집계가 연속적이고 신규 데이터가 다시 증가한다.
- 이전 `signoz-clickhouse` 볼륨이 그대로 존재한다.

## 롤백

이전 `signoz-clickhouse` 볼륨은 전환 직전 시점의 데이터만 가진다. 새 bind mount에서 쓰기가 재개된 뒤 이전 볼륨을 그대로 재연결하면 전환 이후 데이터가 누락된다.

- 새 ClickHouse가 쓰기 전에 기동에 실패한 경우에만 보존한 롤백 Compose로 즉시 되돌릴 수 있다.
- 새 경로에서 쓰기가 시작된 뒤에는 임의로 이전 볼륨을 재연결하지 않는다.
- 이 경우 현재 서비스를 정지하고 신규 데이터를 어떻게 보존할지 결정한 뒤, 승인된 방향으로 동기화하거나 bind mount 구성을 복구한다.

100.203의 쓰기 전 롤백 기동 예시:

```bash
sudo docker compose \
  -f /app/signoz/deploy/foundry/pours/deployment/compose.yaml \
  down
sudo docker compose \
  --project-directory /app/signoz/deploy/foundry/pours/deployment \
  -f /app/signoz-runtime/compose.clickhouse-volume.rollback.yaml \
  up -d
```

100.204는 양쪽 명령에 runtime override를 함께 지정한다. 롤백할 때도 `-v`를 사용하지 않는다.

## 이전 볼륨 보존과 제거

`signoz-clickhouse` 볼륨 삭제는 이 전환 작업의 범위가 아니다. 보존 기간, 별도 백업, 복구 시험과 사용자 승인이 모두 확인된 별도 작업에서만 제거한다.

```bash
sudo docker volume inspect signoz-clickhouse
```

운영 중인 ClickHouse가 bind mount를 사용한다는 사실만으로 이전 볼륨을 자동 삭제하지 않는다.

## 복제 대기열의 유실 파트 반복 오류 정리

현장 점검·조치 스크립트와 실행 예제는 [field-tools/README.md](field-tools/README.md)에 있다.
점검용은 조회만 수행하며, 조치용은 기본 사전 확인·명시적 적용·백업·중단 후 재개를 지원한다.
다중 replica 또는 복구 검사가 필요한 비어 있지 않은 격리본에는 자동 적용하지 않는다.

2026-09-08의 204 처리 사례에 대한 재발 진단·작업 기준이다. 무조건 실행하는 초기화 절차가 아니다. 당시에는 정상 데이터가 남은 6개 파티션, replica 1개씩, readonly/session-expired `0`을 확인하고 사용자 승인으로 파티션을 재등록했다. 적용 대상과 전후 행 수는 [배포 메모](GOMDOBI_DEPLOY_NOTES.md)에 기록했다.

### 조회와 판정

승인된 서버에서 현재 대기열과 replica 상태를 먼저 조회한다. 오류 정리나 데이터 유실 수용 지시를 다른 파티션·서버의 삭제 승인으로 확대하지 않는다.

업그레이드 전후에는 `database`, `table`, `type`, `new_part_name`을 함께 대조한다. ClickHouse 재시작 후 재시도 횟수가 작아져도 같은 파트가 계속 실패할 수 있다. [2026년 12월 204 작업 기록](#2026-12-29-204-복제-오류-정리)에 실제 대조 결과를 남겼다.

```sql
SELECT database, table, type, create_time, new_part_name, num_tries,
       last_attempt_time, splitByChar('\n', last_exception)[1] AS error,
       num_postponed, postpone_reason
FROM system.replication_queue
ORDER BY database, table, create_time;

SELECT database, table, replica_name, is_leader, total_replicas, active_replicas,
       is_readonly, is_session_expired, queue_size, absolute_delay
FROM system.replicas
ORDER BY database, table;
```

대기열 컬럼의 의미는 [ClickHouse 공식 system.replication_queue 문서](https://clickhouse.com/docs/reference/system-tables/replication_queue)를 기준으로 한다.

- 대기열 건수는 작업 수를 뜻한다. 유실 행 수는 이 값으로 추산할 수 없다. 대상 파트 이름, 실제 partition ID, 엔진·키, 정상 active 파트와 기존 detached 항목을 대조한다. 다른 replica에 정상 사본이 있는지도 확인한다.
- 정상 병합 작업은 대기열에 일시적으로 나타날 수 있다. `SYSTEM STOP MERGES` 중에는 정상 병합 대기열도 남을 수 있으므로, 재개 전 전체 대기열이 반드시 `0`이어야 한다는 검증을 넣지 않는다.
- `GET_PART` 항목이나 ClickHouse Keeper·ZooKeeper 노드를 직접 삭제하지 않는다. 정상 파트와 범위가 겹치는 유실 파트 이름을 근거로 `DROP PART`·`DROP PARTITION`을 실행하지 않는다. Altinity의 [복제 문제 진단 문서](https://kb.altinity.com/altinity-kb-setup-and-maintenance/altinity-kb-check-replication-ddl-queue/)는 남은 파티션의 누락 파트 사례에 `DETACH/ATTACH`를 제시하며, fetch 대기열의 수동 삭제는 피하도록 안내한다.

### 승인된 파티션 재등록 시 확인할 사항

1. 대상 DB·테이블·partition ID와 영향 범위를 고정한다. `PARTITION ID 'all'`은 파티션이 없는 테이블의 전체 데이터 범위일 수 있다. 다중 replica 환경에서는 이 204 단일 replica 사례를 그대로 적용하지 않는다.
2. 수집기와 SigNoz를 정지하고 대상 테이블의 병합을 잠시 멈춘 뒤 진행 중인 쓰기·병합·mutation이 없는지 확인한다. ClickHouse와 해당 서버의 조정 서비스(현재 203·204는 ClickHouse Keeper)는 계속 실행한다.
3. `system.tables.data_paths`와 Docker mount를 확인한다. 기존 detached 항목과 새로 분리할 파트를 구분하고, 정상 데이터의 백업과 파트 목록을 검증한다. 다른 복제본이나 격리본에서 복구할 수 있는 범위가 있으면 재등록 전에 확인한다.
4. 파티션마다 `DETACH → ATTACH → 전후 비교 → CHECK TABLE`을 완료한 뒤 다음 대상으로 진행한다. `DETACH`는 데이터를 detached로 옮기며, `ATTACH`로 등록하기 전에는 조회 대상에서 빠진다. 이 명령은 replica에 전파되므로 영향 범위를 먼저 확인한다. [ClickHouse 공식 PARTITION 문서](https://clickhouse.com/docs/reference/statements/alter/partition)
5. merges를 정지한 동안 대상 파티션별 총 행 수와 데이터가 있는 파트의 `(rows, bytes_on_disk, hash_of_all_files)` 정렬 목록을 비교한다. 재등록 후 part 이름은 달라질 수 있으므로 이름만 비교하지 않는다. 204 사례의 hash 비교는 `rows > 0`인 파트를 대상으로 했고, 이 검증은 기존 유실 데이터가 복구됐다는 뜻이 아니다.
6. 모든 대상이 등록됐고 데이터 검증이 통과하면 merges와 원래 서비스를 재개한다. API·Collector health, 신규 Infrastructure 메트릭·트레이스, 복제 예외·지연, 관찰 구간의 반복 로그를 확인한다. 관찰 시각과 범위를 결과에 남긴다.

### 검사 출력과 중단 처리

204에서 사용한 무결성 검사 예시다. 다른 작업에서는 승인된 실제 테이블과 partition ID로 대상을 먼저 확정한다.

```sql
CHECK TABLE signoz_metrics.metadata PARTITION ID '20260818'
SETTINGS check_query_single_value_result = 1
FORMAT TSV;
```

`check_query_single_value_result=1`을 명시하면 단일 결과 `1`/`0`으로 판정할 수 있다. 값 `0`의 상세 모드는 파트별 `part_path`, `is_passed`, `message`를 반환하므로 출력 전체를 문자열 `1`과 비교하면 안 된다. 명령 종료 코드와 검사 결과를 각각 확인한다. [ClickHouse 공식 CHECK TABLE 문서](https://clickhouse.com/docs/reference/statements/check-table)

- 출력 형식과 오류 처리 분기는 서비스를 정지하기 전에 검증한다. 2026-09-08의 204 작업에서는 이 판정 버그로 스크립트가 중간 종료되어 정지 요청 17:45부터 서비스 재시작 19:58(KST)까지 이어졌다.
- 검증 실패 시 이미 완료된 대상과 아직 detached인 대상을 구분한다. 단순 출력 판정 버그를 데이터 손상으로 단정하거나, 완료된 `DETACH/ATTACH`를 처음부터 재실행하지 않는다.
- 데이터 미등록·불일치 상태에서는 서비스를 무조건 시작하지 않는다. 반대로 모든 데이터의 정상 등록·검증이 확인됐으면 출력 형식 교정 때문에 정지 상태로 방치하지 않고 merges·서비스를 재개한다. 중단 시 현재 데이터 상태와 서비스 상태를 즉시 보고한다.

### 유실 데이터와 보관본 처리 범위

2026-09-08에 처리한 204의 과거 유실 데이터는 복구하지 않았다. 2026-09-09 사용자 지시로 당시 보관본 `/data/signoz-replication-cleanup-204-20260908.ktQtKNHk` 107MB를 영구 삭제했다. 이 결정은 9월 건에만 적용된다.

보관본 삭제 지시를 받으면 실제 경로, symlink·하위 mount 여부, 현재 서비스가 쓰는 경로와의 분리를 확인하고 지정된 보관본만 삭제한다. 삭제 후 경로 부재와 서비스 상태를 확인한다. 승인된 삭제가 끝난 보관본을 계속 보관 중이라고 문서에 남기지 않는다.

## 2026-12-29 204 복제 오류 정리

**결과** — 204의 `NO_REPLICA_HAS_PART` 반복 오류가 9건에서 0건으로 줄었다. 기존 정상 데이터 5,331,509행을 보존했다. 203은 대기열과 오류가 모두 0건이어서 조회만 했다. 아래 값은 이번 작업 당시 기록이며 다른 서버에서 그대로 실행할 대상 목록으로 사용하지 않는다.

### 원인 판정과 작업 범위

204의 `GET_PART` 9건은 12월 1일과 4일에 생성됐고 [12월 28일 순차 업그레이드](GOMDOBI_DEPLOY_NOTES.md#2026-12-28-docker-순차-업그레이드) 전 기록과 모두 일치했다. 대상 6개 테이블은 각각 활성 리더 복제본이 1개였다. 해당 파트 또는 그 범위를 포함하는 완전한 파트를 가져올 다른 복제본이 없었다. 최초 손상 원인은 미확인이다.

- 실패한 파트와 이름이 일치하는 `broken-on-start` 항목 9개는 모두 0바이트였다. 확인한 `ignored` 사본의 행 수는 0이었다. 데이터가 들어 있는 `covered-by-broken` 항목은 각각 정상 활성 파트가 같은 블록 범위를 포함했다.
- 204의 SigNoz와 ingester를 정지하고 해당 6개 테이블의 병합을 멈췄다. 진행 중인 쓰기·병합·mutation이 없는 상태에서 대상 7개 파티션을 [ClickHouse FREEZE PARTITION](https://clickhouse.com/docs/reference/statements/alter/partition#freeze-partition)으로 보관했다. 활성 파트 64개의 이름과 백업의 파트 이름, 총 행 수를 대조했다.
- 파티션별로 `DETACH PARTITION ID`와 `ATTACH PARTITION ID`를 실행했다. 각 파티션의 전후 데이터와 `CHECK TABLE` 결과를 확인한 뒤 다음으로 넘어갔다. `top_level_operations`의 `all`은 해당 테이블 전체 범위였다. Keeper 노드와 대기열 항목을 직접 삭제하지 않았다.

### 병합을 다시 시작하기 전 검증

| 테이블 | 파티션 ID | 실패한 요청 | 전후 동일한 행 수 | 데이터가 있는 파트 |
| --- | --- | ---: | ---: | ---: |
| `signoz_metrics.metadata` | `20261201` | 1 | 7,881 | 5 |
| `signoz_metrics.samples_v4` | `20261201` | 1 | 3,984,473 | 8 |
| `signoz_metrics.samples_v4_agg_30m` | `20261201` | 1 | 74,817 | 3 |
| `signoz_metrics.samples_v4_agg_5m` | `20261201` | 2 | 410,952 | 6 |
| `signoz_metrics.samples_v4_agg_5m` | `20261204` | 1 | 853,133 | 8 |
| `signoz_traces.tag_attributes_v2` | `20261201` | 1 | 188 | 4 |
| `signoz_traces.top_level_operations` | `all` | 2 | 65 | 17 |
| **합계** | **7개** | **9** | **5,331,509** | **51** |

7개 파티션 모두 작업 전후 `CHECK TABLE` 결과가 `1`이었다. 행 수가 양수인 파트 51개의 `rows`, `bytes_on_disk`, `hash_of_all_files`가 일치했다. 이 합계는 정상 데이터 보존을 검증한 시점의 물리 행 수다. 병합이나 TTL 처리 이후에는 달라질 수 있다. 과거 유실된 행 수와 수집 중단 중 누락량은 미확인이다.

기존 격리 항목의 이름과 크기는 유지됐다. 재등록 이후 `detached`에 남은 접두사 없는 파트 10개의 `count.txt`를 확인한 결과 총 0행이었다. 병합 정지 중 대기한 `MERGE_PARTS` 8건은 예외가 없었고 병합 재개 후 처리됐다.

### 서비스 재개와 보관본

- 09:17:57(KST) 정지 요청 후 09:18:53에 SigNoz와 ingester를 기동했다. 09:19:09에 수집기가 준비됐다. ClickHouse·Keeper·SAYIS Dashboard API의 컨테이너와 시작 시각은 유지됐다.
- 09:20:13까지 확인한 결과 복제 테이블 67개에서 읽기 전용·세션 만료·복제 대기·반복 오류는 모두 0건, 최대 지연은 0초였다. 재기동 뒤 CPU 160건, 메모리 120건, 네트워크 120건과 트레이스 15건을 확인했다. 이 수치는 해당 관찰 구간의 표본이다.
- 204의 로컬 파티션 스냅샷은 `/data/sayit-clickhouse/shadow/ch20420261229091734`에 있다. 같은 디스크에 저장한 하드 링크이므로 디스크 장애 시 독립 복구본으로 사용할 수 없다.
- 204의 전후 비교 기록은 `/data/signoz-replication-cleanup-204-20261229-T3AA0e86`에 보관했다. `before.queue`, `tables.before`, `before.data`와 `after.data`, `before.counts`와 `after.counts`, 각 파티션 검사 결과를 포함한다.
