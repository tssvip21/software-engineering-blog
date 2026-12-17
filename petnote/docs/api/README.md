# 화면 개발자를 위한 펫노트 데이터 API

기존 기능의 화면을 교체할 때는 같은 출처의 `/api/v1/`을 사용한다. 로그인 후 반려동물 선택, 기록, 재고, 루틴, 오늘 화면, 종합통계가 하나의 세션을 공유한다. Django 템플릿·화면 문구·DB 열 이름에 의존하지 않고 JSON의 경로 이름과 필드로 연결할 수 있다.

## 첫 화면 연결

서버에 함께 배포되는 브라우저 모듈은 추가 설치가 필요 없다. 아래 예시는 실제 로그인 사용자의 첫 번째 공간에서 오늘의 기록과 루틴을 읽는다. 게스트도 받은 초대로 참여한 공간에 같은 방식으로 접근한다.

```js
import {createPetnoteClient} from '/static/care/api-client.mjs';

const api = createPetnoteClient();
const session = await api.session();
const {rooms} = await api.get(session.rooms_url);

if (rooms.length) {
  const pet = await api.get(await api.href('room', {room_id: rooms[0].id}));
  const today = await api.get(pet.links.today);
  const {completed_records, schedule, notices} = today;
  // completed_records는 오늘 '완료' 상태로 저장한 기록 수다.
  // schedule.done은 예정된 항목 중 직접 수행을 확인한 수다.
}
```

펫노트 HTML에는 시작 주소를 담은 `petnote-api-base` 메타 태그가 있다. 독립적으로 제공하는 화면의 기본 주소는 `/api/v1/`이며, `/try` 체험판에 연결할 때는 `createPetnoteClient('/try/api/v1/')`로 해당 마운트를 지정한다. 체험용 세션 쿠키는 그 경로에서만 사용한다.

로그인 버튼에는 브라우저의 일반 HTML 폼을 사용한다. 세션 응답의 `login_form.available`이 참이면 `login_form.action`에 `POST`하고, 숨은 입력 `csrfmiddlewaretoken`의 값에는 같은 응답에서 받은 `csrf_token`을 넣는다. 폼을 제출하면 브라우저가 구글 계정 선택 화면으로 이동한다. 주소만 여는 GET 요청은 405를 반환한다. 계정 전환 뒤에는 세션과 공간 목록을 새로 읽는다. 등록 버튼은 `can_register`를 따른다. 어느 공간에도 참여하지 않은 비회원의 공간 목록은 빈 배열이다.

```html
<form id="pet-login" method="post" hidden>
  <input type="hidden" name="csrfmiddlewaretoken">
  <button type="submit">구글로 로그인</button>
</form>
```

```js
const {login_form, csrf_token} = await api.session();
const form = document.getElementById('pet-login');
if (login_form.available) {
  form.action = login_form.action;
  form.elements.namedItem(login_form.csrf_field).value = csrf_token;
  form.hidden = false;
}
```

`api.href(name, parameters, query)`는 경로 이름으로 주소를 만들고 반복 쿼리 값도 인코딩한다. `GET /api/v1/`의 `routes`에서 이름, 매개변수, 템플릿과 허용 메서드를 확인할 수 있다. `get`과 `post`의 마지막 선택 인수 `{signal}`에는 화면을 떠날 때 요청을 취소하는 AbortSignal을 전달할 수 있다.

## 화면별 데이터

경로 표의 방 범위는 `/api/v1/rooms/{room_id}/`다. 변경 후 방의 `state/`에 있는 `revision`이 달라지면 필요한 데이터만 다시 읽는다. 개인 알림 닫기는 바로 반환된 결과를 반영한다.

| 사용자 작업 | 첫 조회 | 변경과 후속 조회 |
|---|---|---|
| 반려동물 등록 | 전역 `rooms/new/schema/`, `breeds/?species=dog` 또는 `cat` | 전역 `POST rooms/`. 저장된 방 ID로 `profile/`을 연다. 품종 미상·믹스·직접 입력 선택지는 `other_choices`에 있다. |
| 프로필·공개 범위 | `profile/`, `profile/schema/`, `preferences/` | 각각의 POST에 스키마의 버전과 요청키를 보낸다. 체격을 직접 선택한 경우와 품종 자료에서 제안한 경우를 구분한다. 민감 모듈 공개 범위는 방장만 변경한다. |
| 홈과 날짜별 활동 | `today/`, `timeline/?date=YYYY-MM-DD` | 타임라인에 `member`를 주면 해당 구성원이 작성하거나 수행한 기록을 본다. 기본 시간대는 공간 설정이다. |
| 돌봄 기능·핀·그룹 | `modules/`, `modules/board/`, `groups/` | `POST modules/`에는 `version`, `enabled`, `order`, `pinned`를 보낸다. `order`는 활성 기능 전체의 순서다. 분류 한 개만 바꾸려면 `modules/categories/{category}/`를 사용한다. 그룹은 `version`과 전체 `groups`를 보낸다. |
| 기능 하나 보기 | `modules/{module}/board/` | 해당 기능의 오늘 값, 마지막 기록, 진행 중 활동, 기본 저장 설정이 함께 온다. 두 구버전 모듈의 기록은 현재 통합 기능으로도 볼 수 있다. |
| 바로 기록·타이머 | `actions/`에 `operation`, `token`, `module`을 POST | `start`, `quick`, `finish`를 지원한다. 종료에는 `activity_id`와 `version`을 보낸다. 필요한 입력은 기록 스키마에서 받는다. 취소 동작은 응답의 `cancel_url`에 새 요청키·현재 버전·이유를 보낸다. |
| 안내·내 표시 이름 | `notices/`, `members/me/` | 안내의 `key`와 `stage`를 `notices/dismiss/`로 보낸다. `members/me/`에는 이름과 `notices_enabled`를 보낸다. |
| 구성원·초대 | `members/`, 방장에게만 `invitations/` | 방장은 `members/{member_id}/role/`에서 역할을 바꾸고 `invitations/{invite_id}/revoke/`에서 초대를 중단한다. 구성원 응답은 공간의 표시 이름·역할·구성원 ID를 제공한다. |
| 보관·삭제·나가기 | 현재 공간·자신의 역할 확인 | 방장은 `archive/`의 `confirmation`에 이름을, `delete/`에는 이름 뒤에 공백과 ‘삭제’를 붙여 보낸다. 일반 구성원은 `leave/`를 쓴다. |

오늘 화면과 모듈 보드의 대표값·보조값은 `display_value`와 `display_unit`으로 표시한다. 그래프에는 원래 단위(`unit`)의 JSON 숫자 `numeric_value`를 사용한다. 수량이 없거나 복합 표시인 경우 이 필드는 null이다. 예를 들어 훈련 성공/시도는 `ratio.numerator`와 `ratio.denominator`로 전달된다.

날짜별 타임라인은 오늘 기준 과거 366일에서 미래 31일 사이의 하루를 조회한다. 더 오래된 기록도 전체 기록에서 날짜 필터와 커서로 조회할 수 있다. 일광 절약 시간으로 같은 벽시계 시각이 두 번 오는 날에는 반환된 시간대 오프셋으로 두 순간을 구분한다.

초대 발급은 방장에게 최초 한 번 `invite_url`을 돌려준다. 같은 요청을 재전송하면 같은 초대 ID와 `replayed: true`가 돌아오며 원본 링크는 비워 둔다. 목록에는 만료되지 않았고 사용 횟수가 남은 초대만 나온다. 활성 링크가 있는 상태에서 새로 만들려고 하면 409와 오류 코드 invitation_replacement_required를 받는다. 사용자가 교체를 확인한 경우에만 같은 요청에 error.fields.replace_key 값을 넣어 재전송한다. 확인 후 서버가 기존 활성 링크를 끄고 새 링크를 발급하며, 이미 참여한 구성원은 그대로 남는다. 최초 응답을 잃었다면 기존 초대를 끄거나 교체를 확인해 새 링크를 발급한다. 링크의 `#` 뒷부분은 초대 미리보기와 참여 확인의 JSON 본문에 전달한다. 같은 게스트 세션이나 로그인 계정은 마지막 자리를 이미 사용했어도 참여 결과를 다시 읽을 수 있다.

## 저장과 오류 처리

성공 응답은 `{api_version: 1, data: ...}`, 실패는 `{api_version: 1, error: {code, message, fields?}}`이다. 브라우저 모듈은 성공 시 `data`를 반환하고, 실패 시 HTTP 상태·오류 코드·필드 오류를 담은 `PetnoteApiError`를 던진다. 입력은 JSON 객체이고 POST는 세션 쿠키와 CSRF 헤더를 사용한다. 화면의 선택값은 JSON의 true/false로 보낸다.

| 상황 | 화면 동작 |
|---|---|
| 400, 413, 415 | 주소·JSON 구조, 본문 크기, `Content-Type: application/json`을 확인한다. |
| 401 또는 403 | 세션을 확인한다. 권한 회수 후에는 열려 있던 상세를 닫고 공간·기능을 다시 읽는다. 브라우저 모듈은 CSRF 만료가 확인된 경우에 한해 새 토큰으로 한 번 다시 보낸다. |
| 404 또는 410 | 공간에서 접근할 수 없는 자료는 목록으로 돌아간다. 기한·회수가 확인된 초대는 새 초대를 받는다. |
| 409 | 최신 버전과 현재 값을 읽고 사용자의 입력을 보존한다. 사용자가 확인한 새 수정에는 새 요청키를 쓴다. |
| 422 | `error.fields`가 있으면 해당 입력 옆에 표시하고, 없으면 `message`를 표시한다. |
| 429 | 요청 횟수가 제한됐다. `Retry-After` 헤더와 브라우저 오류의 `retryAfterSeconds`가 다음 시도까지 남은 초를 알려준다. |
| 503 또는 네트워크 중단 | 저장 여부가 불확실할 때는 먼저 조회한다. 동일 저장을 재시도할 때는 같은 요청키와 본문을 유지한다. |

저장을 한 번 시작할 때 요청키 하나를 만든다. 등록·기록·설정의 키 이름은 보통 `request_token`, 빠른 동작은 `token`, 루틴 완료 폼은 `client_key`다. 폼에는 버전, 대상, 기본값 등 서버가 제시한 숨은 필드도 있다. 주어진 폼과 각 기능 문서를 따른다. 요청키·프로필 원문·응답 전체를 브라우저 분석 로그에 저장하지 않는다. 초대 문자열이나 개인 기록이 포함된 주소를 제삼자에게 전송하지 않는다.

## 기능 문서와 코드

| 문서 | 다루는 범위 |
|---|---|
| [기록](records.md) | 18개 모듈 입력 사양, 물품·수행자 검색, 목록·수정·이력·취소 |
| [루틴·자동 기록·재고](care-management.md) | 일정과 수행 기록 연결, 취소·재시도, 자동 생성과 확인, 품목·재고·포장 단위 |
| [통계와 근거](statistics.md) | 국내외 품종 자료, 자기 기록 중앙값, 출처·기간·단위와 근거 기록 |
| [ERD와 18개 모듈의 집계 경로](../data-and-statistics.md) | 25개 모델의 키·외래 키·삭제 동작, 다섯 통합 카드와 각 모듈의 관계 |

`care/api/`는 HTTP 입력과 공개할 필드를 정의한다. 쓰기는 `care/services/`와 `care/inventory/`에서 검증·권한·잠금·이력을 처리한다. 오늘과 타임라인 자료는 `care/presentation/`, 통계 계산은 `care/reporting/`에서 기존 HTML 화면과 공유한다. 화면 언어로 표시한 문자열을 숫자나 상태로 되돌려 해석할 필요 없이 ID·단위·날짜·상태를 사용한다.
