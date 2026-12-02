"""Local, versioned breed catalogue. Reference ranges are not individual targets."""
import json
from decimal import Decimal, InvalidOperation
from functools import lru_cache
from pathlib import Path

SPECIAL = (("", "나중에 선택"), ("mixed", "믹스 / Mixed breed"), ("unknown", "품종 미상 / Unknown"), ("custom", "목록에 없음 · 직접 입력"))
SIZE_LABELS = {"small": "소형", "medium": "중형", "large": "대형"}


@lru_cache(maxsize=1)
def catalogue():
    data = json.loads((Path(__file__).parent / "data/breeds.json").read_text(encoding="utf-8"))
    rows = data["breeds"]
    if len({row["key"] for row in rows}) != len(rows):
        raise ValueError("Duplicate breed keys")
    return {row["key"]: row for row in rows}


def _weight_groups(weights, sex):
    if sex in ("male", "female") and sex in weights:
        return [sex]
    if "all" in weights:
        return ["all"]
    if sex not in ("male", "female") and "male" in weights and "female" in weights:
        return ["male", "female"]
    return []


def weight_range(breed, sex=""):
    ref = breed.get("reference") or {}
    weights = ref.get("weights", {})
    groups = _weight_groups(weights, sex)
    if not groups or ref.get("unit") not in ("lb", "kg"):
        return None
    factor = Decimal("0.45359237") if ref["unit"] == "lb" else Decimal(1)
    pairs = [weights[group] for group in groups]
    if any(len(pair) != 2 or not 0 < pair[0] < pair[1] for pair in pairs):
        return None
    if len(pairs) == 2 and max(p[0] for p in pairs) > min(p[1] for p in pairs):
        return None
    return min(Decimal(str(p[0])) for p in pairs) * factor, max(Decimal(str(p[1])) for p in pairs) * factor


def _dog_size(kg):
    if kg < 10:
        return "small"
    return "medium" if kg < 25 else "large"


def suggest_size(breed, sex=""):
    if not breed or breed["species"] not in ("dog", "cat"):
        return ""
    if breed.get("frame") in SIZE_LABELS and breed.get("frame_url", "").startswith("https://"):
        return breed["frame"]
    if breed["species"] == "dog":
        interval = weight_range(breed, sex)
        if interval and _dog_size(interval[0]) == _dog_size(interval[1]):
            return _dog_size(interval[0])
    return ""


def choices():
    return list(SPECIAL) + [(b["key"], b["ko"] + " · " + b["en"]) for b in sorted(catalogue().values(), key=lambda b: (b["species"], b["ko"]))]


@lru_cache(maxsize=1)
def _picker_rows():
    # Catalogue data ships with the process. Compute weight-based classifications once per release.
    return tuple((b["key"], b["species"], b["ko"], b["en"], tuple(b.get("aliases", ())), tuple(b.get("former_ko", ())),
                  tuple((sex, suggest_size(b, sex)) for sex in ("", "male", "female")))
                 for b in catalogue().values())


def picker_data():
    rows = []
    for key, species, ko, en, aliases, former_ko, sizes in _picker_rows():
        row = {"key": key, "species": species, "ko": ko, "en": en, "aliases": list(aliases), "sizes": dict(sizes)}
        if former_ko:
            row["former_ko"] = list(former_ko)
        rows.append(row)
    return rows


def _cat_frame_guide(size):
    if size not in SIZE_LABELS:
        return None
    small = size == "small"
    return {"group_label": "소형 성묘" if small else "중·대형 성묘", "low_kg": 3 if small else 4,
            "high_kg": 4 if small else 6, "source": "국립축산과학원 반려묘 건강 기본상식",
            "url": "https://www.nias.go.kr/companion/new_petBoard.do?cmCode=M210902151942433", "checked": "2026-12-02"}


def reference_for(room, latest_weight=None):
    breed = catalogue().get(getattr(room, "breed_key", ""))
    result = {"available": False, "observation": None, "frame_guide": None, "frame_classification": None, "breed": None,
              "message": "등록한 정보에 맞는 품종 체중 자료가 없어요. 내 기록 중앙값과 최근 측정값을 확인해 보세요."}
    frame = SIZE_LABELS.get(getattr(room, "size", ""))
    if room.species in ("dog", "cat") and frame:
        result.update(frame_label=frame, frame_origin_label="품종 자료에서 제안" if getattr(room, "size_origin", "") == "auto" else "직접 선택")
        result["message"] = f"등록한 {frame} 체격만으로 비교할 수 있는 체중 자료가 없어요. 내 기록 중앙값과 최근 측정값을 확인해 보세요."
    if (frame and getattr(room, "maturity", "") == "adult"
            and (not breed or (breed["species"] == room.species and not breed.get("reference")))):
        if room.species == "cat":
            result["frame_guide"] = _cat_frame_guide(room.size)
            result["message"] = "품종별 자료가 없어 등록한 체격에 해당하는 국내 안내를 표시해요."
        elif room.species == "dog":
            band = {"small": "10 kg 미만", "medium": "10 kg 이상 25 kg 미만", "large": "25 kg 이상"}[room.size]
            result["frame_classification"] = {
                "band": band, "source": "국립축산과학원 반려견 소개 · 미국수의학협회 자료",
                "url": "https://www.nias.go.kr/companion/new_petBoard.do?cmCode=M170718155128718",
            }
            result["message"] = "이 체격에 해당하는 성견들의 실측 평균·중앙값은 확인된 자료가 없어요."
    if not breed or breed["species"] != room.species:
        return result
    result["breed"] = {field: breed[field] for field in ("key", "ko", "en", "species")}
    if getattr(room, "maturity", "") != "adult":
        result["message"] = "이 자료는 성체 기준이에요. 성장 중이거나 성장 상태를 모르면 내 체중 기록의 변화를 확인해 주세요."
        return result
    sex = getattr(room, "sex", "")
    observation = breed.get("observation")
    if observation and (observation.get("sex") in (None, "", "all") or observation["sex"] == sex):
        result["observation"] = {**observation, "statistic_label": {"mean": "평균", "median": "중앙값"}[observation["statistic"]]}
    interval = weight_range(breed, sex)
    if not interval:
        weights = (breed.get("reference") or {}).get("weights", {})
        if result["frame_guide"] or result["frame_classification"]:
            return result
        if set(weights) in ({"male"}, {"female"}):
            published_sex = "수컷" if "male" in weights else "암컷"
            result["message"] = f"이 품종의 자료에는 {published_sex}의 성체 체중 범위만 실려 있어요."
        elif sex not in ("male", "female") and weights:
            result["message"] = "수컷과 암컷의 범위가 달라요. 프로필에서 성별을 선택하면 해당 범위를 볼 수 있어요."
        else:
            result["message"] = "이 품종과 성별에 맞는 성체 체중 범위 자료가 아직 없어요."
        return result
    ref = breed["reference"]
    groups = _weight_groups(ref["weights"], sex)
    labels = {"male": "수컷", "female": "암컷", "all": "암수 공통 자료"}
    low, high = interval
    result.update(available=True, source=ref["source"], url=ref["url"], checked=ref["checked"], kind=ref["kind"],
                  region_label="국내 자료" if ref.get("region") == "KR" else "해외 자료",
                  low=round(low, 3), high=round(high, 3),
                  sex_label=labels[groups[0]] if len(groups) == 1 else "성별 미상 · 암수 자료를 합친 범위",
                  message="품종 안내에 실린 범위예요. 연구에서 측정한 평균이나 중앙값은 표본 수와 함께 따로 표시해요.")
    if latest_weight:
        kg = Decimal(str(latest_weight["value"]))
        result.update(value=round(kg, 3), date=latest_weight["date"],
                      position="참고 범위 안" if low <= kg <= high else "참고 범위보다 아래" if kg < low else "참고 범위보다 위")
    return result


def assessed_weight_reference(room, kg, score, assessor, measured_on, *, today, adult_at_visit=None):
    """AAHA table 2. Use a single vet-assessed adult visit and its own weight."""
    if (room.species not in ("dog", "cat") or room.maturity != "adult" or adult_at_visit != "yes"
            or assessor != "vet" or not measured_on or measured_on > today
            or (room.birth_date and measured_on < room.birth_date)):
        return None
    fat_percent = {6: (25, 29), 7: (30, 34), 8: (35, 39)}.get(score)
    if not fat_percent:
        return None
    try:
        weight = Decimal(str(kg))
    except (ValueError, InvalidOperation):
        return None
    if not weight.is_finite() or weight <= 0:
        return None
    # The guideline assumes lean mass is 80% of reference weight.
    low = weight * (100 - fat_percent[1]) / 80
    high = weight * (100 - fat_percent[0]) / 80
    return {"low": round(low, 1), "high": round(high, 1), "source": "미국동물병원협회(AAHA) 영양·체중 관리 지침 표 2",
            "url": "https://www.aaha.org/resources/2021-aaha-nutrition-and-weight-management-guidelines/screening-evaluation/"}
