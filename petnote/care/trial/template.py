"""Build the synthetic trial template with the ordinary record services.

Every row is created through the same forms and services a person would use, so
payloads, nutrition, stock bindings, routine links, revisions and audit rows match
real records. The rows are serialized and the transaction is rolled back; nothing
from this build stays in the database. Values are synthetic and contain no data
about real people or animals.
"""
import gzip
import json
import random
import uuid
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch
from zoneinfo import ZoneInfo

from django.contrib.auth import get_user_model
from django.core.serializers.json import DjangoJSONEncoder
from django.db import transaction
from django.utils import timezone

from care import services
from care.forms import RecordForm, RoomForm, RoutineForm
from care.models import (
    ActionReceipt,
    Activity,
    ActivityRevision,
    AuditEvent,
    AutomaticRecordRule,
    CareCadence,
    Invitation,
    Membership,
    ModuleConfigVersion,
    ModuleGroup,
    ModuleSetting,
    NoticeDismissal,
    Product,
    RecordPreset,
    Room,
    Routine,
    RoutineItem,
    RoutineRun,
    RoutineVersion,
)
from care.modules import MODULES
from care.services.presets import PresetForm, save_preset

FIXTURE = Path(__file__).resolve().parent.parent / "data" / "trial_template.json.gz"
FORMAT = 1
DAYS = 62  # 이번 달과 지난 달을 비교할 수 있는 길이
TZ = ZoneInfo("Asia/Seoul")
CO_CARERS = ("하린", "도윤")
# Copy order: every foreign key points at a model listed earlier. Creation revisions are
# derived from each copied record, and per-record audit rows are not copied (nothing reads them).
MODELS = (Room, Membership, ModuleSetting, ModuleConfigVersion, ModuleGroup, Product, RecordPreset,
          Routine, RoutineItem, RoutineVersion, Activity, RoutineRun, CareCadence, AuditEvent)
NOT_COPIED = (Invitation, NoticeDismissal, AutomaticRecordRule, ActionReceipt)
DERIVED_AUDIT = "activity.created"
UNSTORED = {Activity: ("client_key", "fingerprint"), Membership: ("guest_key",)}


class _Rollback(Exception):
    pass


class _Clock:
    """A settable clock: each record is stamped a moment after its own time, as if entered then."""

    def __init__(self, value):
        self.value, self.ticks = value, 0

    def __call__(self):
        self.ticks += 1
        return self.value + timedelta(microseconds=self.ticks)


class _Pet:
    """Helpers bound to one synthetic room while the template is generated."""

    def __init__(self, base, rng, room, owner, carers, clock):
        self.base, self.rng, self.room, self.owner, self.carers, self.clock = base, rng, room, owner, carers, clock
        self.routine_items = {}
        self.end = datetime.combine(base, time(23, 50), TZ)

    def at(self, ago, hour, minute=0, jitter=0):
        shift = self.rng.randint(-jitter, jitter) if jitter else 0
        moment = datetime.combine(self.base - timedelta(days=ago), time(hour, minute), TZ) + timedelta(minutes=shift)
        return moment

    def who(self, shared=0.4):
        return self.rng.choice(self.carers) if self.rng.random() < shared else self.owner

    def record(self, module, moment, member=None, simple=False, routine=None, **fields):
        member = member or self.owner
        data = {"client_key": str(uuid.uuid4()), "status": "done", "occurred_at": moment.strftime("%Y-%m-%dT%H:%M"), "note": ""}
        from care.demo_fixtures import SAMPLE_FIELDS
        data.update(SAMPLE_FIELDS[module])
        data.update({k: str(v) for k, v in fields.items() if v is not None})
        if routine:
            data.update(routine_item=str(self.routine_items[routine].pk), routine_date=moment.date().isoformat())
        # Entered right after the activity ends; planned visits are entered the evening before.
        ends = moment + timedelta(minutes=int(fields.get("minutes") or 0) + 2)
        self.clock.value = ends if moment < self.end else self.end - timedelta(days=1)
        form = RecordForm(data, room=self.room, module=module, member=member, simple=simple)
        if not form.is_valid():
            raise ValueError(f"{self.room.name} {module}: {form.errors.as_json()}")
        return services.save_activity(member, module, form)[0]

    def preset(self, module, title, **data):
        form = PresetForm({"title": title, "active": "on", "is_default": "on", **data}, member=self.owner, module=module)
        if not form.is_valid():
            raise ValueError(f"{module} preset: {form.errors.as_json()}")
        return save_preset(self.owner, module, form)

    def routine(self, key, name, at, module, preset=None, start=14):
        form = RoutineForm({"name": name, "at": at, "weekdays": [str(n) for n in range(7)], "modules": [module], "active": "on",
                            "start_date": (self.base - timedelta(days=start)).isoformat(), "preset": str(preset.pk) if preset else ""},
                           room=self.room, visible_keys=list(MODULES))
        if not form.is_valid():
            raise ValueError(f"routine {name}: {form.errors.as_json()}")
        routine = services.save_routine(self.owner, form)
        routine.versions.update(effective_on=self.base - timedelta(days=start))
        self.routine_items[key] = routine.items.get(active=True)

    def cadence(self, module, field, value, title, interval, first_due_ago):
        CareCadence.objects.create(room=self.room, module=module, variant_field=field, variant_value=value, title=title,
                                   interval=interval, unit="days", first_due=self.base - timedelta(days=first_due_ago))


def _room(owner_user, carers, name, species, breed, subspecies, sex, birth, enabled, pinned, now):
    form = RoomForm({"name": name, "species": species, "breed_key": breed, "subspecies": subspecies, "maturity": "adult",
                     "sex": sex, "birth_date": birth, "timezone": "Asia/Seoul", "use_defaults": "on"})
    if not form.is_valid():
        raise ValueError(form.errors.as_json())
    room = services.create_room(owner_user, form)
    owner = room.members.get(role="owner")
    members = [Membership.objects.create(room=room, guest_key=uuid.uuid4(), display_name=n, role="guest") for n in carers]
    order = enabled + [k for k in MODULES if k not in enabled]
    services.update_modules(owner, enabled, order, room.settings_version, pinned)
    # The modules were in use for the whole synthetic history.
    room.module_versions.update(effective_at=now - timedelta(days=DAYS + 5))
    return room, owner, members


def _dog(pet):
    r = pet.rng
    food = Product.objects.create(room=pet.room, name="연어 사료", category="meal", energy=Decimal(360), energy_basis="100g",
                                  stock_item="강아지 사료", stock_unit="g", source="체험용 예시 값")
    snack = Product.objects.create(room=pet.room, name="닭가슴살 간식", category="treat", energy=Decimal(330), energy_basis="100g",
                                   stock_item="강아지 간식", stock_unit="g", source="체험용 예시 값")
    pet.record("inventory", pet.at(DAYS - 1, 6, 50), item=food.stock_item, movement="set", quantity="2", unit="kg", minimum="0.4")
    pet.record("inventory", pet.at(DAYS - 1, 6, 55), item=snack.stock_item, movement="set", quantity="500", unit="g", minimum="50")
    # 3.2kg 몰티즈: 하루 사료 약 64g(두 끼), 물 약 180~200ml. 기록 시각은 매일 비슷하게 흔들린다.
    meal = pet.preset("meal", "아침 사료 32g", product=str(food.pk), quantity="32", unit="g")
    pet.preset("treat", "간식 5g", product=str(snack.pk), quantity="5", unit="g")
    pet.preset("water", "물 교체", kind="replace", unit="ml")
    pet.preset("drink", "음수량 50mL", amount="50", unit="ml")
    pet.preset("hygiene", "양치", task="teeth")
    pet.preset("cleaning", "방석 세탁", target="bedding", task="방석·담요 세탁")
    pet.routine("meal", "아침 급여", "07:40", "meal", meal)
    pet.routine("walk", "저녁 산책", "19:30", "walk")
    pet.routine("teeth", "양치", "21:30", "hygiene")
    for ago in range(DAYS - 1, -1, -1):
        linked = ago <= 14
        if ago in (32, 3):
            pet.record("inventory", pet.at(ago, 7, 0), item=food.stock_item, movement="in", quantity="2", unit="kg", minimum="0.4")
            pet.record("expense", pet.at(ago, 7, 5), item="사료 2kg", amount="42000", currency="KRW", category="food")
        if ago == 30:
            pet.record("inventory", pet.at(ago, 7, 10), item=snack.stock_item, movement="in", quantity="500", unit="g", minimum="50")
        for hour, minute, routine in ((7, 40, "meal" if linked else None), (18, 30, None)):
            amount = r.choice((30, 32, 32, 32, 34))
            eaten = amount if r.random() < 0.85 else amount - r.choice((2, 4))
            if ago == 9 and hour == 7:
                eaten = amount - 12
            pet.record("meal", pet.at(ago, hour, minute, 8), pet.who(0.45), routine=routine,
                       product=food.pk, quantity=amount, unit="g", consumed=eaten)
        pet.record("water", pet.at(ago, 8, 0, 10), pet.who(), kind="replace", amount="", container="거실 물그릇")
        pet.record("drink", pet.at(ago, 21, 0, 10), amount=r.randrange(180, 201, 10), unit="ml", container="거실 물그릇")
        minutes = r.randrange(20, 36, 5)
        pet.record("walk", pet.at(ago, 7, 0, 10), pet.who(0.5), minutes=minutes, distance=round(minutes * r.uniform(0.045, 0.055), 1), distance_unit="km")
        if ago % 7 != 4:  # 비 오는 날 하루쯤은 저녁 산책을 건너뛴다.
            minutes = r.randrange(30, 46, 5)
            pet.record("walk", pet.at(ago, 19, 30, 10), pet.who(0.5), routine="walk" if linked else None,
                       minutes=minutes, distance=round(minutes * r.uniform(0.045, 0.055), 1), distance_unit="km")
        # 간식은 하루 두 번 5g씩: 훈련 보상과 저녁 간식.
        pet.record("treat", pet.at(ago, 15, 30, 8), pet.who(), product=snack.pk, quantity=5, unit="g", consumed=5, reason="훈련 보상")
        pet.record("treat", pet.at(ago, 20, 10, 10), pet.who(), product=snack.pk, quantity=5, unit="g", consumed=5, reason="저녁 간식")
        if ago % 4 == 1 or ago == 0:
            weight = 3.24 + r.uniform(-0.02, 0.02)
            pet.record("weight", pet.at(ago, 9, 0, 10), weight=f"{weight:.2f}", unit="kg", bcs="5", bcs_by="guardian")
        if ago % 3 != 2:
            pet.record("play", pet.at(ago, 16, 0, 8), pet.who(0.6), kind=r.choice(("공놀이", "터그놀이", "노즈워크")),
                       minutes=r.randrange(10, 21, 5), reaction=r.choice(("engaged", "engaged", "neutral")))
        if ago % 3 == 0:
            attempts = r.randint(8, 10)
            pet.record("training", pet.at(ago, 17, 0, 10), skill=r.choice(("앉아", "기다려", "손")), minutes=r.choice((5, 8, 10)),
                       attempts=attempts, successes=min(attempts, r.randint(5, 7) + (DAYS - 1 - ago) // 20))
        if ago % 2 == 0:
            pet.record("hygiene", pet.at(ago, 21, 30, 10), routine="teeth" if linked else None,
                       task="teeth", detail="양치 완료")
        if r.random() < 0.7:
            pet.record("sleep", pet.at(ago, 13, 0, 8), kind="rest", minutes=r.randrange(60, 106, 15), quality="방석에서 낮잠")
        if ago % 7 == 6:
            pet.record("cleaning", pet.at(ago, 10, 30, 20), pet.who(0.5), target="bedding", task="방석·담요 세탁")
    for ago, detail in ((48, "목욕"), (34, "목욕 후 털 말림"), (20, "목욕 후 털 말림"), (6, "목욕")):
        pet.record("hygiene", pet.at(ago, 11, 0), task="bath", detail=detail)
    for ago in (43, 13):
        pet.record("hygiene", pet.at(ago, 10, 0), task="nail", detail="발톱 정리")
    for ago in (55, 25):
        pet.record("medication", pet.at(ago, 9, 0), medicine="심장사상충 예방약", dose="1", unit="tablet", result="given", instruction="한 달에 한 번")
    pet.record("veterinary", pet.at(20, 15, 0), kind="checkup", clinic="동물병원", detail="정기 검진, 이상 없음. 지금 체중 유지 권장")
    pet.record("veterinary", pet.at(-6, 11, 0), status="planned", kind="vaccine", clinic="동물병원", detail="종합백신 추가접종")
    pet.record("observation", pet.at(18, 19, 50), simple=True, category="behavior", condition="different", detail="산책 중 다른 강아지를 보고 많이 짖었어요.")
    pet.record("observation", pet.at(9, 8, 10), simple=True, category="appetite", condition="usual", detail="아침밥을 조금 남겼는데 저녁은 다 먹었어요.")
    pet.record("observation", pet.at(3, 20, 30), pet.carers[0], simple=True, category="food_change", condition="usual", detail="간식을 오리 육포로 바꿨어요. 잘 먹어요.")
    pet.record("expense", pet.at(20, 16, 0), item="정기 검진", amount="35000", currency="KRW", category="medical")
    pet.record("expense", pet.at(6, 12, 0), item="목욕용품", amount="18000", currency="KRW", category="supplies")
    pet.cadence("hygiene", "task", "teeth", "양치 확인", 2, 1)
    pet.cadence("hygiene", "task", "bath", "목욕", 14, -8)


def _cat(pet):
    r = pet.rng
    food = Product.objects.create(room=pet.room, name="고양이 건사료", category="meal", energy=Decimal(390), energy_basis="100g",
                                  stock_item="고양이 사료", stock_unit="g", source="체험용 예시 값")
    snack = Product.objects.create(room=pet.room, name="참치 간식", category="treat", energy=Decimal(300), energy_basis="100g",
                                   stock_item="고양이 간식", stock_unit="g", source="체험용 예시 값")
    pet.record("inventory", pet.at(DAYS - 1, 6, 50), item=food.stock_item, movement="set", quantity="1.5", unit="kg", minimum="0.3")
    pet.record("inventory", pet.at(DAYS - 1, 6, 55), item=snack.stock_item, movement="set", quantity="150", unit="g", minimum="30")
    pet.record("inventory", pet.at(DAYS - 1, 7, 0), item="고양이 모래", movement="set", quantity="10", unit="kg", minimum="2")
    morning = pet.preset("meal", "아침 사료 30g", product=str(food.pk), quantity="30", unit="g")
    pet.preset("treat", "간식 4g", product=str(snack.pk), quantity="4", unit="g")
    pet.preset("water", "물 교체", kind="replace", unit="ml")
    pet.preset("drink", "음수량 30mL", amount="30", unit="ml")
    pet.preset("cleaning", "모래 정리", target="toilet", task="모래 정리")
    pet.routine("meal", "아침 급여", "07:30", "meal", morning)
    pet.routine("dinner", "저녁 급여", "19:00", "meal")
    pet.routine("litter", "화장실 청소", "22:30", "cleaning")
    for ago in range(DAYS - 1, -1, -1):
        linked = ago <= 14
        if ago in (40, 16):
            pet.record("inventory", pet.at(ago, 7, 0), item=food.stock_item, movement="in", quantity="1.5", unit="kg", minimum="0.3")
            pet.record("expense", pet.at(ago, 7, 5), item="사료 1.5kg", amount="36000", currency="KRW", category="food")
        if ago in (38, 17):
            pet.record("inventory", pet.at(ago, 10, 0), item="고양이 모래", movement="in", quantity="10", unit="kg", minimum="2")
            pet.record("expense", pet.at(ago, 10, 5), item="고양이 모래 10kg", amount="18000", currency="KRW", category="supplies")
        if ago == 30:
            pet.record("inventory", pet.at(ago, 7, 10), item=snack.stock_item, movement="in", quantity="150", unit="g", minimum="30")
        for hour, minute, routine in ((7, 30, "meal" if linked else None), (19, 0, "dinner" if linked else None)):
            amount = r.choice((28, 30, 30, 32))
            eaten = amount if r.random() < 0.8 else amount - r.choice((2, 4))
            pet.record("meal", pet.at(ago, hour, minute, 8), pet.who(0.4), routine=routine,
                       product=food.pk, quantity=amount, unit="g", consumed=eaten)
        pet.record("water", pet.at(ago, 8, 0, 10), pet.who(), kind="replace", amount="", container="정수기 급수대")
        # 4.2kg 건사료 고양이: 하루 약 180~200ml. 11일 전에는 덜 마셔서 메모를 남겼다.
        drank = 120 if ago == 11 else r.randrange(180, 201, 10)
        pet.record("drink", pet.at(ago, 22, 0, 10), amount=drank, unit="ml", container="정수기 급수대")
        pet.record("cleaning", pet.at(ago, 22, 30, 10), pet.who(0.5), routine="litter" if linked else None,
                   target="toilet", task="모래 정리")
        if ago % 7 == 3:
            pet.record("cleaning", pet.at(ago, 11, 0, 20), target="toilet", task="모래 전체 교체")
            pet.record("inventory", pet.at(ago, 11, 10), item="고양이 모래", movement="out", quantity="3", unit="kg", minimum="2")
        if ago % 2 == 0:
            pet.record("treat", pet.at(ago, 20, 0, 8), pet.who(), product=snack.pk, quantity=4, unit="g", consumed=4, reason="놀이 후")
        if ago % 4 != 3:
            pet.record("play", pet.at(ago, 21, 0, 8), pet.who(0.6), kind=r.choice(("낚싯대 장난감", "레이저 놀이", "공 굴리기")),
                       minutes=15, reaction=r.choice(("engaged", "engaged", "neutral")))
        pet.record("sleep", pet.at(ago, 13, 30, 8), kind="sleep", minutes=r.randrange(90, 151, 15), quality="창가에서 낮잠")
        if ago % 5 == 2:
            weight = 4.18 + r.uniform(-0.03, 0.03)
            pet.record("weight", pet.at(ago, 9, 30, 10), weight=f"{weight:.2f}", unit="kg", bcs="5", bcs_by="guardian")
        if ago % 3 == 1:
            pet.record("hygiene", pet.at(ago, 21, 0, 10), pet.who(0.5), task="brush", detail="빗질")
    for ago in (56, 26):
        pet.record("medication", pet.at(ago, 20, 0), medicine="외부기생충 예방약", dose="1", unit="dose", result="given", instruction="한 달에 한 번, 목덜미에 바름")
    pet.record("veterinary", pet.at(22, 14, 0), kind="vaccine", clinic="동물병원", detail="종합백신 추가접종")
    pet.record("observation", pet.at(15, 10, 0), simple=True, category="behavior", condition="usual", detail="창밖 새를 오래 구경해요.")
    pet.record("observation", pet.at(11, 22, 10), simple=True, category="other", condition="different", detail="물을 평소보다 덜 마셨어요. 급수대를 씻어 줬어요.")
    pet.record("observation", pet.at(4, 21, 30), pet.carers[1], simple=True, category="skin", condition="usual", detail="빗질할 때 털이 조금 빠져요.")
    pet.record("expense", pet.at(22, 14, 30), item="예방접종", amount="45000", currency="KRW", category="medical")
    pet.cadence("cleaning", "target", "toilet", "모래 전체 교체", 7, 4)


def _bird(pet):
    r = pet.rng
    food = Product.objects.create(room=pet.room, name="앵무새 펠릿", category="meal", energy=Decimal(370), energy_basis="100g",
                                  stock_item="앵무새 펠릿", stock_unit="g", source="체험용 예시 값")
    pet.record("inventory", pet.at(DAYS - 1, 6, 50), item=food.stock_item, movement="set", quantity="400", unit="g", minimum="100")
    meal = pet.preset("meal", "펠릿 14g", product=str(food.pk), quantity="14", unit="g")
    pet.preset("water", "물 교체", kind="replace", unit="ml")
    pet.preset("drink", "음수량 5mL", amount="5", unit="ml")
    pet.preset("cleaning", "케이지 바닥 정리", target="cage", task="바닥 종이 교체")
    pet.routine("meal", "아침 펠릿", "08:00", "meal", meal)
    pet.routine("climate", "온도·습도 확인", "10:00", "environment")
    pet.routine("out", "케이지 밖 놀이", "15:00", "play")
    for ago in range(DAYS - 1, -1, -1):
        linked = ago <= 14
        if ago in (40, 12):
            pet.record("inventory", pet.at(ago, 7, 0), item=food.stock_item, movement="in", quantity="500", unit="g", minimum="100")
        amount = r.choice((13, 14, 14, 14))
        eaten = amount if r.random() < 0.8 else amount - 1
        pet.record("meal", pet.at(ago, 8, 0, 8), pet.who(0.4), routine="meal" if linked else None,
                   product=food.pk, quantity=amount, unit="g", consumed=eaten)
        pet.record("water", pet.at(ago, 8, 10, 10), pet.who(), kind="replace", amount="", container="급수기")
        pet.record("environment", pet.at(ago, 10, 0, 10), routine="climate" if linked else None,
                   metric="temperature", value=f"{r.uniform(24.5, 26.5):.1f}", unit="C", location="케이지 옆")
        pet.record("environment", pet.at(ago, 10, 5, 10), metric="humidity", value=str(r.randrange(48, 59)), unit="percent", location="케이지 옆")
        if ago % 6 != 5:
            pet.record("play", pet.at(ago, 15, 0, 8), pet.who(0.5), routine="out" if linked else None,
                       kind=r.choice(("케이지 밖 놀이", "횃대 놀이", "장난감 놀이")), minutes=r.randrange(20, 41, 5),
                       reaction=r.choice(("engaged", "engaged", "neutral")))
        pet.record("sleep", pet.at(ago, 20, 0, 8), kind="sleep", minutes=r.randrange(600, 691, 30), quality="커버 덮고 잠")
        if ago % 3 == 0:
            weight = 89 + r.uniform(-0.8, 0.8)
            pet.record("weight", pet.at(ago, 9, 0, 10), weight=f"{weight:.0f}", unit="g")
        if ago % 2 == 1:
            attempts = r.randint(6, 10)
            pet.record("training", pet.at(ago, 16, 0, 30), skill=r.choice(("스텝업", "이름 부르면 오기")), minutes=10,
                       attempts=attempts, successes=min(attempts, r.randint(3, 6) + (DAYS - 1 - ago) // 16))
        if ago % 2 == 0:
            pet.record("cleaning", pet.at(ago, 9, 30, 20), pet.who(0.5), target="cage", task="바닥 종이 교체")
        if ago % 7 == 5:
            pet.record("cleaning", pet.at(ago, 11, 0, 20), target="cage", task="케이지 전체 청소")
        if 8 <= ago <= 12:
            pet.record("shedding", pet.at(ago, 19, 0, 30), simple=True, kind="feather", detail="깃털이 조금씩 빠져요")
    pet.record("veterinary", pet.at(17, 14, 0), kind="checkup", clinic="조류 진료 병원", detail="부리·발톱 검사, 이상 없음")
    pet.record("observation", pet.at(17, 18, 0), simple=True, category="energy", condition="usual", detail="병원 다녀와서도 잘 놀았어요.")
    pet.record("observation", pet.at(8, 19, 30), simple=True, category="behavior", condition="different", detail="깃털 다듬는 시간이 늘었어요.")
    pet.record("observation", pet.at(2, 9, 0), pet.carers[0], simple=True, category="energy", condition="usual", detail="아침에 노래를 많이 불러요.")
    pet.cadence("cleaning", "target", "cage", "케이지 전체 청소", 7, 2)


PETS = (
    ("강아지", "dog", "dog-maltese", "", "female", "2022-04-12",
     ["meal", "treat", "water", "drink", "walk", "weight", "play", "training", "hygiene", "cleaning", "sleep", "observation", "medication", "veterinary", "inventory", "expense"],
     ["meal", "treat", "water", "drink", "walk", "weight"], _dog),
    ("고양이", "cat", "cat-korean-shorthair", "", "male", "2021-09-03",
     ["meal", "treat", "water", "drink", "weight", "cleaning", "play", "sleep", "hygiene", "observation", "medication", "veterinary", "inventory", "expense"],
     ["meal", "water", "drink", "play", "weight", "cleaning"], _cat),
    ("앵무새", "bird", "", "왕관앵무", "male", "2023-06-20",
     ["meal", "water", "drink", "weight", "environment", "play", "training", "sleep", "cleaning", "observation", "shedding", "veterinary", "inventory"],
     ["meal", "water", "drink", "weight", "environment", "play"], _bird),
)


def _serialize(rooms):
    ids = [room.pk for room in rooms]
    scopes = {
        Room: {"pk__in": ids}, ActivityRevision: {"activity__room_id__in": ids}, RoutineItem: {"routine__room_id__in": ids},
        RoutineVersion: {"routine__room_id__in": ids}, RoutineRun: {"item__routine__room_id__in": ids},
    }
    revisions = ActivityRevision.objects.filter(activity__room_id__in=ids)
    if revisions.exclude(reason="기록 생성").exists() or revisions.count() != Activity.objects.filter(room_id__in=ids).count():
        raise ValueError("Template records must carry exactly one creation revision.")
    for model in NOT_COPIED:
        if model.objects.filter(**({"member__room_id__in": ids} if model is NoticeDismissal else {"room_id__in": ids})).exists():
            raise ValueError(f"{model.__name__} rows are not part of the trial template.")
    tables = []
    for model in MODELS:
        rows = []
        query = model.objects.filter(**scopes.get(model, {"room_id__in": ids}))
        if model is AuditEvent:
            query = query.exclude(action=DERIVED_AUDIT)
        for obj in query.order_by("pk"):
            row = {field.attname: getattr(obj, field.attname) for field in model._meta.concrete_fields}
            # Identity and request keys are issued fresh for every copy; none is stored here.
            for name in UNSTORED.get(model, ()):
                row[name] = None if name != "fingerprint" else ""
            rows.append(row)
        tables.append({"model": model._meta.label_lower, "rows": rows})
    return tables


def build(base_day=None, seed=20261216):
    """Generate the template rows; the database is left unchanged."""
    base = base_day or timezone.localdate()
    clock = _Clock(datetime.combine(base - timedelta(days=DAYS + 1), time(8), TZ))
    result = {}
    with patch("django.utils.timezone.now", side_effect=clock):
        try:
            with transaction.atomic():
                # Never persisted; the prefix differs from real trial accounts.
                user = get_user_model().objects.create_user(username="template_" + uuid.uuid4().hex[:12], first_name="체험")
                rooms = []
                for index, (name, species, breed, sub, sex, birth, enabled, pinned, fill) in enumerate(PETS):
                    clock.value = datetime.combine(base - timedelta(days=DAYS + 1), time(8 + index), TZ)
                    room, owner, carers = _room(user, CO_CARERS, name, species, breed, sub, sex, birth, enabled, pinned, clock())
                    fill(_Pet(base, random.Random(seed + index), room, owner, carers, clock))
                    rooms.append(room)
                result.update(format=FORMAT, base_day=base.isoformat(), owner_user=user.pk, tables=_serialize(rooms))
                raise _Rollback()
        except _Rollback:
            pass
    return result


def write(data, path=FIXTURE):
    raw = json.dumps(data, cls=DjangoJSONEncoder, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
    path.parent.mkdir(parents=True, exist_ok=True)
    # A fixed mtime keeps the compressed file byte-identical for identical content.
    with path.open("wb") as handle, gzip.GzipFile(filename="", mode="wb", fileobj=handle, mtime=0) as out:
        out.write(raw)


def counts(data):
    return {table["model"]: len(table["rows"]) for table in data["tables"]}


def base_day(data):
    return date.fromisoformat(data["base_day"])
