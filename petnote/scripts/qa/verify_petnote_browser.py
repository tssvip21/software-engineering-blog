"""Exercise an isolated local Compose QA stack using synthetic accounts."""
import argparse
import json
import re
import subprocess
import sys
from datetime import datetime, timedelta
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from playwright.sync_api import expect, sync_playwright

ROOT = next(parent for parent in Path(__file__).resolve().parents if (parent / "manage.py").is_file())
sys.path.insert(0, str(ROOT))
from care.demo_fixtures import SAMPLE_FIELDS

BASE = "http://127.0.0.1:8097"
PROJECT = "petnote-local-qa"
CONTAINER = ""
OUT = ROOT / "tmp" / "petnote-browser-results.json"


def local_target(base_url, project):
    """Reject remote origins and ordinary/production Compose projects before I/O."""
    origin = urlsplit(base_url)
    if (origin.scheme != "http" or origin.hostname not in {"127.0.0.1", "localhost", "::1"}
            or origin.username is not None or origin.password is not None
            or origin.path not in ("", "/") or origin.query or origin.fragment
            or not origin.port):
        raise ValueError("Use an explicit HTTP loopback origin and port for the isolated QA stack.")
    if not re.fullmatch(r"petnote-[a-z0-9-]+-qa", project):
        raise ValueError("Use a dedicated Compose project named petnote-<name>-qa.")
    return base_url.rstrip("/")


def qa_backend(base_url, project):
    origin = urlsplit(local_target(base_url, project))
    services = {}
    for service in ("backend", "frontend"):
        found = subprocess.run(
            ["docker", "ps", "--filter", f"label=com.docker.compose.project={project}",
             "--filter", f"label=com.docker.compose.service={service}", "--format", "{{.ID}}"],
            capture_output=True, text=True, check=True, timeout=30,
        ).stdout.split()
        if len(found) != 1:
            raise RuntimeError(f"Expected one running {service} in the isolated QA project.")
        services[service] = found[0]
    ports = json.loads(subprocess.run(
        ["docker", "inspect", "--format", "{{json .NetworkSettings.Ports}}", services["frontend"]],
        capture_output=True, text=True, check=True, timeout=30,
    ).stdout)
    bindings = ports.get("80/tcp") or []
    if not any(binding["HostIp"] in ("127.0.0.1", "::1")
               and binding["HostPort"] == str(origin.port) for binding in bindings):
        raise RuntimeError("The requested origin is not the QA frontend's loopback port.")
    return services["backend"]


def test_session():
    # Only synthetic account setup uses Django's test client; all actions use the browser.
    fixture = """
import json, os, uuid
from pathlib import Path
password_file = os.environ.get("POSTGRES_PASSWORD_FILE")
if password_file:
    os.environ["POSTGRES_PASSWORD"] = Path(password_file).read_text(encoding="utf-8").strip()
elif not os.environ.get("POSTGRES_PASSWORD"):
    password_file = next((path for path in (
        Path("/run/appkey/password"), Path("/run/dbkey/password")
    ) if path.is_file()), None)
    if password_file is None:
        raise RuntimeError("No password source in the isolated QA backend.")
    os.environ["POSTGRES_PASSWORD"] = password_file.read_text(encoding="utf-8").strip()
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")
import django
django.setup()
from django.conf import settings
from django.contrib.auth import get_user_model
from django.test import Client
"""
    fixture += "expected_origin = " + repr(BASE) + "\n"
    fixture += """
database = settings.DATABASES["default"]
if not (settings.DEBUG and settings.DEMO_MODE and not settings.PUBLIC_DEMO
        and settings.APP_ORIGIN == expected_origin
        and database["ENGINE"] == "django.db.backends.postgresql"
        and database["NAME"] == "petnote_demo"):
    raise RuntimeError("Browser QA requires the isolated local PostgreSQL demo configuration.")
account = get_user_model().objects.create_user('qa-' + uuid.uuid4().hex, first_name='검사 보호자')
client = Client()
client.force_login(account)
key = settings.SESSION_COOKIE_NAME
print(json.dumps({'name': key, 'value': client.cookies[key].value, 'url': settings.APP_ORIGIN}))
"""
    result = subprocess.run(
        ["docker", "exec", "-i", CONTAINER, "python", "-c", "exec(__import__('sys').stdin.read())"],
        input=fixture.encode("utf-8"), capture_output=True, timeout=60,
    )
    if result.returncode:
        raise RuntimeError("Synthetic account setup failed; check the isolated demo backend configuration.")
    return json.loads(result.stdout.splitlines()[-1])


def go(page, path, status=200):
    response = page.goto(BASE + path)
    assert response and response.status == status, (path, response.status if response else None)


def fill(form, name, value):
    field = form.locator(f'[name="{name}"]')
    if field.get_attribute("type") == "hidden":
        expect(field).to_have_value(value)
    elif field.evaluate("e => e.tagName") == "SELECT":
        field.select_option(value)
    else:
        field.fill(value)


def check_start_actions(page):
    for container in (".topbar nav", ".hero .ctas"):
        form = page.locator(container).locator("form:not([data-trial-start])")
        expect(form).to_have_attribute("method", "post")
        expect(form).to_have_attribute("action", "/demo/login/")
        button = form.get_by_role("button", name="시작하기", exact=True)
        expect(button).to_be_visible()
        expect(button).to_be_enabled()
        expect(button).to_have_attribute("name", "identity")
        expect(button).to_have_attribute("value", "admin")
    # The trial entry sits beside the top start button only.
    trial = page.locator(".topbar nav form[data-trial-start]")
    expect(trial).to_have_attribute("action", "/trial/start/")
    expect(trial.get_by_role("button", name="체험하기", exact=True)).to_be_visible()
    expect(page.locator(".hero .ctas form[data-trial-start]")).to_have_count(0)


def check_landing(page, passed):
    page.emulate_media(reduced_motion="reduce")
    for width in (320, 390, 768, 1440):
        page.set_viewport_size({"width": width, "height": 950})
        go(page, "/")
        check_start_actions(page)
        expect(page.locator(".win .main > .wgrid h4")).to_have_text(
            ["체중 변화", "급여·활동", "생활 패턴", "몸 상태", "병원·관리 이력"]
        )
        expect(page.locator(".win .wnext h4")).to_have_text(["남은 일", "물품"])
        expect(page.locator(".guide-card")).to_have_count(3)
        expect(page.locator(".spaces-empty")).to_be_visible()
        expect(page.locator(".cover-story.is-pinned")).to_have_count(0)
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth + 1"), width
    passed("첫 화면 예시와 반응형 배치 및 동작 줄이기")

    page.emulate_media(reduced_motion="no-preference")
    for width in (320, 390, 844):
        page.set_viewport_size({"width": width, "height": 740})
        go(page, "/")
        expect(page.locator(".cover-story.is-pinned")).to_have_count(0)
        expect(page.locator(".stage > .card:visible")).to_have_count(0)
        sections = page.locator(".hero, .cover-destination, .care-guide, #spaces")
        bounds = sections.evaluate_all("els => els.map(el => el.getBoundingClientRect().toJSON())")
        assert len(bounds) == 4 and all(b["height"] > 0 for b in bounds)
        assert all(b["bottom"] <= following["top"] + 1 for b, following in zip(bounds, bounds[1:]))
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth + 1"), width
        page.locator("#cover-stats-title").scroll_into_view_if_needed()
        expect(page.locator(".win .main > .wgrid .card:visible")).to_have_count(5)
        expect(page.locator(".win .wnext .card:visible")).to_have_count(2)
        assert page.locator(".cover-story").evaluate("el => el.getAnimations({subtree:true}).length") == 0
    passed("모바일에서 표지·통계·안내·돌봄 공간 순서로 바로 스크롤")
    page.set_viewport_size({"width": 1280, "height": 720})
    go(page, "/")
    story = page.locator(".cover-story.is-pinned")
    expect(story).to_have_attribute("data-scene", "cover")
    page.evaluate("document.fonts.ready.then(() => true)")
    story.evaluate("el => scrollTo(0, Math.ceil(parseFloat(getComputedStyle(el).getPropertyValue('--cover-run'))))")
    expect(story).to_have_attribute("data-scene", "window")
    frame = page.locator(".win").bounding_box()
    assert 0 <= frame["x"] and frame["x"] + frame["width"] <= 1281, frame
    assert 0 <= frame["y"] and frame["y"] + frame["height"] <= 721, frame
    page.evaluate("scrollTo(0, 0)")
    expect(story).to_have_attribute("data-scene", "cover")
    passed("노트북 화면에서 통계 창이 잘리지 않고 표지로 돌아가기")
    page.set_viewport_size({"width": 1440, "height": 950})


def check_korean_breed_picker(form):
    species = form.locator('[name="species"]')
    breed = form.locator('[name="breed_key"]')
    maturity = form.locator('[name="maturity"]')
    size = form.locator('[name="size"]')
    source = form.locator('[name="size_origin"]')
    species.select_option("dog")
    form.locator("[data-breed-filter] summary").click()
    search = form.get_by_role("searchbox", name="품종 검색")
    search.fill("Jindo")
    search.press("Enter")
    expect(breed).to_be_focused()
    breed.select_option("dog-korean-jindo-dog")
    expect(size).to_have_value("")
    maturity.select_option("adult")
    expect(size).to_have_value("medium")
    expect(source).to_have_value("auto")
    search.fill("매칭 없는 품종")
    expect(form.locator("[data-breed-count]")).to_contain_text("일치하는 품종이 없어요")
    expect(breed).to_have_value("dog-korean-jindo-dog")
    species.select_option("cat")
    expect(size).to_have_value("")
    expect(breed).to_have_value("")
    search.fill("코숏")
    expect(breed.locator("option")).to_have_count(2)  # Empty selection and one result.
    breed.select_option("cat-korean-shorthair")
    expect(size).to_have_value("medium")
    size.select_option("large")
    form.locator('[name="sex"]').select_option("female")
    expect(size).to_have_value("large")
    expect(source).to_have_value("manual")
    form.get_by_role("button", name="품종 제안 적용").click()
    expect(size).to_have_value("medium")
    maturity.select_option("growing")
    expect(size).to_have_value("")
    maturity.select_option("adult")
    expect(size).to_have_value("medium")
    return breed


def open_account(page, passed):
    check_landing(page, passed)
    check_start_actions(page)
    passed("비로그인 첫 화면")
    go(page, "/rooms/new/")
    assert page.url == BASE + "/"
    passed("로그인 전 등록 안내")
    cookie = test_session()
    page.context.add_cookies([cookie])
    go(page, "/")
    expect(page.get_by_role("link", name="반려동물 등록", exact=True)).to_be_visible()
    expect(page.locator(".spaces-empty")).to_contain_text("아직 등록한 반려동물이 없어요")
    passed("새 계정의 빈 공간 목록")
    page.get_by_role("link", name="반려동물 등록", exact=True).click()
    pet = page.locator("form[data-pet-profile]")
    pet.locator('[name="name"]').fill("검사 보리")
    pet.locator('[name="species"]').select_option("dog")
    pet.locator('[type="submit"]').click()
    page.wait_for_url(re.compile(r"/rooms/[0-9a-f-]{36}/$"))
    root = page.url.removeprefix(BASE)
    passed("반려동물 등록 후 오늘 화면")
    go(page, "/")
    page.locator("a.pet-space").filter(has_text="검사 보리").click()
    assert page.url == BASE + root
    passed("내 공간 목록에서 재접속")
    go(page, "/rooms/new/")
    other = page.locator("form[data-pet-profile]")
    fill(other, "name", "재시도 확인 고양이")
    breed = check_korean_breed_picker(other)
    breed.select_option("unknown")
    expect(other.locator('[name="size"]')).to_have_value("")
    fill(other, "size", "large")
    answers = other.evaluate("""async form => {
        const send = async () => {
            const response = await fetch(form.action, {method: 'POST', body: new FormData(form)});
            return [response.status, response.url];
        };
        return Promise.all([send(), send()]);
    }""")
    assert answers[0] == answers[1] and answers[0][0] == 200
    go(page, "/")
    expect(page.locator(".pet-space").filter(has_text="재시도 확인 고양이")).to_have_count(1)
    passed("동시 등록 요청 두 번에 공간 하나")
    page.locator(".pet-space").filter(has_text="재시도 확인 고양이").click()
    go(page, urlsplit(page.url).path + "settings/")
    profile = page.locator("form[data-pet-profile]")
    expect(profile.locator('[name="breed_key"]')).to_have_value("unknown")
    expect(profile.locator('[name="size"]')).to_have_value("large")
    fill(profile, "breed_key", "cat-korean-shorthair")
    expect(profile.locator('[name="size"]')).to_have_value("large")
    profile.locator('[type="submit"]').click()
    expect(profile.locator('[name="subspecies"]')).to_have_value("코리안 숏헤어")
    expect(profile.locator('[name="size_origin"]')).to_have_value("manual")
    passed("진돗개·코숏 검색, 성체 품종 제안, 품종 미상 고양이의 직접 선택과 수정 후 보존")
    go(page, root)
    page.locator('.quick-card[data-module="water"] [data-action7]').first.click()
    toast = page.locator("#flow-toast7")
    expect(toast).to_contain_text("저장")
    toast.locator("[data-toast-link7]").click()
    expect(page.locator("h1")).to_contain_text("물")
    passed("오늘 화면에서 물 교체 한 번에 기록")
    go(page, root + "routines/")
    page.get_by_role("link", name="루틴 추가").click()
    dialog = page.locator("#input-dialog [data-input-form]")
    fill(dialog, "name", "오전 물 확인")
    fill(dialog, "at", "08:30")
    dialog.locator('[name="modules"][value="water"]').check()
    dialog.locator('button[type="submit"]').click()
    expect(dialog).not_to_be_visible()
    go(page, root + "routines/")
    expect(page.locator(".preset-list7 h3").filter(has_text="오전 물 확인")).to_be_visible()
    passed("루틴 등록 후 목록에서 일정 확인")
    return root, cookie


def check_editor_keyboard(editor):
    rows = editor.locator("#chosen-modules .chosen-row")
    order = rows.evaluate_all("items => items.map(row => row.dataset.key)")
    assert len(order) > 1
    handle = editor.locator(f'.chosen-row[data-key="{order[0]}"] .drag-handle')
    handle.focus()
    editor.keyboard.press("Space")
    editor.keyboard.press("End")
    expect(rows.last).to_have_attribute("data-key", order[0])
    editor.locator("#chosen-modules").evaluate("""list =>
        Promise.allSettled(list.getAnimations({subtree: true}).map(animation => animation.finished))
    """)
    assert handle.evaluate("""el => {
        const box = el.getBoundingClientRect();
        return el.contains(document.elementFromPoint(box.x + box.width / 2, box.y + box.height / 2));
    }""")
    editor.keyboard.press("Escape")
    expect(handle).to_be_focused()
    assert rows.evaluate_all("items => items.map(row => row.dataset.key)") == order


def enable_modules(browser, root, cookie, passed):
    editor = browser.new_page(viewport={"width": 390, "height": 820}, locale="ko-KR")
    editor.context.add_cookies([cookie])
    go(editor, root + "modules/settings/")
    pin = editor.locator("[data-pin-module=meal]")
    was_pinned = pin.is_checked()
    pin.evaluate("input => { input.click(); input.click(); }")
    expect(editor.locator("#config-status")).to_have_text("저장할 변경 사항이 없어요.")
    expect(editor.locator("[data-module-config]")).to_have_attribute("data-status", "saved")
    assert pin.is_checked() == was_pinned
    passed("항목 표시를 연속으로 되돌린 뒤 저장 대기 해제")

    # A late refresh must not replace an edit made after the discard prompt.
    endpoint = BASE + editor.locator("[data-module-config]").get_attribute("data-endpoint")
    editor.route(endpoint, lambda route: route.fulfill(status=409, json={"message": "설정 변경"}), times=1)
    pin.click()
    reload_settings = editor.locator("#config-reload")
    expect(reload_settings).to_be_visible()
    other = editor.locator("[data-pin-module]:not([data-pin-module=meal])").first
    original = other.is_checked()

    def change_during_read(route):
        other.click()
        route.continue_()

    editor.route(endpoint, change_during_read, times=1)
    editor.once("dialog", lambda prompt: prompt.accept())
    reload_settings.click()
    expect(editor.locator("#config-status")).to_contain_text("불러오는 동안")
    assert other.is_checked() != original
    editor.once("dialog", lambda prompt: prompt.accept())
    reload_settings.click()
    expect(editor.locator("[data-module-config]")).to_have_attribute("data-status", "saved")
    assert pin.is_checked() == was_pinned and other.is_checked() == original
    check_editor_keyboard(editor)
    passed("키보드로 항목을 끝으로 옮긴 뒤 취소하면 순서와 초점 복구")
    editor.close()
    passed("최신 항목 설정 조회 도중 바꾼 선택 보존과 재확인")
    # Also exercise the HTML-only module editor, which exposes every selectable module.
    plain = browser.new_context(java_script_enabled=False)
    plain.add_cookies([cookie])
    editor = plain.new_page()
    go(editor, root + "modules/settings/")
    form = editor.locator("form").filter(has=editor.get_by_role("button", name="항목 저장"))
    options = form.locator('[name="enabled"]')
    modules = options.evaluate_all("items => items.map(e => e.value)")
    assert set(modules) == set(SAMPLE_FIELDS) - {"grooming", "reproduction"}
    for option in options.all():
        option.check()
    form.get_by_role("button", name="항목 저장").click()
    go(editor, root + "modules/settings/")
    assert editor.locator('form input[name=enabled]:checked').count() == len(modules)
    plain.close()
    passed("기록 항목 선택 저장과 재조회")
    return modules


def check_compact_today_list(page, panel):
    original = page.viewport_size
    page.set_viewport_size({"width": 320, "height": 640})
    page.evaluate("document.documentElement.style.fontSize = '200%'")
    try:
        assert panel.locator("[data-today-log-delete]").evaluate("""button => {
            const item = button.closest("li");
            const list = item.closest(".today-log");
            const label = item.querySelector(".today-log-text");
            const rect = button.getBoundingClientRect();
            const bounds = list.getBoundingClientRect();
            const text = label.getBoundingClientRect();
            return rect.right <= bounds.right + 1 && rect.left >= bounds.left - 1 &&
                label.scrollWidth <= label.clientWidth + 1 &&
                (rect.left >= text.right - 1 || rect.top >= text.bottom - 1 || rect.bottom <= text.top + 1);
        }""")
    finally:
        page.evaluate("document.documentElement.style.removeProperty('font-size')")
        page.set_viewport_size(original)


def check_today_pages(browser, root, cookie, passed):
    """A card must show the oldest record, including a partial final page."""
    page = browser.new_page(viewport={"width": 390, "height": 820}, locale="ko-KR", timezone_id="Asia/Seoul")
    page.context.add_cookies([cookie])
    go(page, root + "modules/?layout=mobile")
    board = page.locator("[data-today-records]")
    today = board.get_attribute("data-today")
    endpoint = board.get_attribute("data-records-api")
    pages = []
    stale_replies = []

    def respond(route):
        query = parse_qs(urlsplit(route.request.url).query)
        assert query["module"] == ["meal"] and query["start"] == query["end"] == ["today"]
        cursor = query.get("cursor", [None])[0]
        pages.append(cursor)
        if cursor and stale_replies:
            status, code = stale_replies.pop(0)
            return route.fulfill(status=status, json={"error": {"code": code, "message": "오늘 기록을 다시 열어 주세요."}})
        indices = range(100, 0, -1) if cursor is None else [0]
        records = [{"id": str(i), "summary": f"식사 {i}",
                    "occurred_at": f"{today}T00:00:00" + (f".{i:06d}" if i else "") + "+09:00"} for i in indices]
        if cursor is None:
            records[0].update(can_edit=True, version=1, url=endpoint + "100/")
        route.fulfill(json={"data": {"records": records, "next_cursor": "older" if cursor is None else None}})

    page.route(BASE + endpoint + "?**", respond)
    page.locator("[data-today-log=meal]").click()
    rows = page.locator("[data-today-log-panel=meal] .today-log-text")
    expect(rows).to_have_count(101)
    assert rows.all_text_contents() == [f"식사 {i}" for i in range(101)]
    assert pages == [None, "older"]
    toggle = page.locator("[data-today-log=meal]")
    panel = page.locator("[data-today-log-panel=meal]")
    for conflict in ((400, "invalid_cursor"), (409, "list_changed")):
        pages.clear()
        stale_replies.append(conflict)
        toggle.click()
        toggle.click()
        expect(rows).to_have_count(101)
        assert pages == [None, "older", None, "older"]
        assert rows.all_text_contents() == [f"식사 {i}" for i in range(101)]

    pages.clear()
    stale_replies.extend([(400, "invalid_cursor"), (409, "list_changed")])
    toggle.click()
    toggle.click()
    expect(panel).to_contain_text("다시 열어")
    assert rows.count() == 0 and pages == [None, "older", None, "older"]
    pages.clear()
    toggle.click()
    toggle.click()
    expect(rows).to_have_count(101)
    assert pages == [None, "older"]
    passed("오늘 기록 카드에서 두 페이지를 시간순으로 표시")
    check_compact_today_list(page, panel)
    passed("큰 글자와 좁은 화면에서 오늘 기록과 삭제 버튼을 겹치지 않게 표시")

    page.route(BASE + endpoint + "100/cancel/", lambda route: route.fulfill(status=200, json={"data": {}}))
    page.once("dialog", lambda prompt: prompt.accept())
    panel.locator("[data-today-log-delete]").click()
    expect(page.locator("#flow-toast7")).to_contain_text("삭제 결과를 확인하지 못했어요")
    expect(rows).to_have_count(101)
    page.route(BASE + endpoint + "?**", lambda route: route.abort("internetdisconnected"), times=1)
    toggle.click()
    toggle.click()
    expect(panel).to_contain_text("다시 열어")
    toggle.click()
    toggle.click()
    expect(rows).to_have_count(101)
    page.close()
    passed("오늘 기록 삭제 응답 확인과 연결 복구 후 재조회")


def create_records(page, root, modules, passed):
    saved = {}
    for module in modules:
        go(page, root + f"modules/{module}/new/")
        form = page.locator("#record-form")
        fill(form, "status", "done")
        for name, value in SAMPLE_FIELDS[module].items():
            fill(form, name, value)
        note = f"확인 메모 {module}"
        fill(form, "note", note)
        if module == "sleep":
            form.get_by_role("button", name="기록 저장").click()
            expect(form.locator(".field-error")).to_contain_text("아직 끝나지 않은")
            passed("끝나지 않은 휴식 기록 안내")
            start = datetime.fromisoformat(form.locator('[name="occurred_at"]').input_value())
            fill(form, "occurred_at", (start - timedelta(hours=2)).isoformat(timespec="minutes"))
        # The overview compares complete local days. Exercise backdated entry
        # through the real form so its graphs contain saved observations.
        occurred = datetime.fromisoformat(form.locator('[name="occurred_at"]').input_value())
        fill(form, "occurred_at", (occurred - timedelta(days=1)).isoformat(timespec="minutes"))
        form.get_by_role("button", name="기록 저장").click()
        expect(page.locator(".record-note")).to_contain_text(note)
        if module == "sleep":
            expect(page.locator("h1")).to_contain_text("휴식")
            expect(page.locator(".detail-columns")).to_contain_text(SAMPLE_FIELDS[module]["quality"])
        assert "/records/" in page.url
        saved[module] = page.url.split("?")[0].removeprefix(BASE)
        passed(f"{module} 직접 입력 후 저장된 상세 확인")

    return saved


def check_history(page, root, saved, passed):
    for category, sample in [("nutrition", "water"), ("activity", "walk"), ("wellbeing", "toilet"), ("living", "expense")]:
        go(page, root + "records/")
        page.locator(f'.record-categories [data-category="{category}"]').click()
        expect(page.locator(".category-record-list").filter(has_text="확인 메모 " + sample)).to_have_count(1)
        passed(category + " 분류에서 기록 찾기")
    go(page, root + "records/")
    page.locator("#record-query").fill("확인 메모 walk")
    page.get_by_role("button", name="검색", exact=True).click()
    expect(page.locator("[data-record-link]")).to_have_count(1)
    page.locator("[data-record-link]").click()
    expect(page.locator(".record-note")).to_contain_text("확인 메모 walk")
    passed("메모로 검색 후 상세 열기")
    page.locator("[data-record-back]").click()
    expect(page.locator("#record-query")).to_have_value("확인 메모 walk")
    passed("상세에서 검색 조건 복원")
    go(page, root + "records/?q=없는기록123")
    expect(page.locator("[data-record-link]")).to_have_count(0)
    expect(page.locator(".empty-copy").first).to_be_visible()
    passed("검색 결과 없음")
    go(page, root + "records/?start=2025-02-02&end=2025-01-01")
    expect(page.locator(".form-errors")).to_contain_text("종료일")
    passed("기간 순서 오류 안내")
    for dates, message in [
        ("start=2025-02-02&end=2025-01-01", "종료일을 시작일"),
        ("start=2023-01-01&end=2025-01-01", "최대 366일"),
    ]:
        go(page, root + "modules/walk/statistics/?" + dates)
        expect(page.get_by_text(message, exact=False).first).to_be_visible()
        passed("통계 날짜 검사 · " + message)
    go(page, root + "records/?category=nutrition&module=weight")
    expect(page.locator("[data-record-link]")).to_have_count(1)
    expect(page.locator("[data-record-link]")).to_contain_text("확인 메모 weight")
    passed("분류 안에서 체중만 조회")
    go(page, saved["walk"] + "edit/")
    form = page.locator("#record-form")
    expect(form.locator('[name="minutes"]')).to_have_value("25")
    fill(form, "minutes", "35")
    fill(form, "edit_reason", "산책 시간 확인")
    form.get_by_role("button", name="기록 저장").click()
    expect(page.locator(".detail-list").first).to_contain_text("35")
    passed("산책 시간 수정 저장")
    expect(page.locator(".history-list")).to_contain_text("산책 시간 확인")
    passed("수정 이유와 이력 조회")
    go(page, saved["walk"])
    page.locator(".danger-zone summary").click()
    reason = page.get_by_label("취소 이유 (선택)", exact=True)
    expect(reason).to_have_value("")
    expect(reason).to_have_js_property("required", False)
    page.get_by_role("button", name="기록 취소", exact=True).click()
    expect(page.locator(".notice").filter(has_text="취소한 기록이라")).to_have_text("취소한 기록이라 통계에서 빠졌어요.")
    expect(page.locator(".history-list summary").first).to_contain_text("기록 취소")
    passed("이유 없이 기록 취소와 이력 확인")
    go(page, root + "records/?module=walk")
    expect(page.locator("[data-record-link]")).to_have_count(0)
    passed("기본 목록에서 취소 기록 제외")
    go(page, root + "records/?module=walk&state=cancelled")
    expect(page.locator(".is-void")).to_contain_text("확인 메모 walk")
    passed("취소한 기록만 다시 조회")


def check_sharing(browser, page, root, saved, passed, *, before_removal=None):
    go(page, root + "members/")
    page.get_by_role("button", name="초대 링크 만들기").click()
    invite = page.locator("#created-invite").input_value()
    assert invite.startswith(BASE + "/join/#")
    passed("공동 보호자 초대 발급")
    guest = browser.new_page(locale="ko-KR", viewport={"width": 390, "height": 844})
    guest.goto(invite)
    expect(guest.locator('[name="display_name"]')).to_be_visible()
    passed("다른 브라우저에서 초대 미리보기")
    guest.locator('[name="display_name"]').fill("함께 돌보는 사람")
    guest.locator('[name="agree"]').check()
    guest.get_by_role("button", name="참여하기").click()
    guest.wait_for_url(BASE + root)
    passed("초대 동의 후 게스트 참여")
    go(guest, root + "members/")
    expect(guest.locator(".member-list")).to_contain_text("함께 돌보는 사람")
    passed("참여자 이름이 구성원 목록에 반영")
    own_profile = guest.locator(".member-list-name7:has(.meta)").first
    own_url = own_profile.get_attribute("href")
    own_profile.click()
    panel = guest.locator("dialog[open] .member-detail7")
    expect(panel.locator("[name=name]")).to_have_value("함께 돌보는 사람")
    with guest.expect_response(lambda r: r.request.method == "POST") as saved_profile:
        panel.get_by_role("button", name="설정 저장", exact=True).click()
    assert saved_profile.value.status == 200 and saved_profile.value.url == BASE + own_url
    expect(panel.locator(".member-status7")).to_contain_text("저장했어요")
    panel.locator(".member-danger7 summary").click()
    with guest.expect_event("dialog") as confirmation:
        guest.once("dialog", lambda dialog: dialog.dismiss())
        panel.get_by_role("button", name="공간 나가기", exact=True).click()
    assert confirmation.value.type == "confirm"
    expect(panel).to_be_visible()
    guest.keyboard.press("Escape")
    passed("구성원 창에서 내 설정 저장과 나가기 취소")
    go(guest, saved["water"])
    expect(guest.locator(".record-note")).to_contain_text("확인 메모 water")
    passed("공동 보호자가 일상 기록 조회")
    go(guest, root + "records/")
    assert not guest.locator('[data-record-link]').filter(has_text="확인 메모 medication").count()
    go(guest, saved["medication"], 403)
    passed("비공개 투약 기록 권한 확인")
    go(guest, root + "modules/settings/", 403)
    passed("게스트 기능 설정 제한")
    go(guest, root)
    expect(guest.locator(".mobile-dock")).to_be_visible()
    guest.locator(".mobile-dock").get_by_text("기록", exact=True).click()
    expect(guest.locator("h1")).to_have_text("전체 기록")
    passed("모바일 하단 탐색으로 전체 기록 보기")
    go(page, root + "members/")
    invitations = page.locator(".invitation-list")
    invitations.get_by_role("button", name="링크 끄기", exact=True).click()
    # Since b0374f2 the list shows only active links (active_invitations): a stopped link disappears.
    expect(invitations.get_by_role("button", name="링크 끄기")).to_have_count(0)
    passed("초대 링크 중단")
    go(guest, root)
    expect(guest.locator(".mobile-dock")).to_be_visible()
    passed("초대 중단 뒤 기존 구성원 계속 사용")
    if before_removal is not None:
        before_removal()

    go(guest, root + "modules/")
    guest.locator('[data-module-key="weight"] .flow-primary7 a[href*="/entry/"]').first.click()
    draft = guest.locator("#input-dialog[open] [data-input-form]")
    draft.locator("[name=weight]").fill("6.25")
    page.locator(".member-list-name7").filter(has_text="함께 돌보는 사람").click()
    settings = page.locator("dialog[open] .member-detail7")
    settings.locator(".member-danger7 summary").click()
    with page.expect_response(lambda r: r.request.method == "POST" and "/members/" in r.url) as removal:
        settings.get_by_role("button", name="이 구성원 내보내기", exact=True).click()
    assert removal.value.status == 200
    with guest.expect_response(lambda r: r.request.method == "POST") as rejected:
        draft.locator('button[type="submit"]:visible').last.click()
    assert rejected.value.status == 404
    expect(draft.locator("[data-input-status]")).to_contain_text("참여 상태")
    passed("참여 종료 뒤 저장이 거절되면 입력창에 참여 상태 확인 안내")
    guest.close()


def summary_bounds(page):
    """Check the actual five cards and uncut advice above the fixed mobile dock."""
    return page.evaluate("""() => {
        const board = document.querySelector('[aria-label="종합 통계"]');
        const dock = document.querySelector('.mobile-dock');
        const dockBox = dock?.getBoundingClientRect();
        const limit = dockBox?.height ? dockBox.top : innerHeight;
        const advice = board.querySelector('.focus-advice');
        // The advice box is shown only when there is something to say.
        const items = [board, ...(advice ? [advice, advice.querySelector('p')] : []), ...board.querySelectorAll('[data-focus]')];
        return {
            width: innerWidth, height: innerHeight, bottom: limit,
            overflow: document.documentElement.scrollWidth - innerWidth,
            items: items.map(item => {
                const box = item.getBoundingClientRect();
                return {key: item.dataset.focus || (item === board ? 'board' : item === advice ? 'advice' : 'advice-text'),
                    top: box.top, bottom: box.bottom, left: box.left, right: box.right,
                    clipped: item.scrollHeight > item.clientHeight + 1};
            })
        };
    }""")


def check_summary_viewport(page, root, passed, *, empty=False):
    for layout, width, height in (("desktop", 1366, 768), ("desktop", 1440, 900),
                                  ("mobile", 390, 844), ("mobile", 360, 780),
                                  ("mobile", 375, 667), ("mobile", 360, 640)):
        page.set_viewport_size({"width": width, "height": height})
        go(page, root + f"overview/?days=7&layout={layout}")
        page.evaluate("document.fonts.ready")
        expect(page.locator('[aria-label="종합 통계"] [data-focus]')).to_have_count(5)
        if not empty:
            board = page.get_by_role("region", name="종합 통계", exact=True)
            for key in ("weight", "balance", "pattern", "care"):
                expect(board.locator(f'[data-source-chart="{key}"] svg')).to_have_count(1)
            expect(page.locator('#analysis-pattern .ev-pattern-mobile [data-source-chart="pattern"] svg')).to_have_count(1)
        median_row = page.locator('[data-focus="weight"] .weight-period-median')
        has_median = bool(median_row.count())
        if has_median:
            if layout == "mobile":
                expect(median_row).to_be_hidden()
            else:
                expect(median_row).to_be_visible()
        geometry = summary_bounds(page)
        assert geometry["overflow"] <= 1, geometry
        for item in geometry["items"]:
            assert 0 <= item["top"] < item["bottom"] <= geometry["bottom"] + 1, geometry
            assert 0 <= item["left"] < item["right"] <= width + 1 and not item["clipped"], geometry
        print("overview-geometry " + json.dumps({"browser": page.context.browser.browser_type.name,
              "empty": empty, "layout": layout, **geometry}, ensure_ascii=False), flush=True)
        if not empty:
            page.get_by_role("link", name="체중 변화", exact=True).click()
            evidence = page.locator("#integrated-dialog")
            expect(evidence).to_be_visible()
            expect(evidence.get_by_role("heading", name="체중 변화", exact=True)).to_be_visible()
            comparison = evidence.get_by_role("table").first
            expect(comparison.get_by_role("columnheader", name="지난 측정", exact=True)).to_be_visible()
            expect(comparison.get_by_role("columnheader", name="이번 측정", exact=True)).to_be_visible()
            expect(evidence.get_by_text(PERIOD_NAME, exact=False).first).to_be_visible()
            if has_median:
                # One measured day has the same value as its median; multiple
                # days display the median explicitly in the evidence.
                expect(evidence.locator(".ev-note, .ev-tip").filter(
                    has_text=re.compile(r"체중 중앙값|체중을 하루만 쟀어요")
                ).first).to_be_visible()
            evidence.get_by_role("button", name="기록 근거 닫기").click()
            expect(evidence).not_to_be_visible()
            if width == 1366:
                browser_name = page.context.browser.browser_type.name
                page.screenshot(path=str(OUT.parent / f"{browser_name}-overview-laptop.png"), full_page=True)
            elif layout == "mobile" and height <= 700:
                browser_name = page.context.browser.browser_type.name
                page.screenshot(path=str(OUT.parent / f"{browser_name}-overview-mobile-{width}x{height}.png"), full_page=True)
            check_long_summary_advice(page, width, height, passed, layout=layout)
        passed(f"{width}×{height} {'빈' if empty else '기록이 있는'} 종합 통계 다섯 항목{'과 조언' if page.locator('.focus-advice').count() else ''}을 스크롤 없이 확인")
    page.set_viewport_size({"width": 1440, "height": 950})
    go(page, root + "?layout=desktop")


def check_long_summary_advice(page, width, height, passed, *, layout):
    # Layout-only fixture using two real engine messages. The stored records
    # did not produce this pair; engine selection is covered by server tests.
    messages = (
        "준 양은 같은데 먹은 양이 줄었어요. 줄기 시작한 날의 식욕·배변 기록을 함께 봐 주세요.",
        "평소와 다른 관찰이 여러 날 있어요. 그날의 급여·활동 기록과 함께 살펴보세요.",
    )
    paragraph = page.locator(".focus-advice p")
    created = not paragraph.count()
    if created:
        expect(page.locator(".focus-advice")).to_have_count(0)
        passed(f"{width}×{height} 비교할 내용이 없으면 조언 칸을 숨김")
        # The real server fixture has no advice. Insert a layout-only
        # equivalent of the conditional template to exercise long text too.
        page.locator(".focus-board .top").evaluate(
            """element => {
                const aside = document.createElement('aside');
                aside.className = 'ask focus-advice';
                aside.innerHTML = '<div><small>함께 살펴보면</small><p></p></div>'
                    + '<a aria-label="근거가 된 기록 보기"><i>→</i></a>';
                element.after(aside);
            }"""
        )
    original = paragraph.text_content()
    try:
        paragraph.evaluate("(element, text) => { element.textContent = text; }", " ".join(messages))
        expect(paragraph).to_have_text(" ".join(messages))
        geometry = summary_bounds(page)
        assert geometry["overflow"] <= 1, geometry
        for item in geometry["items"]:
            assert 0 <= item["top"] < item["bottom"] <= geometry["bottom"] + 1, geometry
            assert 0 <= item["left"] < item["right"] <= width + 1 and not item["clipped"], geometry
        browser_name = page.context.browser.browser_type.name
        print("overview-geometry " + json.dumps({"browser": browser_name,
              "empty": False, "layout": layout, "fixture": "two-advice-layout", **geometry}, ensure_ascii=False), flush=True)
        page.screenshot(path=str(OUT.parent / f"{browser_name}-overview-{layout}-{width}x{height}-long-advice.png"), full_page=True)
        passed(f"{width}×{height} 두 조언 문장 길이의 별도 레이아웃 검사")
    finally:
        if created:
            page.locator(".focus-advice").evaluate("element => element.remove()")
        else:
            paragraph.evaluate("(element, text) => { element.textContent = text; }", original)


PERIOD_NAME = re.compile(r"(이번|지난) (주|달)|\d+(주|달) 전|최근 90일")


def check_summary(page, root, passed):
    for days in (7, 30, 90):
        go(page, root + "overview/?days=" + str(days))
        periods = page.get_by_role("navigation", name="통계 기간", exact=True)
        expect(periods.locator('[aria-current="page"]')).to_have_text(PERIOD_NAME)
        board = page.get_by_role("region", name="종합 통계", exact=True)
        expect(board).to_have_attribute("data-layout", "A")
        expect(board.get_by_role("link", name="체중 변화", exact=True)).to_be_visible()
        expect(board.locator("[data-focus]")).to_have_count(5)
        for title in ("체중 변화", "급여·활동", "생활 패턴", "몸 상태", "병원·관리 이력"):
            expect(board.get_by_role("heading", name=title, exact=True)).to_be_visible()
        passed(f"{days} 기간(주·달·90일) 통계 기간 선택")
    check_summary_viewport(page, root, passed)
    for layout, width, height in (("desktop", 1440, 950), ("mobile", 390, 844)):
        page.set_viewport_size({"width": width, "height": height})
        go(page, root + f"overview/?days=7&layout={layout}")
        expect(page.get_by_role("region", name="종합 통계", exact=True)).to_be_visible()
        assert page.evaluate("document.documentElement.scrollWidth - innerWidth") <= 1
        details = page.locator("#module-details")
        expect(details).to_have_js_property("open", False)
        details.locator(":scope > summary").click()
        expect(details).to_have_js_property("open", True)
        modules = details.locator("[data-module-detail]")
        expect(modules).to_have_count(len(SAMPLE_FIELDS) - 2)
        first = modules.first
        expect(first).to_have_js_property("open", False)
        first.locator(":scope > summary").click()
        expect(first.locator(".integrated-module-body")).to_be_visible()
        first.locator(":scope > summary").click()
        expect(first).to_have_js_property("open", False)
        details.get_by_role("button", name="모두 펼치기", exact=True).click()
        expect(details.locator("[data-module-detail][open]")).to_have_count(len(SAMPLE_FIELDS) - 2)
        details.get_by_role("button", name="모두 접기", exact=True).click()
        expect(details.locator("[data-module-detail][open]")).to_have_count(0)
        details.locator(":scope > summary").click()
        expect(details).to_have_js_property("open", False)
        page.evaluate("window.scrollTo(0, 0)")
        browser_name = page.context.browser.browser_type.name
        page.screenshot(path=str(OUT.parent / f"{browser_name}-overview-{layout}.png"), full_page=True)
        passed(f"{layout} 종합 통계와 기능별 상세 접기·펼치기")
    page.set_viewport_size({"width": 1440, "height": 950})
    go(page, root + "?layout=desktop")
    go(page, root + "supplies/?tab=stock")
    expect(page.locator(".stock-reading").first).to_have_text(re.compile(r"^\s*(2\s*kg|2,?000\s*g)\s*$"))
    passed("입고 기록으로 재고 탭 잔량 계산")
    go(page, root + "preferences/")
    expect(page.locator('[name="timezone"]')).to_have_value("Asia/Seoul")
    passed("공간 시간대 설정 불러오기")
    go(page, root + "settings/")
    expect(page.locator('[name="name"]')).to_have_value("검사 보리")
    passed("반려동물 프로필 다시 열기")
    go(page, "/")
    # Signed in, the top bar offers 로그아웃 in place of 시작하기; the middle 시작하기 stays.
    expect(page.locator(".hero .ctas").get_by_role("link", name="시작하기", exact=True)).to_be_visible()
    page.locator(".topbar nav").get_by_role("button", name="로그아웃", exact=True).click()
    check_start_actions(page)
    passed("로그아웃 후 첫 화면")



def exercise(browser, passed, failed):
    page = browser.new_page(locale="ko-KR", timezone_id="Asia/Seoul", viewport={"width": 1440, "height": 950})
    page.set_default_timeout(5500)
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.on("dialog", lambda dialog: dialog.accept())
    root, cookie = open_account(page, passed)
    modules = enable_modules(browser, root, cookie, passed)
    check_today_pages(browser, root, cookie, passed)
    check_summary_viewport(page, root, passed, empty=True)
    saved = create_records(page, root, modules, passed)
    check_history(page, root, saved, passed)
    check_sharing(browser, page, root, saved, passed)
    from navigation_checks import exercise_navigation
    exercise_navigation(browser, root, cookie, sys.modules[__name__], passed, failed)
    check_summary(page, root, passed)
    assert not errors, errors
    page.close()


def main():
    global BASE, PROJECT, CONTAINER, OUT
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base-url", default=BASE)
    parser.add_argument("--project", default=PROJECT)
    parser.add_argument("--browsers", nargs="+", choices=("chromium", "firefox"), default=["chromium"])
    parser.add_argument("--output", type=Path, default=OUT)
    args = parser.parse_args()
    try:
        BASE = local_target(args.base_url, args.project)
    except ValueError as error:
        parser.error(str(error))
    PROJECT, OUT = args.project, args.output
    CONTAINER = qa_backend(BASE, PROJECT)
    OUT.parent.mkdir(parents=True, exist_ok=True)
    results = {"checks": [], "failures": [], "browsers": args.browsers, "base_url": BASE, "project": PROJECT}
    with sync_playwright() as pw:
        for name in args.browsers:
            browser = None
            def passed(label):
                entry = {"browser": name, "label": label}
                if entry in results["checks"]:
                    raise AssertionError(f"Repeated check: {entry}")
                results["checks"].append(entry)
                print(f"{name}: {label}", flush=True)
            try:
                browser = getattr(pw, name).launch()
                def failed(label, error):
                    results["failures"].append({"browser": name, "label": label, "error": str(error)})
                exercise(browser, passed, failed)
            except Exception as error:
                results["failures"].append({"browser": name, "error": str(error)})
                if browser:
                    for index, context in enumerate(browser.contexts):
                        if context.pages:
                            try:
                                context.pages[-1].screenshot(path=str(OUT.parent / f"compose-{name}-failure-{index}.png"), full_page=True)
                            except Exception:
                                pass
            finally:
                if browser:
                    browser.close()
                OUT.write_text(json.dumps(results, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps({"passed": len(results["checks"]), "failures": results["failures"], "output": str(OUT)}, ensure_ascii=False))
    return int(bool(results["failures"]))


if __name__ == "__main__":
    raise SystemExit(main())
