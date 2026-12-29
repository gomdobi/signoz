# 현장 ClickHouse 복제 점검·조치

`NO_REPLICA_HAS_PART`가 반복되는 **단일 replica / 날짜 파티션**의 운영 도구입니다.
CPU 조회 최적화, 설치·업그레이드, 전체 DB 초기화 도구가 아닙니다.

## 파일과 실행 환경

| 파일 | 역할 |
| --- | --- |
| `check_clickhouse_replication.py` | SELECT·Docker 조회만 수행. 점검 JSON 생성 |
| `repair_clickhouse_replication.py` | 기본 사전 확인. `--apply`일 때 백업·재등록·검증 |

두 Python 파일을 **같은 폴더에 함께** 복사합니다. 조치용이 점검용의 공통 함수를 사용합니다.
현장 Linux Docker 호스트에서 실행하며 Python **3.8 이상**, Docker CLI, `nsenter`(util-linux),
root 권한과 백업 공간이 필요합니다. pip 설치·인터넷 다운로드·SSH 자동 접속은 없습니다.
`/etc/machine-id`, Docker Engine ID, ClickHouse 컨테이너·이미지·스키마를 점검 결과와 대조합니다.
원격 Docker context 또는 Mac에서의 조치는 지원하지 않습니다.

현재 명령/시스템 테이블은 ClickHouse **25.12.5**에서 확인했습니다. 다른 버전은 사전 확인 결과부터
검토해야 합니다. 조치가 허용하는 중단 대상 이미지의 저장소 마지막 이름은 `signoz`,
`signoz-otel-collector`입니다. 사설 레지스트리 미러도 같은 이미지 이름이면 지원합니다.
필요한 컨테이너명·health URL은 현장 구성에 맞게 지정합니다. 인증값은 명령행에 넣지 않습니다.
ClickHouse client는 해당 컨테이너에 이미 설정된 인증을 사용합니다.

## 1. 현장 대상 확인과 점검

아래 예제의 `FIELD_HOST`, `REPORT`, `WORK`, `HTTPS_URL`, `CA_CERT`를 실제 현장 값으로 바꿉니다.
`dev-signoz-ex`, `20261113`, 개발망 주소를 현장 기본값으로 사용하지 않습니다.

```bash
hostname
sudo docker ps --format 'table {{.Names}}\t{{.Image}}\t{{.Status}}'

FIELD_HOST='실제-현장-호스트명'
REPORT=/var/tmp/ch-replication-check.json
WORK=/data/ch-replication-repair-작업고유번호

sudo python3 check_clickhouse_replication.py \
  --container signoz-telemetrystore-clickhouse-0-0 \
  --observe-seconds 60 \
  --output "$REPORT"
```

점검 JSON은 새 파일에만 기록하며 기존 파일을 덮어쓰지 않습니다.
점검 자체는 DB·컨테이너 상태를 바꾸지 않으며, 지정한 보고서 파일만 생성합니다.
`CHECK TABLE`은 누락 체크섬을 다시 기록할 수 있어 점검용 스크립트에서는 실행하지 않습니다.

점검 종료 코드:

| 코드 | 의미 |
| --- | --- |
| `0` | 현재 복제 오류·readonly·세션 만료가 검출되지 않음. 전체 애플리케이션 정상 판정은 아님 |
| `2` | 반복 오류/수동 확인 대상 발견. 보고서는 정상 생성됨 |
| `1` | 조회·권한·명령 실행 실패 |

`2`가 나왔다고 보고서 생성 실패로 처리하지 않습니다. 정상 `MERGE_PARTS` 대기 작업만 있는 경우에는
이를 `NO_REPLICA_HAS_PART` 복구 대상으로 잡지 않습니다.

## 2. 조치 전 사전 확인

```bash
sudo python3 repair_clickhouse_replication.py \
  --report "$REPORT" \
  --expect-host "$FIELD_HOST" \
  --all-reported-targets
```

`--apply`가 없으면 서버 상태·서비스를 변경하지 않습니다. JSON의 모든 후보 대신 하나를 선택하려면
`--all-reported-targets`를 빼고 `--target 'DB.TABLE:YYYYMMDD'`를 지정합니다. `--target`은 반복 지정할 수 있습니다.

자동 조치 거부 조건:

- 점검과 현재 호스트·Docker·ClickHouse 컨테이너·버전·테이블 정의가 다름
- 단일 활성 leader replica가 아니거나 readonly/세션 만료 상태
- 점검 이후 실패 파트가 바뀌었거나 날짜 파티션이 아닌 경우(`all` 등)
- 실패한 격리본에 실제 데이터가 남아 있거나, 정상 파트가 덮지 않는 비어 있지 않은 격리본 발견
- 정상 active 데이터 없음, 파일 경로/심볼릭 링크 불일치, 백업 공간 부족
- SigNoZ·Collector가 아닌 컨테이너를 중단 대상으로 지정

자동 조치가 거부되면 다른 replica·백업·격리본에서 복구할 수 있는지 별도 확인합니다.
거부 조건을 우회하기 위해 JSON을 편집하거나 데이터 파일을 먼저 지우지 않습니다.

## 3. 실제 적용

정상 데이터와 복구 불가능한 데이터의 구분을 확인하고 현장 수집·조회 중단 승인을 받은 뒤 실행합니다.
`--accept-unrecoverable-loss`는 **선택 대상의 복구 불가능한 범위**에 한정된 수용 옵션입니다.
누락 행 수를 이 스크립트가 계산하거나 과거 데이터를 복구했다고 보장하지 않습니다.

다른 작업에서 대상 테이블에 `SYSTEM STOP MERGES`를 설정해 놓지 않았는지 먼저 확인합니다.
ClickHouse 25.12에서는 이 수동 정지 이력을 확실히 조회할 수 없어 `--confirm-merges-running`으로
운영자가 확인하게 했습니다. 별도 작업의 정지 설정을 풀기 위한 옵션이 아닙니다.

```bash
HTTPS_URL='https://실제-현장-도메인/healthz'
CA_CERT='/실제/현장-루트-CA.crt'

sudo python3 repair_clickhouse_replication.py \
  --report "$REPORT" \
  --expect-host "$FIELD_HOST" \
  --all-reported-targets \
  --work-dir "$WORK" \
  --apply \
  --accept-unrecoverable-loss \
  --confirm-merges-running \
  --https-url "$HTTPS_URL" \
  --ca-cert "$CA_CERT"
```

`WORK`는 기존에 없는 새 디렉토리이며 ClickHouse 데이터 마운트 **밖**이어야 합니다.
기존 디렉토리를 덮어쓰지 않습니다. 위 설정은 임시 셸 변수이며 시스템 설정을 영구 변경하지 않습니다.
실제 CA를 명시하며 인증서 검증 우회는 없습니다. `--https-url`을 생략하면 결과에 HTTPS 미점검으로 기록합니다.

필요하면 `--signoz`, `--ingester`, `--health-url`로 현장 이름·SigNoZ health 주소를 지정합니다.
기본값은 `signoz-signoz-0`, `signoz-ingester-1`, `http://127.0.0.1:8080/api/v1/health`입니다.

실행 순서:

1. 동일 ClickHouse에 대한 다른 조치 실행을 잠금으로 차단합니다.
2. 기존 SigNoZ·Collector만 정지합니다. ClickHouse·Keeper는 정지하지 않습니다.
3. 대상 테이블 병합을 멈추고 기존 쓰기·병합·분산 전송 종료를 기다립니다.
4. 정상 파트를 별도 복사하고 SHA-256으로 원본과 대조합니다. 기존 격리본도 백업·분리합니다.
5. 파티션별로 `DETACH → ATTACH → 행 수/체크섬 대조 → CHECK TABLE`을 진행합니다.
6. 다른 날짜 파티션의 데이터 체크섬도 대조합니다.
7. 실패 파트 이름과 정확히 일치하며 모든 파일이 0바이트인 격리 사본만 삭제합니다.
8. 병합과 원래 컨테이너를 재개합니다. 이미지·컨테이너를 재생성하지 않습니다.
9. 기본 60초간 재발·전송 실패 증가를 관찰하고, 신규 메트릭 적재와 선택한 HTTPS를 검증합니다.

`DROP PARTITION`, `DROP TABLE`, Keeper/ZooKeeper 노드 직접 삭제, 전역 설정 변경을 사용하지 않습니다.
정상 데이터 백업과 작업 로그는 보존하며 자동 삭제하지 않습니다.
수집 정지 중 실제 미수집량과 이미 사라진 과거 데이터의 양은 미확인으로 취급합니다.

## 4. 결과와 중단 후 재개

| 파일 | 내용 |
| --- | --- |
| `WORK/state.json` | 진행 단계·원본 파트·중단 서비스·중간 오류 |
| `WORK/events.log` | 수행 SQL과 단계 기록 |
| `WORK/backup/` | 정상 데이터 복사본과 기존 격리본 |
| `WORK/result.json` | 완료 여부·보존 행 수·복제 상태·신규 적재·HTTPS 검증 여부 |

완료 코드 `0`은 선택한 복제 조치와 정의된 검증이 통과했다는 뜻입니다. HTTPS를 요청하지 않았거나
관찰 중 트레이스가 없었던 항목은 결과의 실제 값으로 구분합니다. 새 메트릭이 없으면 완료 처리하지 않고
`verification_pending`으로 남깁니다. 실제 유입이 없는 현장은 수집 경로를 확인해야 합니다.

조치 코드 `1`이면 자동으로 처음부터 다시 실행하지 않습니다. 먼저 `state.json`의 파티션 단계,
실제 `docker ps -a`, `system.parts`·`system.detached_parts`를 확인합니다.
데이터가 미등록이거나 불일치하면 서비스를 강제로 시작하지 않습니다.
백업 부족 등 재개 원인을 해결한 후 **동일한 WORK**에서 이어갑니다.

```bash
sudo python3 repair_clickhouse_replication.py \
  --resume "$WORK" \
  --expect-host "$FIELD_HOST" \
  --apply \
  --accept-unrecoverable-loss \
  --confirm-merges-running
```

재개는 최초 지정한 컨테이너와 HTTPS·CA 값을 작업 기록에서 사용합니다. 완료된 파티션은 다시
재등록하지 않습니다. 명령 응답이 끊겼어도 현재 active 상태를 확인한 뒤 이어가며, 검증 불일치를
무시하고 진행하지 않습니다. 데이터 작업은 완료됐지만 health 검증만 실패했다면 서비스를 재정지하지 않고 검증만 재개합니다.

## 검증 범위

2026-11-17 실제 204 작업은 별도 운영 명령으로 수행했고, 정상 데이터 13,649,841행과 체크섬 보존,
복제 오류 8건 해소, 신규 메트릭·트레이스, CA를 명시한 HTTPS를 확인했습니다.
이 범용 스크립트 자체의 조치 테스트는 모의 Docker/ClickHouse와 임시 파일을 사용합니다.
이미 복구된 운영 서버에 파티션 조치를 반복해 시험하지 않습니다.

```bash
python3 -m unittest discover -s tests -v
```

관련 기준: [저장소 운영 런북](../CLICKHOUSE_DATA_STORAGE_RUNBOOK.md#복제-대기열의-유실-파트-반복-오류-정리),
[ClickHouse 파티션 조작](https://clickhouse.com/docs/reference/statements/alter/partition),
[CHECK TABLE](https://clickhouse.com/docs/reference/statements/check-table).
