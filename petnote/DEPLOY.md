# 펫노트 A안 배포

## 현재 구성

공개 서비스는 [펫노트](https://petnote.duckdns.org/)다. **Vercel에서 Django를 실행하고 Supabase PostgreSQL에 기록을 저장한다.** Django가 HTML과 같은 원본의 요청 처리를 함께 제공하므로 별도 React 앱, 프론트용 API 주소, CORS 허용 목록은 필요하지 않다. 로컬 Docker는 다른 PC에서도 실행·검사하기 위한 별도 경로로 유지한다.

```mermaid
flowchart TD
    Browser["브라우저"] -->|"HTTPS 443"| Vercel["Vercel · Django"]
    GitHub["GitHub · CI"] -->|"검사 후 단계 배포"| Vercel
    Scheduler["외부 예약 실행"] -->|"인증된 HTTPS POST"| Vercel
    Vercel -->|"TLS · Transaction pooler 6543"| Database["Supabase · PostgreSQL"]
```

애플리케이션 코드와 정적 파일은 배포할 때 교체된다. 기록·권한·세션·루틴·자동 기록 상태는 PostgreSQL에 저장하며 Vercel의 로컬 파일에 보존하지 않는다. 현재 파일 업로드 기능은 없으므로 업로드용 Storage 버킷은 만들지 않는다. 추가한다면 파일은 외부 저장소에 보관하고 DB에는 참조만 저장해야 한다.

현재 함수 실행 지역은 Vercel `bom1`, DB는 Supabase `ap-south-1`이다. 두 지역을 맞춰 사용하며 예시 지역을 따르기 위해 운영 DB를 이전하지 않는다. 예약 실행은 Supabase의 `pg_cron`이 분 단위로 확인하고, 활성 자동 기록 규칙이 있을 때 `pg_net`이 Vault에 보관한 전용 비밀값으로 앱에 요청하는 구조다.

이전 배포의 기준 상태는 [12월 1일 점검](docs/history/deployment-review.md), 실제 백업 복원과 권한 정비 결과는 [12월 2일 운영 검수](docs/history/operations-review.md)에 있다.

## 실행 전 준비

- Python 3.13, Node.js, 기존 Vercel CLI 로그인과 프로젝트 권한이 필요하다. 설치는 [개발 환경](docs/development.md#python-개발-환경)을 따른다.
- 기존 Vercel 프로젝트와 팀의 이름은 `petnote`다. 공식 실행기는 앱 소스만 묶어 보내므로 프로젝트의 **Root Directory는 비워 둔다**. 저장소 전체를 루트로 지정해 블로그를 배포하지 않는다.
- Supabase의 사용 지역과 Vercel `vercel.json`의 실행 지역을 함께 확인한다. 지역 변경은 DB를 옮기는 작업과 다르며 임의로 새 프로젝트를 만들지 않는다.
- `.env.example`은 변수 이름과 로컬 기본값의 예시다. 운영값을 채운 `.env`, 환경 파일, DB 덤프, 인증 파일은 Git과 배포 패키지에 넣지 않는다.

### 환경 변수

운영값은 Vercel 프로젝트의 **Production** 환경에 등록한다. Preview를 사용할 때는 별도 시험 DB와 시험용 설정을 사용한다. Production의 DB 연결값과 사용자 자료를 Preview에 복사하지 않는다.

| 이름 | 운영 설정과 역할 |
|---|---|
| `DATABASE_URL` | 앱 전용 계정의 PostgreSQL 연결 URL. Transaction pooler, 포트 6543, TLS 사용. 비밀번호의 특수문자는 URL 인코딩한다. |
| `DJANGO_SECRET_KEY` | 서로 다른 문자가 포함된 50자 이상의 무작위 값. 기존 서비스 값을 보존한다. |
| `APP_ORIGIN` | 공개 HTTPS 원본 주소. 현재 `https://petnote.duckdns.org`. 경로·쿼리를 붙이지 않는다. |
| `DJANGO_ALLOWED_HOSTS` | 공개 주소의 호스트 이름. 현재 `petnote.duckdns.org`. |
| `GOOGLE_CLIENT_ID`, `GOOGLE_CLIENT_SECRET` | Google 웹 클라이언트 설정. 실제 값은 관리 화면에만 보관한다. |
| `GOOGLE_REDIRECT_URI` | 생략하면 `APP_ORIGIN` 뒤에 `/auth/google/callback/`을 붙인다. 따로 설정했다면 Google 콘솔의 승인 주소와 정확히 일치해야 한다. |
| `AUTOMATIC_RECORD_CRON_SECRET` | 외부 예약 실행 전용 무작위 값. 최소 32자. 사용자 로그인 비밀번호와 공유하지 않는다. |

`VERCEL=1`은 Vercel이 제공한다. 앱은 이 환경에서 DEBUG를 끄고 PostgreSQL·HTTPS·운영 비밀키를 요구하며 시연 로그인을 거부한다. 로컬 `.env`에 `VERCEL=1`을 넣지 않는다. `CARE_DEMO_MODE`, `CARE_PUBLIC_DEMO`, `POSTGRES_HOST`, `CARE_DATA_DIR`는 이 운영 경로에 추가하지 않는다.

앱 계정은 필요한 앱 테이블만 다뤄야 한다. DB 관리자 계정은 초기 설치·변경·백업에만 사용하고 웹 요청용 연결값과 분리한다. Supabase Data API의 `anon`, `authenticated` 역할에는 앱 기록 접근을 허용하지 않는다. Django가 권한을 검사하며 Data API를 통해 같은 테이블에 우회 접근하지 않는다.

## 로컬 재현과 검사

저장소의 `petnote` 폴더에서 실행한다.

```sh
docker compose up --build -d --wait
docker compose ps
```

`http://127.0.0.1:8096/`에서 별도 강아지·고양이 시연 또는 빈 계정으로 입력·목록·수정·통계를 확인할 수 있다. 이 PostgreSQL은 Supabase 운영 DB와 연결되지 않는다. 종료는 `docker compose down`이며 볼륨은 보존한다.

Python 검사 환경을 준비한 후에는 다음을 실행한다.

```powershell
.\.venv\Scripts\python.exe scripts/check.py --browser --browsers chromium firefox
```

GitHub의 `PetNote CI`는 main push와 PR에서 기록·권한·통계, Chromium·Firefox, PostgreSQL Compose 실행·재시작·백업 복원, 전체 Git 이력의 민감정보와 잠금 의존성을 검사한다. 상세 실행 범위와 결과 위치는 [자동 검사와 CI](docs/testing.md)를 따른다.

### 자동 CD와 PR Preview

자동 배포는 CI에 통과한 정확한 커밋을 대상으로 한다. main은 운영 후보를 검사한 뒤 공개 전환하고, 저장소 내부 PR은 별도 Preview 프로젝트에 배포한다. 외부 fork PR에는 배포 비밀값을 제공하지 않는다.

GitHub 설정은 다음과 같이 나눈다.

| 설정 위치 | 이름 | 역할 |
|---|---|---|
| Environment `petnote-production` | Secret `VERCEL_TOKEN` | 운영 프로젝트로 제한한 배포 자격 |
| Environment `petnote-preview` | Secret `VERCEL_TOKEN` | 시험 프로젝트로 제한한 별도 배포 자격 |
| 각 Environment | Variables `VERCEL_PROJECT_ID`, `VERCEL_SCOPE`, `PETNOTE_ORIGIN` | 해당 프로젝트·팀 ID(`team_…`)·주소. CI의 `VERCEL_SCOPE`에는 팀 이름 대신 기존 팀 ID를 넣는다 |
| Repository | Variable `PETNOTE_PRODUCTION_PROJECT_ID` | Preview가 운영 프로젝트를 사용하지 못하도록 비교할 운영 식별자 |
| Repository | Variable `PETNOTE_CD_ENABLED` | 운영 배포 자격과 검증을 완료한 뒤 `true`로 운영 CD 활성화 |
| Repository | Variable `PETNOTE_PREVIEW_CD_ENABLED` | Preview 준비가 끝난 뒤 `true`로 PR Preview 활성화 |
| Environment `petnote-preview` | Variable `PETNOTE_PREVIEW_DATABASE_ISOLATED` | 운영과 별도인 시험 DB를 실제 확인한 뒤에만 `true`로 설정 |

Preview에는 운영과 다른 프로젝트·DB·비밀키·시험용 설정을 사용한다. 실제 사용자 DB와 운영 예약 서비스를 Preview에 연결하지 않는다. Preview 배포는 공개 전환할 수 없으며 운영 프로젝트 식별자를 대조한다. Vercel 신규 프로젝트의 첫 배포는 Production이 될 수 있으므로, 별도 시험 프로젝트에 합성 자료만 사용하는 초기 배포와 기준 대상을 먼저 준비한다. 실행기는 기준 배포가 없는 새 프로젝트의 PR Preview를 거부한다.

**현재 운영 CD와 PR Preview의 자동 전송은 비활성 상태다.** 각 환경의 배포 자격과 연결을 확인한 뒤 개별 활성화하며, Preview는 분리된 시험 DB 검증까지 마쳐야 한다. CI 통과는 운영 배포나 Preview 생성 완료를 뜻하지 않는다. 그동안 아래 CLI로 검사한 후보를 단계 배포한다.

## 빌드와 공개 전환

PowerShell 명령이며 macOS·Linux에서는 `.venv/bin/python`과 `npx`를 사용한다.

```powershell
npx.cmd --yes vercel@67.0.0 login
.\.venv\Scripts\python.exe deploy/vercel/deploy.py --package-only
.\.venv\Scripts\python.exe deploy/vercel/deploy.py
```

로그인은 공식 CLI에서 한 번 연결하는 절차다. `--package-only`는 로컬 소스 묶음만 만든다. 다음 명령은 기존 프로젝트·도메인·중지 여부를 확인하고 `--prod --skip-domain`으로 운영 환경의 후보를 만든다. 아직 공개 주소는 옮기지 않는다. 후보에서는 DB 상태, 첫 화면, 보안 헤더와 정적 파일 해시를 확인한다. 배포 보호는 해제하지 않고 로그인한 CLI로 후보에 접근한다.

`requirements.lock`이 의존성의 원본이다. 패키지를 만들 때 중첩 요구 파일 해석을 피하도록 그 내용을 전송용 `requirements.txt`에 넣는다. 배포 패키지에는 앱 코드·화면·정적 파일·필수 런타임 자료만 포함하며 테스트, 로컬 DB, 백업, 블로그, 수업 자료는 포함하지 않는다.

검사한 새 후보를 만들고 공개 전환까지 수행하려면:

```powershell
.\.venv\Scripts\python.exe deploy/vercel/deploy.py --promote
```

이미 준비한 후보가 있다면 새 배포를 반복하지 않는다. `tmp/deploy/vercel/<릴리스>/release.json`의 `staged_deployment`를 확인하고 그 릴리스의 `source/` 폴더에서 `vercel promote <후보 URL> --scope petnote --yes`로 같은 후보를 전환한다. 공개 전환 후 원래 URL의 응답과 현재 운영 배포 ID를 대조한다.

각 `release.json`에는 소스 해시·Git 커밋·이전 및 새 배포·검사 결과·복구 명령이 남는다. 실패나 시간 초과가 나면 이 기록과 실제 배포 상태를 먼저 확인한다. 민감값을 가린 빌드 진단은 해당 릴리스의 `logs/`에 보관한다.

## DB 설치·변경·백업

웹 요청에는 Transaction pooler를 사용한다. 앱은 prepared statement와 서버 측 커서를 끄고, 한 프로세스에서 최대 4개의 연결을 재사용한다. 관리 작업은 Supabase가 제공하는 Session pooler 또는 직접 연결을 사용하며, 웹 요청용 URL의 포트만 임의로 바꿔 연결값을 만들지 않는다.

**빌드 중에는 DB를 초기화하거나 마이그레이션하지 않는다.** `deploy/vercel/build.py`는 운영 설정, 미적용 마이그레이션, Data API 보호와 앱 DB 계정의 최소 권한을 읽기 전용으로 검사한다. 새 설치와 스키마 변경은 별도 관리 환경에서 현재 백업과 변경 계획을 확인하고 적용한 뒤 다시 배포한다. 기준 자료와 스키마를 넣는 작업도 빌드 재시도에 묶지 않는다.

백업에는 DB 스키마와 기록이 포함되어야 한다. 환경 변수·OAuth 설정은 DB 덤프에 포함되지 않으므로 별도의 접근 제한된 위치에 보관한다. Supabase 요금제의 백업 제공 여부와 보존 기간을 실제 대시보드에서 확인하며 무료 DB에 자동 백업이 있다고 가정하지 않는다.

관리용 `inspect`의 `data_api_public_table_grants`는 두 기본 API 역할이 `public` 테이블에 가진 TRUNCATE·REFERENCES·TRIGGER 권한의 수를 보여 준다. 행 수준 보안 검사와 함께 읽는다. 권한을 변경할 때에는 대상 테이블, 권한을 부여한 역할, 기본 권한, 백업과 복구 경로를 먼저 확인한다.

빌드의 `check_data_api_protection`은 Django 관리 테이블에 두 API 역할의 유효 관리 권한이 있는지도 확인한다. 역할 상속, PUBLIC 권한, 열에 부여된 REFERENCES도 검사한다. 검출되면 먼저 권한의 출처를 확인한다.

테이블 소유자가 직접 부여한 관리 권한은 `python deploy/supabase.py plan-data-api-grants --output backups/acl-review`로 검토할 수 있다. 새 비공개 디렉터리에 회수용 `reduce.sql`과 원복용 `restore-grants.sql`을 생성한다. 읽기 전용 연결을 사용했다면 `--executor-role`로 실제 적용할 소유자를 지정한다. 두 SQL을 격리 복원본에서 순서대로 검증하고, 권한 원본과 운영 접근 점검 결과를 함께 보관한다.

복원 검사는 운영 DB에 덮어쓰지 않고 별도 PostgreSQL에서 수행한다. 테이블 행 수·관계·로그인·기록 저장과 조회·다섯 통계·자동 회차를 확인한다. 실패한 마이그레이션이나 배포를 다시 실행하기 전에 DB와 앱의 현재 상태를 확인한다. 앱 롤백으로 DB 스키마가 되돌아간다고 가정하지 않는다.

### Supabase 관리 도구

관리 프로세스의 환경에 `PETNOTE_MAINTENANCE_DATABASE_URL`을 안전하게 주입한다. 이 값은 Supabase의 관리용 Session pooler 또는 직접 연결이며 Vercel 웹 요청 환경에 넣지 않는다. 명령행 인수·로그·문서에 비밀번호를 적지 않는다.

```powershell
.\.venv\Scripts\python.exe deploy/supabase.py inspect
New-Item -ItemType Directory -Force backups | Out-Null
.\.venv\Scripts\python.exe deploy/supabase.py backup --output backups/supabase-before-change.dump
.\.venv\Scripts\python.exe deploy/supabase.py verify-backup --backup backups/supabase-before-change.dump
.\.venv\Scripts\python.exe deploy/supabase.py migrate --backup backups/supabase-before-change.dump --confirm-maintenance
```

`inspect`는 DB 메타데이터를 읽기만 한다. `backup`은 새 파일에만 쓰므로 이미 같은 파일이 있으면 날짜 등을 붙여 새 이름을 사용한다. dump와 검증 JSON을 함께 보관하며 다른 사람이 읽지 못하도록 보호한다. 앱의 `public` 스키마를 백업하며 관리형 서비스의 Auth·Storage·Vault·예약 설정까지 백업하는 것은 아니다. 소유자와 ACL은 덤프에서 제외한다. RLS 정책을 복원하기 위해 검증 컨테이너 안에만 필요한 NOLOGIN 역할을 만들며, 실제 앱 역할의 접근권한은 별도로 구성한다.

`verify-backup`은 로컬 Docker에 새 PostgreSQL 컨테이너와 임의 자격을 직접 만들고 loopback 포트에서 복원한다. 테이블 행·스키마·관계·RLS 정책의 지문을 대조하며 임의의 DB 연결값을 복원 대상으로 받지 않는다. 종료할 때 소유 표식을 확인한 뒤 자신이 만든 컨테이너·볼륨·임시 DB만 삭제한다. 성공한 검증 정보는 백업 옆 `.verified.json`에 남는다. 이 검증을 로그인·자동 기록 전달 등 전체 앱 실행 검사로 대신하지 않는다.

`migrate`는 현재 원본에 맞는 24시간 이내 백업과 성공한 별도 복원 검증이 있어야 실행된다. 행·스키마·RLS 정책이나 마이그레이션 상태가 백업 이후 달라졌거나 대상이 맞지 않으면 중단한다. 최종 대조와 변경은 같은 트랜잭션의 테이블 잠금 안에서 수행한다. 앞으로 적용할 마이그레이션과 새 테이블의 Data API 보호를 함께 검사하며 기존 마이그레이션을 자동으로 되돌리지 않는다. 새 설치에 필요한 기준 자료도 같은 트랜잭션에서 등록한다. 변경 전에는 사용자 쓰기와 예약 작업을 중단하고 현재 백업을 만든다. 유지보수 승인은 이 명령의 명시적 옵션이며 일반 빌드에서 호출하지 않는다.

`configure-runtime-role`은 같은 백업·복원·유지보수 조건 아래 앱 전용 역할을 만든다. 새 무작위 비밀번호를 `PETNOTE_RUNTIME_PASSWORD` 환경에 주입한 뒤 실행한다.

```powershell
.\.venv\Scripts\python.exe deploy/supabase.py configure-runtime-role --backup backups/supabase-before-change.dump --confirm-maintenance
```

새 역할은 로그인과 앱 테이블의 조회·입력·수정·삭제, 필요한 시퀀스 접근만 갖는다. 테이블 소유권·관리 권한·역할 상속은 주지 않으며, RLS는 유지한 채 해당 역할에만 적용되는 정책을 만든다. Supabase pooler의 사용자 이름은 새 역할과 원래 프로젝트 식별자를 함께 사용한다. 기존 관리 계정은 변경하지 않는다. 새 연결값으로 비공개 후보의 로그인·저장·통계·자동 기록을 확인한 뒤 웹 요청용 `DATABASE_URL`을 전환한다. 이후 마이그레이션은 이 도구가 관리하는 앱 역할의 새 테이블 접근도 함께 갱신한다.

DB 클라이언트는 원본 서버 버전과 호환되는 `pg_dump`·`pg_restore`를 사용한다. 설치된 클라이언트가 없으면 준비된 해당 PostgreSQL Docker 이미지가 필요하며 도구가 임의로 새 이미지를 내려받지는 않는다. Docker용 `deploy/backup/backup-postgres.sh`와 `verify-backup.sh`는 기존 Docker 서버 경로에 계속 사용한다.

## 반복 자동 기록

Vercel 함수가 종료된 뒤 백그라운드 스레드가 계속 실행된다고 가정하지 않는다. 외부 예약 서비스가 다음 요청을 보내야 한다.

| 항목 | 값 |
|---|---|
| 주소 | `https://petnote.duckdns.org/internal/automatic-records/` |
| 메서드 | `POST` |
| 인증 | `Authorization: Bearer <전용 비밀값>` |
| 본문 | 없음 |
| 실행 범위 | 사용자가 자동 기록을 켠 루틴만 처리 |
| 결과 | 정상 200, 인증 불일치 403, 설정 부족 또는 재시도 필요 503 |

현재 Supabase 작업은 매분 활성 상태로 실행된다. 활성 자동 기록 규칙이 없으면 HTTP 요청을 보내지 않으므로 `pg_cron` 실행 성공만으로 앱 전달을 판정하지 않는다. 최근 작업 결과와 `pg_net` 응답, 앱의 실제 회차 처리를 각각 확인한다. Vault의 값이나 요청 Authorization은 조회 결과·로그에 출력하지 않는다.

한 번의 요청은 40초 예산으로 처리하며 오래 확인하지 않은 루틴부터 진행한다. 예약 서비스의 제한 시간은 이보다 길게 잡는다. 실행 간격은 서비스의 무료 한도와 사용자가 기대하는 기록 지연을 함께 고려하고, 실제 활성화한 주기와 최근 전달 결과를 운영 기록에 남긴다. GET·HEAD로는 작업이 실행되지 않으므로 기본 GET 예약 설정을 그대로 사용하지 않는다.

사용자에게 세션 쿠키나 이 비밀값을 전달하지 않는다. 실패가 반복되면 예약 서비스의 최근 상태 코드와 앱·DB 상태를 확인한다. 자동 기록의 중복 요청·재시도는 같은 회차를 중복 생성하지 않아야 하며, 예약 전달 성공과 실제 자동 기록 생성은 별개로 검사한다.

## 체험하기

로그인 없이 체험 계정을 만들고 강아지·고양이·앵무새와 최근 30일 가상 기록을 복사해 24시간 쓰게 한다. 체험 계정은 자기 공간의 방장이며 초대·참여·방장 이전·권한 변경·Google 연동·계정 변경·백업과 가져오기는 화면과 서버에서 막는다. 구조와 규칙은 `care/trial/`에 있다.

| 항목 | 운영 기준 |
|---|---|
| 반영 순서 | 24시간 이내 백업 → `deploy/supabase.py migrate`로 `0012_trial_account` 적용 → 앱 배포. 마이그레이션 전에 배포하면 빌드의 `migrate --check`가 실패한다. 이 도구가 새 테이블의 RLS·Data API 권한 회수·앱 역할 권한을 함께 처리한다. |
| 끄기 | 환경 변수 `CARE_TRIAL=0`. 진입 버튼이 사라지고 시작 요청을 거부한다. 진행 중인 체험의 만료 정리는 계속된다. |
| 만료 | 만료된 체험은 다음 요청에서 바로 로그아웃하고 삭제한다. 접속하지 않은 만료분은 반복 자동 기록 요청이 한 번에 최대 20개, 새 체험 시작이 3개, 체험 종료가 2개씩 정리한다. |
| 예약 조건 | 현재 Supabase 작업은 활성 자동 기록 규칙이 있을 때만 요청을 보낸다. 만료 체험도 정리하려면 작업 조건에 `exists (select 1 from public.care_trialaccount where expires_at <= now())`를 OR로 더한다. 바꾸지 않으면 방치된 만료분은 다음 체험 시작 때까지 남는다. 남아 있는 동안에도 접근은 막힌다. |
| 용량 | 격리 PostgreSQL 17에서 체험 1개가 인덱스 포함 약 1.4 MB였다. 동시에 유지하는 체험은 60개(약 85 MB)까지다. 새 체험은 저장을 확정하기 전에 활성 계정 수를 다시 확인한다. SQLite는 쓰기를 순서대로 처리하고, PostgreSQL은 마지막 확인 구간에만 트랜잭션 잠금을 건다. 상한을 초과하는 요청은 생성 도중의 데이터까지 되돌리고 재시도 방법을 안내한다. |
| 속도 제한 | 체험 시작은 접속 주소 기준 10분 40회다. Vercel에서 `REMOTE_ADDR`가 실제 접속자 주소인지 운영에서 확인한다. 모두 같은 주소로 보이면 전체 시작 수가 10분 40회로 제한된다. |
| 가상 데이터 원본 | `care/data/trial_template.json.gz`. 기록 형식이 바뀌면 로컬 개발 DB에서 `python manage.py build_trial_template`로 다시 만든다. DB에는 남기지 않으며 서버 검사가 원본과 현재 코드의 생성 결과를 비교한다. 배포 파일 목록에 포함된다. |

## 공개 후 확인과 복구

공개 URL에서 HTTPS, `/health/`의 DB 준비 상태, 정적 파일, 로그인 진입과 접근 거부를 확인한다. 로그인 후 기록 저장·재조회와 최근 통계의 체중 변화·생활 균형·생활 패턴·몸 상태·돌봄 변화를 확인한다. 첫 화면의 미리보기와 구분하고 별도 합성 데이터 환경의 검사와 실제 운영 확인을 나눠 기록한다. 실제 사용자 자료로 임의의 시험 기록을 만들지 않는다.

로그에서는 요청 성공·실패와 지연을 확인하되 OAuth 코드·쿠키·Authorization·DB 연결값을 복사하지 않는다. 오류 응답도 비밀값이나 SQL을 노출해서는 안 된다.

문제가 있으면 해당 `release.json`의 `rollback_cwd` 폴더에서 `rollback_command`를 실행해 이전 앱 배포로 돌아간다. 전환 후 공개 주소와 운영 배포 ID를 다시 확인한다. 운영 DB는 그대로 보존하며 DB 복원은 별도의 데이터 손실 검토가 필요한 작업이다.

`503 / DEPLOYMENT_PAUSED`는 앱 오류와 구별한다. 기존 프로젝트의 중지 이유를 확인하고 [서버 관리 도구](docs/21_배포와운영.md#바탕화면에서-서버-켜기끄기)로 같은 프로젝트를 재개한다. DNS 변경·새 DB 생성·반복 배포를 먼저 하지 않는다.

## 비용과 사용 종료

Vercel·Supabase·예약 서비스의 현재 요금제, 사용량, 제한과 결제 설정을 각각 확인한다. 공개 URL이나 DB 연결 성공만으로 Supabase의 요금제·백업 제공 범위를 확인했다고 판단하지 않는다. 무료 한도를 넘는 자동 과금·유료 업그레이드는 활성화하지 않는다. 알림 설정과 무료 프로젝트의 비활성 중지 조건도 확인한다.

발표·사용성 평가 기간에는 공개 URL과 DB가 실제로 열리는지 확인한다. 사용을 마치면 예약 실행을 먼저 멈추고, 보존할 데이터의 백업과 복원 가능 여부를 확인한 뒤 앱과 DB의 중지·보존 계획을 적용한다. 프로젝트 정리와 DB·볼륨 삭제는 같은 작업이 아니다. 기존 VM·디스크가 남아 있다면 현재 A안에 사용되는지와 별도 비용 여부를 확인한 뒤 처리한다.

## 작성과 검증 범위

배포 설정 초안, 오류 분석과 자동 검사 작성에 AI 도구를 사용했다. 운영 상태는 실제 배포 결과와 검사 로그로 확인하며, 코드 검사·합성 환경 실행·외부 인증 및 예약 서비스 확인을 구분한다. 이 문서는 현재 실행 방법을 설명한다. 시점별 결과와 과거 VM 배포 기록은 [배포와 운영 기록](docs/21_배포와운영.md)에 보존한다.
