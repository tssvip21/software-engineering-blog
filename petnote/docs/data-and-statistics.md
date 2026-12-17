# 펫노트 데이터 관계와 통계 계산 경로

`Room` 한 행이 반려동물 한 마리의 돌봄 공간이다. 여러 구성원이 각자의 계정이나 게스트 신원으로 같은 방에 기록한다. 사용자가 선택할 수 있는 모듈은 18개이며, 구버전 키 2개의 기록도 읽을 수 있다. 새 기록은 모듈에 관계없이 `Activity`에 저장된다. 최근 통계는 조회 시점에 권한을 확인하고 원기록을 집계하므로 기록을 수정하거나 취소하면 해당 날짜가 포함된 비교도 달라진다.

## 새 화면에서 따라가는 데이터 경로

반려동물 등록에서 저장한 품종 키·성별·성장 상태가 같은 공간의 체중 통계에 쓰인다. 체중 측정은 `Activity`, 품종 설명과 연구 표본은 배포본에 고정한 자료에서 읽는다. 종합 카드와 모듈 상세는 동일한 계산 결과를 사용한다. 사용자가 수치를 누르면 근거 기록 ID에서 원래 입력과 시각을 확인할 수 있다. 화면은 회원 데이터의 원본 테이블에 직접 접근할 필요가 없다. [화면별 API](api/README.md) · [기간·품종·근거 계약](api/statistics.md)

## 원기록과 권한

아래 ERD의 선은 실제 외래 키 또는 일대일 관계다. 코드의 모델명을 그대로 표기했다. `AuthUser`는 Django 인증 사용자 모델이다.

```mermaid
erDiagram
    AuthUser ||--o| GoogleAccount : "외부 로그인"
    AuthUser ||--o{ Room : "소유"
    AuthUser o|--o{ Membership : "로그인 구성원"
    Room ||--o{ Membership : "참여"
    Room ||--o{ Activity : "기록"
    Membership ||--o{ Activity : "작성"
    Membership o|--o{ Activity : "수행"
    Activity ||--o{ ActivityRevision : "수정 이력"
    Membership ||--o{ ActivityRevision : "수정한 구성원"
```

| 데이터 | 관계와 보존 규칙 |
|---|---|
| 공간과 구성원 | 계정과 게스트 키 중 하나로 구성원을 식별한다. DB 제약으로 같은 방의 동일 신원 중복과 방장 역할 중복을 막는다. 작성자와 수행자는 역할이 다르며 수행자는 비어 있을 수 있다. |
| 기록 | `Activity.room_id`가 공간, `module`이 기록 종류, `occurred_at`·`ended_at`가 관찰 시각이다. 공통 상태는 완료·진행·예정이다. 모듈마다 다른 값은 `payload`, 식품 성분과 계산 결과는 `nutrition`에 저장한다. 취소한 기록은 `voided`로 구분한다. |
| 재시도와 수정 | DB가 방·`client_key` 조합을 고유하게 유지한다. 저장 서비스는 기존 요청 내용과 버전을 확인하며, 변경 전후 값은 `ActivityRevision`에 보존한다. `ActionReceipt`는 별도 업무 요청의 재실행 결과를 방·요청 키별로 관리한다. |
| 읽기 범위 | 통합 카드는 같은 방에서 현재 활성·공개 상태인 논리 모듈만 사용한다. 투약·병원·지출은 민감 모듈이다. 관리 권한 및 방의 공개 설정을 확인하고 의약품과 연결된 재고도 별도로 거른다. |
| 조회 인덱스 | `Activity` 모델에는 방·모듈·발생 시각과 방·상태·취소 여부의 복합 인덱스가 선언되어 있다. |

## 루틴, 제품, 자동 기록

```mermaid
erDiagram
    Room ||--o{ Routine : "반복 일정"
    Routine ||--o{ RoutineItem : "수행 항목"
    Routine ||--o{ RoutineVersion : "효력일별 구성"
    Product o|--o{ RecordPreset : "선택한 제품"
    RecordPreset o|--o{ RoutineItem : "저장한 입력값"
    RoutineItem ||--o{ RoutineRun : "실행일"
    RoutineRun o|--o| Activity : "연결한 기록"
```

```mermaid
erDiagram
    RoutineItem ||--o| AutomaticRecordRule : "자동 기록 설정"
    AutomaticRecordRule ||--o{ AutomaticRuleVersion : "적용 버전"
    AutomaticRecordRule ||--o{ AutomaticOccurrence : "날짜별 처리"
    AutomaticRuleVersion ||--o{ AutomaticOccurrence : "생성 근거"
    AutomaticOccurrence o|--o| Activity : "연결한 기록"
    AutomaticRecordRule ||--o{ AutomaticBulkEdit : "기간 일괄 변경"
```

루틴 한 항목은 날짜당 `RoutineRun` 하나, 자동 규칙 하나는 날짜당 `AutomaticOccurrence` 하나를 가질 수 있다. 두 행이 같은 `Activity`를 가리킬 수 있으므로 통계의 집계 단위는 활동 ID다. 자동 생성 당시에는 `payload._provenance.source`가 `automatic`이고, 직접 확인한 활동은 별도로 구분한다. 자동 허용 범위는 고정된 먹이·간식 제공, 물 교체·보충, 위생·청소다. 자동 설정한 제공량은 화면에서도 출처를 표시한다.

제품 선택은 `RecordPreset.product` 외래 키로 저장할 수 있다. 활동을 저장할 때 제품 성분과 개당 중량은 `Activity.nutrition.snapshot`으로 복사한다. 기록별 열량 계산은 그 시점의 표시 기준을 사용한다. 재고는 `payload._stock`으로 명시적으로 연결한 경우에 차감한다. 식품의 경우 꺼내 준 양이 재고 사용량의 기준이다. 섭취량만 수정했을 때 재고 잔량도 함께 달라진다고 가정하면 안 된다.

| 다른 모델 | 관리하는 데이터 |
|---|---|
| `ModuleSetting`, `ModuleConfigVersion`, `ModuleGroup` | 방별 모듈 사용 여부·순서, 시점별 설정, 표시 그룹. 그룹 이동 후에도 각 활동의 모듈 키와 지표 정의는 유지된다. |
| `Invitation`, `NoticeDismissal`, `AuditEvent` | 방 초대와 사용 한도, 구성원별 알림 확인, 방 단위 변경 이력. 알림을 닫은 횟수는 돌봄 수행 건수에 포함하지 않는다. |
| `CareCadence` | 방·모듈·세부 활동별 관리 주기와 다음 예정일. 직접 관찰한 활동 시각은 `Activity`에서 읽는다. |
| `Reference`, `RateBucket` | 조건·출처가 달린 참고 수치, 요청량 제한용 카운터. 반려동물 한 마리의 측정 기록과 별도로 보관한다. |

이 문서의 모델 범위는 `care.models`의 25개 모델이다. 인증·세션 등 Django 자체 테이블은 범위 밖이다. [모델 및 DB 제약](../care/models.py) · [기록 저장](../care/services/records.py) · [제품 영양 계산](../care/services/products.py) · [재고 원장](../care/inventory/ledger.py) · [자동 기록](../care/services/automation.py)

<details>
<summary>전체 25개 테이블의 기본 키·외래 키와 삭제 처리</summary>

왼쪽은 실제 테이블명이다. 연결 열은 모두 대상 테이블의 기본 키를 가리킨다. `?`는 NULL 허용, `1:1`은 일대일 제약이다. 마지막 표기는 Django가 참조 대상 삭제 시 적용하는 규칙이다. `CASCADE`는 종속 데이터 삭제, `PROTECT`는 삭제 차단, `SET_NULL`은 연결 해제, `RESTRICT`는 제한된 삭제를 뜻한다.

| 테이블 | 기본 키 | 연결 열 → 대상 · 삭제 처리 |
|---|---|---|
| `care_googleaccount` | `id` (bigint) | `user_id 1:1` → `auth_user` · `CASCADE` |
| `care_room` | `id` (UUID) | `owner_id` → `auth_user` · `PROTECT` |
| `care_membership` | `id` (UUID) | `room_id` → `care_room` · `CASCADE`<br>`user_id?` → `auth_user` · `PROTECT` |
| `care_modulesetting` | `id` (bigint) | `room_id` → `care_room` · `CASCADE` |
| `care_product` | `id` (UUID) | `room_id` → `care_room` · `CASCADE` |
| `care_activity` | `id` (UUID) | `room_id` → `care_room` · `CASCADE`<br>`author_id` → `care_membership` · `PROTECT`<br>`performer_id?` → `care_membership` · `PROTECT` |
| `care_activityrevision` | `id` (bigint) | `activity_id` → `care_activity` · `CASCADE`<br>`actor_id` → `care_membership` · `PROTECT` |
| `care_invitation` | `id` (UUID) | `room_id` → `care_room` · `CASCADE`<br>`created_by_id` → `care_membership` · `PROTECT` |
| `care_routine` | `id` (UUID) | `room_id` → `care_room` · `CASCADE`<br>`assignee_id?` → `care_membership` · `PROTECT` |
| `care_routineitem` | `id` (UUID) | `preset_id?` → `care_recordpreset` · `SET_NULL`<br>`routine_id` → `care_routine` · `CASCADE` |
| `care_routineversion` | `id` (bigint) | `routine_id` → `care_routine` · `CASCADE` |
| `care_routinerun` | `id` (bigint) | `item_id` → `care_routineitem` · `CASCADE`<br>`activity_id? 1:1` → `care_activity` · `SET_NULL` |
| `care_reference` | `id` (bigint) | 없음 |
| `care_auditevent` | `id` (bigint) | `room_id` → `care_room` · `CASCADE`<br>`actor_id?` → `care_membership` · `PROTECT` |
| `care_ratebucket` | `key` (문자열) | 없음 |
| `care_moduleconfigversion` | `id` (bigint) | `room_id` → `care_room` · `CASCADE` |
| `care_carecadence` | `id` (UUID) | `room_id` → `care_room` · `CASCADE` |
| `care_modulegroup` | `id` (UUID) | `room_id` → `care_room` · `CASCADE` |
| `care_recordpreset` | `id` (UUID) | `room_id` → `care_room` · `CASCADE`<br>`product_id?` → `care_product` · `SET_NULL` |
| `care_actionreceipt` | `id` (bigint) | `room_id` → `care_room` · `CASCADE`<br>`actor_id?` → `care_membership` · `SET_NULL`<br>`activity_id?` → `care_activity` · `SET_NULL` |
| `care_noticedismissal` | `id` (bigint) | `member_id` → `care_membership` · `CASCADE` |
| `care_automaticrecordrule` | `id` (UUID) | `room_id` → `care_room` · `CASCADE`<br>`item_id 1:1` → `care_routineitem` · `CASCADE`<br>`configured_by_id` → `care_membership` · `PROTECT` |
| `care_automaticruleversion` | `id` (bigint) | `rule_id` → `care_automaticrecordrule` · `CASCADE` |
| `care_automaticoccurrence` | `id` (UUID) | `rule_id` → `care_automaticrecordrule` · `CASCADE`<br>`rule_version_id` → `care_automaticruleversion` · `RESTRICT`<br>`activity_id? 1:1` → `care_activity` · `SET_NULL` |
| `care_automaticbulkedit` | `id` (UUID) | `room_id` → `care_room` · `CASCADE`<br>`rule_id` → `care_automaticrecordrule` · `CASCADE`<br>`actor_id` → `care_membership` · `PROTECT` |

</details>

## 18개 입력 모듈에서 통계로

다섯 카드는 **체중 변화 · 생활 균형 · 생활 패턴 · 몸 상태 · 돌봄 변화**다. 아래 표는 기본 입력과 직접 반영되는 값, 다섯 카드 밖에서만 확인하는 값을 함께 보여준다. 돌봄 사건 전후에 연결되는 지표는 다음 절에 정리했다.

| 모듈 | 원기록의 핵심 입력 | 실제 통계 사용처 |
|---|---|---|
| 먹이·급여 `meal` | 제공량, 단위, 확인 섭취량, 제품, 실제 시각 | 생활 균형에 제공·확인 섭취량, 체중 변화에 두 측정 사이의 급여량, 생활 패턴에 첫 급여 시각과 같은 날의 급여 간격. 상세에서는 제공 기준 열량과 섭취 기준 열량을 각각 계산한다. |
| 간식 `treat` | 같은 급여 필드, 급여 이유 | 생활 균형·체중 변화에 간식 제공·섭취량, 생활 패턴에 첫 간식 시각. 먹이와 합친 g 값과 종류별 구성을 볼 수 있다. 급여 이유는 기록 상세에 보존한다. |
| 물 관리 `water` | 실측·보충·교체 구분, 양, 단위 | 생활 균형에 실측 음수만 ml로 환산한다. 교체·보충은 상세 횟수, 환경 변경 전후에는 실측 음수만 비교한다. |
| 배변 `toilet` | 대변·소변 등 종류, 평소와 같음·다름·미상 | 몸 상태에서 종류별 관찰일과 변화일. 같은 날 반복 기록을 하루로 세고 엇갈린 관찰은 표시한다. |
| 산책 `walk` | 시각, 분, 거리와 단위, GPS 완결 여부 | 생활 균형·체중 변화에 관찰한 활동 시간, 생활 패턴에 첫 시작 시각. km 단위 거리와 시간은 상세에 별도 표시한다. 중단된 GPS 거리는 평균에서 제외한다. |
| 놀이 `play` | 종류, 시각, 분, 반응 | 활동 시간과 첫 시각은 산책과 같은 경로다. 몸 상태 보조 지표는 같은 놀이의 ‘관심 적음’ 건수 ÷ 반응 확인 건수다. |
| 훈련 `training` | 과제, 시각, 분, 시도·성공 횟수 | 활동 시간과 첫 시각에 반영한다. 몸 상태 보조 지표는 같은 과제의 성공 합계 ÷ 시도 합계다. |
| 체중 `weight` | 실측값과 단위, 체형 점수와 평가자 | 체중 모듈과 종합 통계에서 최근 실측, 직전 실측과의 차이, 선택 기간의 측정일 수와 중앙값을 표시한다. 개·고양이는 품종 자료와 직접 기록한 체형 점수(BCS 1–9)를 함께 볼 수 있다. |
| 위생·손질 `hygiene` | 관리 종류, 일시, 내용, 다음 날짜 | 완료된 직접 기록은 돌봄 변화 사건이다. 전후 비교는 피부·털 관찰에 한정한다. 다음 날짜는 일정에 사용한다. |
| 생활공간 청소 `cleaning` | 대상, 청소 내용, 일시, 다음 날짜 | 돌봄 변화에서 직접 완료 사건과 날짜를 표시한다. 청소 대상과 환경 측정 위치를 잇는 공통 ID가 없어 두 값의 전후 변화는 계산하지 않는다. |
| 투약 `medication` | 약, 용량·단위, 투약 여부, 상태 | 완료되고 실제 투약한 건만 돌봄 변화 사건이다. 예정·미투약은 상세에서 구분한다. |
| 특이사항 메모 `observation` | 관찰 분야, 상태, 내용 또는 변경 사건 종류 | 상태 관찰은 몸 상태의 분자·분모에, 먹이·환경 변경은 돌봄 변화의 사건에 사용한다. 자유 메모는 원문 근거로 표시한다. |
| 병원·예방접종 `veterinary` | 방문 종류, 상태, 방문 일시, 다음 날짜 | 실제 방문·접종·검진 완료를 돌봄 변화에 반영한다. 예정 방문은 당일 사건에 포함하지 않는다. |
| 수면·휴식 `sleep` | 실제 시작 시각, 관찰 분, 수면·휴식 구분 | 생활 균형에 관찰 구간의 합집합, 생활 패턴에 첫 실제 시각을 반영한다. 알람 확인은 상세 횟수로 보관한다. |
| 사육환경 `environment` | 측정 항목, 위치, 값·단위 | 같은 위치·항목끼리 몸 상태 보조 지표에 표시한다. 온도는 °C로 환산하고 습도·조명과 각각 집계한다. pH는 각 기간의 마지막 측정값이다. |
| 탈피·털갈이 `shedding` | 종류, 시각, 진행 상태, 내용 | 완료된 관찰의 날짜와 원문을 몸 상태 근거에 표시한다. 변화 관찰일 비율의 분모에는 들어가지 않는다. |
| 용품·재고 `inventory` | 품목, 입고·사용·실사, 수량·단위, 구매 기준 | 상세 원장은 전기 이월과 연결 사용을 반영하고 실사 시점의 잔량을 새 기준으로 삼는다. 다섯 카드의 몸 상태·섭취 수치에는 쓰지 않는다. |
| 지출 `expense` | 금액, 통화, 분류 | 상세에서 같은 통화별 합계·비목을 계산한다. 지출 금액은 다섯 카드에 들어가지 않는다. |

이전 `grooming`은 위생·손질, `reproduction`은 특이사항의 논리 모듈에 연결한다. 이전 키를 가진 활동·루틴과 그 원문이 남는다. 과거 산란·발정 기록은 자유 관찰 맥락으로 읽고, 분류된 먹이·환경·관리 변경 및 성장 사건만 전후 비교 후보로 삼는다. [현재 입력 사양](../care/modules.py) · [18개 모듈 상세 규격 및 회귀 사례](29_모듈과_통합통계.md)

## 체중 모듈과 종합 통계가 읽는 값

| 화면에 보이는 값 | 데이터와 계산 | 해석할 때 확인할 점 |
|---|---|---|
| 최근 실측과 변화 | 같은 방에서 읽을 수 있는 완료된 체중 기록을 kg로 환산한다. 최근 실측과 그 직전 실측의 시각 및 원기록을 연결한다. | 급여나 활동 기록은 두 측정 사이의 생활을 되짚는 데 쓴다. |
| 내 기록 중앙값 | 선택 기간에 방의 현지 날짜별로 마지막 유효 체중 하나를 사용한다. 값을 정렬해 가운데 값을 구하고, 날짜 수가 짝수면 가운데 두 값의 평균을 쓴다. | 하루에 여러 번 재도 그날은 한 번만 센다. 하루만 쟀으면 그날의 값이고, 한 번도 재지 않았으면 빈 상태로 표시한다. |
| 품종 참고 범위 | 등록된 종·품종·성장 상태·성별에 맞는 자료를 로컬 품종 목록에서 찾는다. 성체의 국내·해외 자료와 원문을 표시하고, 파운드는 kg로 환산한다. | 국내 연구, 국내 품종 안내, 해외 품종 표준은 서로 다른 자료다. 해당 성별의 자료가 없으면 암수 공통 자료가 있는지 확인한다. 성별 미상이고 양쪽 범위가 겹치면 최저·최고를 표시한다. 범위 사이가 비면 성별 선택을 안내한다. |
| 품종 자료가 없는 성견의 체격 | 등록한 체격에 맞는 국립축산과학원의 반려견 크기 구분을 표시한다. 소형은 10kg 미만, 중형은 10kg 이상 25kg 미만, 대형은 25kg 이상이다. | 성견을 체중으로 나누는 구분이다. 그룹별 실측 평균·중앙값과 해당 개체의 적정 체중은 이 구분으로 계산할 수 없다. [국립축산과학원 반려견 소개](https://www.nias.go.kr/companion/new_petBoard.do?cmCode=M170718155128718) |
| 등록한 체격의 국내 안내 | 품종별 범위가 없는 성묘는 등록된 체격으로 국립축산과학원 안내를 찾는다. 작은 성묘 3~4kg, 중·대형 성묘 4~6kg이며 중형과 대형을 같은 묶음으로 안내한다. | 출처가 제시하는 일반 범위로, 별도의 실측 표본 수나 평균은 제공되지 않는다. [국립축산과학원 원문](https://www.nias.go.kr/companion/new_petBoard.do?cmCode=M210902151942433) |
| 조사 개체의 평균·중앙값 | 원문이 체중을 측정한 개체 수와 평균 또는 중앙값을 제시할 때에만 해당 통계량을 표시한다. 연구 대상과 표본 수, 해석 범위, 원문을 함께 읽을 수 있다. | 연구에 포함된 개체들의 요약값이다. 자료의 양 끝으로 평균·중앙값을 추정하거나 한국 전체 개체의 대표값으로 확대하지 않는다. |
| 개별 체형 점수 | 개·고양이 체중 기록에서 유효한 점수와 평가자를 찾아 날짜를 표시한다. 수의사가 같은 진료에서 성장 완료를 확인하고 체중과 BCS 6–8점을 함께 기록한 경우에 한해 AAHA 표 2의 추정 체중 범위를 상세에서 볼 수 있다. | 수의사 평가 당시의 추정치다. 다른 날의 체중과 점수를 합치지 않으며 통계 추세나 급여량 계산에 사용하지 않는다. |

등록할 때 선택한 품종은 `Room.breed_key`로 연결한다. 품종 이름과 검색 별칭, 체격 표기의 출처, 품종 체중 범위와 연구값은 버전 관리하는 정적 목록에 둔다. 예전 진돗개 키를 유지하므로 기존 등록도 새 자료를 읽는다. 믹스·품종 미상·직접 입력에서도 체격을 기록하고 개별 측정일의 중앙값을 볼 수 있다. 다른 동물종의 체중 구간을 빌리거나 현재 체중으로 체격을 정한 뒤 그 체격에서 적정 체중을 역산하지 않는다. [품종 목록](../care/data/breeds.json) · [대상과 성별 선택](../care/breeds.py) · [체중 집계](../care/reporting/module_reports.py) · [AAHA 영양·체중 관리 지침](https://www.aaha.org/resources/2021-aaha-nutrition-and-weight-management-guidelines/screening-evaluation/)

## 기간·분모·근거를 읽는 법

- **최근 통계 화면.** 반려동물 공간의 시간대로 어제까지 집계한다. 과거 종료일을 지정하면 그날까지 본다. 주간은 종료일이 속한 주의 월요일부터 종료일까지를 지난주 같은 요일까지와 비교한다. 예를 들어 수요일이 종료일이면 두 주 모두 월~수만 센다. 월간은 그달 1일부터 종료일까지를 전월 같은 일자까지와 비교하되, 전월이 짧으면 전월 말일까지만 센다. 이때는 날짜 수가 달라 합계보다 기록한 날의 평균을 비교하는 편이 좋다. 최근 90일은 종료일을 포함한 90일과 그 직전 90일을 비교한다.
- **날짜를 직접 선택할 때.** 항목별 통계는 시작일과 종료일을 모두 포함한다. [통계 API](api/statistics.md)의 `days=7`, `30`, `90`은 달력 주·월이 아니라 종료일부터 거꾸로 센 일수다. API로 시작일과 종료일을 직접 지정해도 비교 구간은 선택 기간 바로 앞의 같은 일수다. 오늘을 포함하면 아직 끝나지 않은 날의 수치가 바뀔 수 있다.
- **기록 범위.** 오늘의 ‘평소와 다름’ 관찰은 별도 구역에 표시한다. 통합 입력은 해당 방의 취소되지 않은 완료 기록 중 조회 시점보다 늦은 시작·종료를 제외하고 활동 ID로 중복을 제거한다.
- **양과 결측.** 일별 합계가 필요한 지표는 유효한 기록일의 일별 합계를 평균한다. 확인 섭취량 0은 값이다. 빈칸은 미확인이며, 일부 측정이 빠져 일합계가 불완전해진 날을 온전한 하루로 비교하지 않는다. 제공량과 섭취량, 직접 관찰과 자동 설정값을 따로 집계한다. 개수 단위 먹이는 환산 정보나 제품 식별 여부를 확인한다.
- **체중과 체형.** 통합 근거의 최신값은 직전 실제 측정과 비교한다. 그래프에 양쪽 기간의 측정이 모두 있으면 상단 보조 문구는 표시 구간의 첫 측정일과 마지막 측정일을 비교한다. 상세의 기간 평균은 날짜별 마지막 유효 체중의 평균이다. 과거 기록에 체중 수치나 유효 단위가 빠지면 이전 실측을 찾는다. 체형 점수는 별도로 유효한 점수와 평가자를 확인하므로, 최신 체중과 점수의 출처 활동이 다를 수 있다. 급여·활동은 두 실측 사이의 맥락으로 제공한다.
- **시간과 비율.** 활동 시간은 산책·놀이·훈련의 실제 구간을 합쳐 중첩을 한 번만 센다. 자정을 넘으면 방의 날짜 경계로 나눈다. 시각의 대표값과 편차는 24시간 원형으로 계산하므로 23:50에서 00:10은 20분 이동이다. 몸 상태의 변화일 비율은 ‘평소와 다름’이 적힌 날짜 수를 ‘같음’ 또는 ‘다름’을 확인한 날짜 수로 나눈다. 미상과 관찰 누락은 분모에서 제외한다.
- **변화로 말하는 기준.** 두 값의 차이가 기준보다 작으면 ‘비슷해요’로 쓰고 조언을 만들지 않는다. 체중은 이전 값의 2%, 양·시간·횟수는 10%, 시각과 시각의 흔들림은 20분, 비율(%)은 10%p, 온도는 1°C, pH는 0.2다. 기록 시각이 몇 분 늦거나 저울 값이 조금 흔들리는 정도를 변화로 읽지 않기 위해서다. 같은 기준을 기간 비교, 생활 패턴, 체중의 직전 측정·최근 3회 방향, 사건 전후 비교와 첫 화면 문장에 쓴다. [기준값](../care/reporting/change.py)
- **첫 화면 몸 상태 칸.** 셀 수 있는 신호만 칸으로 보여 준다. 배변을 기록한 날 기준 하루 대변·소변 횟수, 하루 마신 물, 사육환경 온도·습도, 이 기간의 상태 메모 건수다. ‘평소와 같음·다름’ 비율은 근거 창에만 남긴다.
- **사건 전후.** 최근 구간에 여러 사건이 있으면 먹이·환경·관리·성장 변경, 진료, 투약, 위생·청소 순으로 고르고 같은 우선순위에서는 가장 최근 사건을 택한다. 사건일을 제외하고 전후 같은 길이로 비교하며 범위는 선택 기간 길이와 사건일부터 종료일까지의 일수 중 작은 값이다. 예를 들어 사료 변경은 제공·섭취량, 식욕, 배변과 연결되고 실제 투약은 섭취·상태 관찰과 연결된다. 전후 차이는 같은 시기에 남은 관찰로 해석한다.
- **근거와 표본.** 일반 통합 지표의 조언 후보는 같은 출처·비교 범위, 양쪽 각각 유효한 날짜 2일 이상, 누락 여부 등을 확인한다. 개별 지표는 별도 조건을 갖는다. 상세 비교는 한쪽 기록일이 3일 미만이면 소표본 안내를 붙인다. 체중 변화처럼 실측 횟수를 쓰는 지표와 사건 전후 비교는 해당 지표의 날짜·분모를 함께 읽어야 한다. 근거는 실제 활동 ID로 연결하고, 중복된 조언은 합쳐 최대 2개를 표시한다.

[웹 진입점](../care/views/dashboard.py) · [기간과 모듈별 수치](../care/reporting/module_reports.py) · [통합 지표와 사건별 연결](../care/reporting/integrated.py) · [첫 화면 그래프 표현](../care/templatetags/overview_charts.py) · [통계 계약 테스트](../care/tests/test_statistics_contract.py)

## 보호자가 자료를 가져가는 방법

- 기록 목록의 **데이터 관리**에서 날짜와 기능을 골라 CSV를 받을 수 있다. 공간 시간대, 취소 상태와 입력 단위가 포함된다. 다운로드할 때마다 현재 열람 권한을 적용한다.
- 방장은 같은 화면에서 버전이 있는 구조화 백업을 받을 수 있다. 파일은 민감 기록을 포함할 수 있으므로 보호자가 보관한다. 백업 복원에서 미리보기와 확인을 거치면 현재 계정의 별도 공간이 생긴다. 초대와 계정 권한은 옮기지 않는다. 서버 전체의 운영자 복원 절차는 [개발·실행·백업](development.md)에 있다.
- 최근 통계의 **진료 참고 보고서 만들기**에서 기간과 활동을 고른다. 메모·투약·진료는 직접 선택한다. 미리보기에서 원기록을 확인하고 **인쇄 또는 PDF 저장**을 누른다. 날짜 범위의 경계는 반려동물 공간의 현지 자정이며 각 시각에 UTC 오프셋을 표시한다. 자료가 많으면 기간이나 활동을 나눌 수 있다.
- 취소한 기록은 통계와 진료 보고서에서 빠진다. 권한 있는 구성원이 기록 상세에서 복원하면 원래 공간의 유효 기록으로 돌아온다. 공간 보관·복구, 파일에서 새 공간으로 복원, 계정 영구 탈퇴는 별개의 동작이다.
