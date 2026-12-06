# 루틴·반복 알림·자동 기록·물품 API v1

모든 경로는 `/api/v1/rooms/{room_id}/` 아래에 있다. 같은 출처의 세션으로 요청하고, POST에는 JSON 객체와 CSRF 헤더를 보낸다. 표의 중괄호에 실제 ID를 넣는다. 성공 시 `data`, 실패 시 `error`를 읽는다.

## 일상 루틴과 완료

| 경로 | 메서드 | 제공하는 동작 |
| --- | --- | --- |
| `routines/` | GET, POST | 열람 가능한 정의와 활동 순서 조회, 새 루틴 생성 |
| `routines/form/` | GET | 만들기 입력 항목 및 초기값 |
| `routines/{routine_id}/` | GET, POST | 정의 상세, 관리자용 편집 폼, 수정·중지·재개 |
| `routines/schedule/?date=YYYY-MM-DD` | GET | 해당 방의 하루 일정. 날짜를 생략하면 방의 오늘 |
| `routines/items/{item_id}/complete/?date=YYYY-MM-DD` | GET | 그날 그 활동에 맞는 완료 입력 폼 |
| `routines/items/{item_id}/complete/` | POST | 본문의 `date`에 해당하는 일정에 실제 기록 저장 |
| `routines/items/{item_id}/skip/` | POST | `date`, `request_token`, 선택 항목 `note`로 건너뜀 |
| `routines/items/{item_id}/link/?date=YYYY-MM-DD` | GET | 같은 날 같은 모듈에 남겼고 연결할 권한이 있는 기존 기록 후보 |
| `routines/items/{item_id}/link/` | POST | `date`와 `activity_id`로 기존 기록 연결. 동일 연결을 재전송할 수 있음 |

정의 생성·수정은 관리자만 할 수 있다. `modules`는 수행 순서대로 나열한 모듈 키 배열이다. `weekdays`는 월요일 0부터 일요일 6까지다. 다른 순서를 명시하고 싶으면 같은 모듈을 한 번씩 담은 `module_order` 배열을 보낸다. 등록·수정 폼은 전체 입력을 저장한다. 편집 시 폼의 초기값에 바뀐 값을 반영하고 `version`과 `request_token`을 함께 보낸다. 한 일을 다시 전송할 때는 원래 본문과 요청키를 유지한다. 서로 다른 항목이나 바뀐 본문에 같은 키를 쓰면 409가 돌아온다.

한 번에 완료하는 화면은 `POST actions/`의 `routine_done`을 사용한다. 응답 코드가 `input_required`이면 같은 날짜·활동의 완료 폼에 기존 요청키를 `client_key` 쿼리로 전달해 필요한 항목을 채운다.

일정의 `item_id`는 개별 활동, `routine_id`는 루틴 정의, `activity_id`는 실제 기록을 가리킨다. `done`, `automatic`, `skipped`, `active`, `paused`로 수행 상태를 표현한다. 담당자가 현재 공간에 참여 중이면 `assignee`에 표시 이름이 온다. 확인한 완료 기록에는 `performed_by`와 `performed_at`이 채워진다. 자동 기록을 직접 확인할 권한이 있으면 `confirm_occurrence_id`가 채워진다. 새 완료 폼의 숨은 `client_key`, `routine_item`, `routine_date`, `routine_version`, `preset_version`, `completion_preset`을 보존한다. 물품·돌본 사람은 해당 필드의 `options_url`을 이용해 찾는다. 기록 취소와 수정에는 기록 API의 `records/{id}/cancel/`과 `records/{id}/`를 이용한다. 취소된 완료는 통계와 재고에서 빠지고, 재입력은 새 요청키로 저장한다.

## 자동 기록과 기간 일괄 변경

| 경로 | 메서드 | 제공하는 동작 |
| --- | --- | --- |
| `automatic-records/` | GET | 설정 가능한 루틴 항목과 규칙 상태·오류 조회 |
| `automatic-records/items/{item_id}/` | GET, POST | 규칙 폼 조회. `enabled`, `preset`, `version`, `request_token`으로 설정 |
| `automatic-records/{rule_id}/preview/?field=quantity` | GET | 선택 필드의 자료형·선택지·초기값 조회 |
| `automatic-records/{rule_id}/preview/` | POST | 변경 전후, 해당·제외 건수와 `signed_preview` 생성 |
| `automatic-records/apply/` | POST | 확인한 `signed_preview` 하나를 보내 일괄 적용 |
| `automatic-records/confirm/{occurrence_id}/` | GET, POST | 실제 수행 시각 입력 폼 불러오기, `actual_at`과 기록 `version`으로 확인 |

규칙·일괄 변경은 관리자 권한이 필요하다. 입력 가능한 모듈은 식사, 간식, 물 교체·보충, 위생, 청소다. 자동 생성된 사료 제공량은 재고에서 차감되며 잔량에 추정 표시가 붙는다. 실제 섭취량은 관찰 기록에서 별도로 입력한다. 자동 생성 상태와 직접 수행 확인은 일정·반복 통계에서 구별한다. 시각에 UTC 오프셋을 붙이면 정확한 순간을 전달할 수 있다. 직접 확인 폼은 해당 회차가 생성된 시간대를 알려준다. 지역의 일광 절약 시간 전환으로 사라진 예정 시각에는 회차를 만들지 않고, 같은 시각이 두 번 오면 첫 번째 시각에 한 번만 만든다.

일괄 변경의 `start`와 `end`는 양 끝 날짜를 포함한다. `field`, `new_value`, `reason`, `request_token`을 함께 보낸다. 이미 개별 수정하거나 직접 확인한 회차를 검토하려면 `include_modified`, 이후 생성될 회차의 기본값도 변경하려면 `update_future`를 켠다. 응답의 `rows`에서 `day`, `before_text`, `after_text`를 표시한다. 미리보기 이후 해당 공간의 기록이나 설정이 바뀌거나 미리보기가 만료되면 적용 시 409가 돌아온다. 같은 적용 요청을 재전송하면 저장한 결과를 돌려준다.

## 완료일 기준 반복 알림

| 경로 | 메서드 | 제공하는 동작 |
| --- | --- | --- |
| `cadences/` | GET, POST | 모듈별 반복 알림과 최근 완료 기록 조회, 알림 생성 |
| `cadences/form/` | GET | 사용 가능한 활동 조합, 날짜·간격 입력 항목 |
| `cadences/{cadence_id}/` | GET, POST | 알림 상세, 관리자용 편집 폼, 변경·중지·재개 |
| `cadences/{cadence_id}/snooze/` | POST | `until`, `version`, `request_token`을 보내 한 번 미루기 |

`activity` 값은 폼 선택지를 사용한다. 예를 들어 `water:kind:replace`는 물 교체다. `first_due`부터 시작하며 이후에는 해당 돌봄을 완료한 날에 `interval`과 `unit`(일·주·개월)을 더한다. 목록에는 `next_due`, `last_record_id`, `due`, `snoozed`, `paused`, `overdue_days`가 나온다. 자동으로 만들어지고 미확인된 회차는 완료로 집계하지 않는다. 숨긴 재고의 기록도 게스트의 최근 완료 정보에서 제외한다.

## 물품·재고·저장 설정

| 경로 | 메서드 | 제공하는 동작 |
| --- | --- | --- |
| `supplies/?q=&page=1&limit=50` | GET | 이름으로 물품 검색. 페이지당 최대 100개, `next_page`가 null이면 끝 |
| `supplies/` | POST | 관리자 물품 등록 |
| `supplies/form/?category=meal` | GET | 종류별 등록 폼의 초기값 |
| `supplies/{product_id}/` | GET, POST | 열람 가능한 물품 정보, 관리자용 편집 폼과 수정 |
| `supplies/stock-names/?q=&page=1&limit=50` | GET | 관리자 폼에서 기존 재고 이름을 검색. 폼의 `stock_names_url` 사용 |
| `supplies/stock/` | GET | 재고별 잔량·최소량·추정 여부·최근 입출고와 확인 필요한 기록 |
| `presets/` | GET | 현재 권한에서 저장 설정을 쓸 수 있는 모듈 |
| `presets/{module}/` | GET, POST | 모듈별 설정 목록, 관리자 등록 |
| `presets/{module}/form/` | GET | 모듈별 기본 입력과 등록 가능한 물품 |
| `presets/{module}/{preset_id}/` | GET, POST | 저장 설정 상세, 관리자용 편집 폼과 수정 |

물품 목록의 `record_module`, `can_record`, `can_record_stock`으로 사용 기록·재고 기록 버튼을 구성한다. 식품 영양값과 포장량은 물품에 등록한 값으로 제공한다. `stock`의 `balance`는 `unit`(g·ml·개) 기준이며, 화면 표시에는 재고 목록의 `display`와 포장 설명 `context`를 쓸 수 있다. 확인하지 않은 자동 사용이 섞이면 `estimated`, 알 수 없는 양이나 과거 음수 잔량이 있으면 `complete`를 확인한다. `recent_events`는 각 품목의 최근 8건이다. 입고·출고·실사는 기록 API에서 `inventory` 모듈로 보낸다. 명시적으로 연결한 물품의 사용 기록을 수정하거나 취소하면 잔량을 다시 계산한다.

저장 설정의 `values`는 그 모듈의 입력값이며, 현재 물품은 `product_id`로 식별한다. 빠른 기록에 화면에서 선택한 설정이 있으면 `preset_id`와 `preset_version`을 함께 보낸다. 설정 없이 실행하는 `quick`·`start`는 `preset_id`를 JSON의 `null`로 명시하면 다른 보호자가 방금 추가한 기본 설정이 적용되지 않는다. 투약의 `quick` 요청은 이번 수행 결과를 확인해 `fields.result`에 `given` 또는 `skipped`를 보낸다. 하나를 새 기본값으로 정하면 앞선 기본 설정의 `version`도 올라간다. 모든 폼의 숨은 버전·요청키를 유지하고 409가 오면 최신 항목을 다시 읽는다. 입력 오류는 422이며, 필드별 오류가 있으면 `error.fields`에 담긴다. 권한을 회수한 뒤에는 기존 요청을 재전송해도 예전 자료에 접근할 수 없다.
