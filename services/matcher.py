"""output/dataset/의 검증 완료 사례들과 현재 분석 대상 기업을 비교해
가장 유사한 과거 사례 Top3를 찾는다.

LLM은 호출하지 않는다. 모든 비교와 점수 계산은 순수 Python 코드로만
수행한다 (CLAUDE.md 핵심 원칙: 판단은 항상 코드 로직이 내린다).
"""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path
from typing import Any

from config import DATASET_DIR
from services import storage_service

TAG_MATCH_SCORE = 30
DISCLOSURE_TYPE_MATCH_SCORE = 8
ORDER_MATCH_SCORE = 20
DENSITY_MATCH_SCORE = 10
DENSITY_WINDOW_DAYS = 90
TOP_N = 3
MIN_SIMILARITY_SCORE = 40  # 이 점수(rawScore) 미만인 사례는 "유사 사례"로 보지 않고 제외한다

# Top3를 고를 때, 이미 선택된 사례와 일치태그 구성이 완전히 같은(=태그
# 관점에서 사실상 중복인) 사례가 최상위 후보로 나오면, 다음으로 일치태그
# 구성이 다른(다양성 있는) 후보의 rawScore와 비교한다. 그 차이가 이 값
# 미만이면(=유사도가 비슷하면) 다양성 있는 후보를 대신 선택하고, 이
# 값 이상이면(=유사도 차이가 크면) 그냥 점수 높은 쪽을 그대로 쓴다.
# TAG_MATCH_SCORE(태그 1개 차이)만큼을 "비슷한 유사도"의 기준으로 삼는다.
DIVERSITY_SCORE_MARGIN = TAG_MATCH_SCORE


def findSimilarCases(currentData: dict[str, Any], dataset_dir: Path = DATASET_DIR) -> list[dict[str, Any]]:
    """output/dataset/의 과거 사례들 중 currentData와 가장 유사한 Top3를 반환한다.

    비교/정렬 로직 (계산식 자체는 변경하지 않음):
    - rawScore = tagScore + typeScore + sequenceBonus + clusterBonus
      (cap을 적용하지 않은 실제 점수 그대로 사용한다. 예: 106, 126도
      그대로 유지되며 100으로 잘리지 않는다)
    - rawScore가 MIN_SIMILARITY_SCORE 미만인 사례는 애초에 "유사 사례"가
      아니므로 후보에서 제외한다. 임계값을 넘는 사례가 하나도 없으면 빈
      리스트를 반환한다(reporter.py가 이 경우 "유사 사례 없음" 분기를 탄다).
    - 정렬 우선순위: ①rawScore 내림차순 ②sequenceBonus(순서일치) 내림차순
      ③clusterBonus(공시 집중도) 내림차순 ④결과발생일 내림차순(최근 사례
      우선) ⑤종목코드.
    - 정렬 후 Top3를 뽑을 때는 _select_diverse_top_n()으로 같은 일치태그
      구성이 반복되지 않도록 다양성을 반영한다 (동일 종목코드는 항상
      제외 - 아래 참고).

    rawScore/sequenceBonus/clusterBonus는 정렬/임계값 판정에만 쓰는 내부
    전용 값이라, 반환 직전에 결과에서 제거한다 - 호출자(reporter.py 등)가
    따로 걸러내지 않아도 숫자 점수가 사용자에게 노출되지 않는다.

    각 항목에는 "datasetPath"(이 사례를 실제로 채점한 JSON 파일의 경로)
    가 포함된다. 같은 종목코드로 여러 시점의 사례가 존재할 수 있으므로,
    reporter.py는 종목코드로 다시 검색하지 말고 이 경로로 정확히 동일한
    파일을 읽어야 한다. 사용자 화면에는 rawScore와 마찬가지로 노출하지
    않아야 하는 내부 전용 필드다(reporter._strip_internal_fields()가
    걸러낸다).

    이 함수의 목적은 "과거 유사 위험사례"를 찾는 것이므로, output/dataset/
    아래 정상기업/관찰기업/위험기업 세 폴더 중 "위험기업"(실제 나쁜 결과가
    KRX 등으로 확인된 사례)만 검색 대상으로 삼는다. dataset_dir에 그 하위
    폴더가 없으면(예: 과거 평평한(flat) 구조로 남아있는 테스트 디렉터리)
    dataset_dir 바로 아래를 그대로 검색한다.
    """
    current_code = currentData.get("종목코드", "")
    current_tags_ordered = _ordered_unique_tags(currentData)
    current_types = _type_set(currentData)
    current_first_seen = _first_seen_dates(currentData)

    risk_only_dir = dataset_dir / storage_service.RISK_CATEGORY_LABEL
    search_dir = risk_only_dir if risk_only_dir.is_dir() else dataset_dir

    scored: list[tuple[dict[str, Any], str]] = []
    for path in sorted(search_dir.glob("*.json")):
        case = _load_case(path)
        if case is None or case.get("종목코드", "") == current_code:
            continue
        entry = _score_case(currentData, current_tags_ordered, current_types, current_first_seen, case)
        entry["datasetPath"] = str(path)
        scored.append((entry, case.get("결과발생일", "")))

    scored.sort(key=lambda item: _sort_key(item[0], item[1]))

    qualified = [entry for entry, _ in scored if entry["rawScore"] >= MIN_SIMILARITY_SCORE]

    top_entries = _select_diverse_top_n(qualified, TOP_N)
    for entry in top_entries:
        # 정렬/임계값/다양성 판정 이후에는 더 이상 필요 없는 내부 전용 값
        entry.pop("rawScore")
        entry.pop("sequenceBonus")
        entry.pop("clusterBonus")
    return top_entries


def _select_diverse_top_n(qualified: list[dict[str, Any]], n: int) -> list[dict[str, Any]]:
    """qualified(이미 rawScore 등 기준으로 정렬됨)에서 Top N을 고른다.

    - 같은 종목코드는 항상 한 번만 선택한다(동일 기업이 여러 시점의 사례로
      Top3 안에 중복 등장하는 것을 막는다 - 같은 기업을 두 번 보여줘도
      새로운 정보가 없기 때문에 점수와 무관하게 무조건 제외한다).
    - 다음 순위 후보의 일치태그 구성(집합)이 이미 선택된 사례들과 완전히
      같으면(=태그 관점에서 사실상 중복이면), 아직 선택되지 않은 다른
      일치태그 구성을 가진 후보를 찾는다. 그 후보와의 rawScore 차이가
      DIVERSITY_SCORE_MARGIN 미만이면(유사도가 비슷하면) 다양성 있는
      후보로 교체하고, 그 이상이면(유사도 차이가 크면) 원래 순위(점수)를
      그대로 따른다.
    """
    selected: list[dict[str, Any]] = []
    selected_tag_sets: list[frozenset[str]] = []
    selected_codes: set[str] = set()
    remaining = [entry for entry in qualified if entry["종목코드"] not in selected_codes]

    while remaining and len(selected) < n:
        best = remaining[0]
        best_tags = frozenset(best.get("일치태그", []))

        if best_tags in selected_tag_sets:
            diverse_candidate = next(
                (c for c in remaining if frozenset(c.get("일치태그", [])) not in selected_tag_sets),
                None,
            )
            if diverse_candidate is not None and (best["rawScore"] - diverse_candidate["rawScore"]) < DIVERSITY_SCORE_MARGIN:
                best = diverse_candidate
                best_tags = frozenset(best.get("일치태그", []))

        selected.append(best)
        selected_tag_sets.append(best_tags)
        selected_codes.add(best["종목코드"])
        remaining = [entry for entry in remaining if entry["종목코드"] not in selected_codes]

    return selected


def _load_case(path: Path) -> dict[str, Any] | None:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return None


def _ordered_unique_tags(data: dict[str, Any]) -> list[str]:
    seen: list[str] = []
    for tag in data.get("패턴태그", []):
        name = tag.get("태그", "")
        if name and name not in seen:
            seen.append(name)
    return seen


def _type_set(data: dict[str, Any]) -> set[str]:
    return {item.get("유형", "") for item in data.get("공시흐름", []) if item.get("유형")}


def _first_seen_dates(data: dict[str, Any]) -> dict[str, str]:
    """공시유형별 가장 이른 발생일. 같은 유형이 여러 번 나오면 최소 날짜만
    대표값으로 남긴다 (순서 비교용)."""
    first_seen: dict[str, str] = {}
    for item in data.get("공시흐름", []):
        type_value = item.get("유형", "")
        date_value = item.get("날짜", "")
        if not type_value or not date_value:
            continue
        if type_value not in first_seen or date_value < first_seen[type_value]:
            first_seen[type_value] = date_value
    return first_seen


def _order_matches(common_types: set[str], current_first_seen: dict[str, str], case_first_seen: dict[str, str]) -> bool:
    """common_types 중 양쪽 모두 날짜를 확인할 수 있는 유형만 순서를
    비교한다. 날짜가 없는(비어있거나 기록되지 않은) 유형은 순서를 알 수
    없으므로 비교 대상에서 제외한다 - KeyError 없이 항상 bool을 반환한다.
    """
    datable_types = [t for t in common_types if current_first_seen.get(t) and case_first_seen.get(t)]
    if len(datable_types) < 2:
        return False
    current_order = sorted(datable_types, key=lambda t: current_first_seen.get(t, ""))
    case_order = sorted(datable_types, key=lambda t: case_first_seen.get(t, ""))
    return current_order == case_order


def _density_within_window(common_types: set[str], data: dict[str, Any]) -> bool:
    """common_types에 해당하는 공시들만 놓고, 가장 이른 날짜와 가장 늦은
    날짜의 차이가 DENSITY_WINDOW_DAYS 이하인지 본다. 두 기업 모두 이
    조건을 만족해야 "짧은 기간 안에 집중 발생"으로 인정한다."""
    dates = [
        item.get("날짜", "")
        for item in data.get("공시흐름", [])
        if item.get("유형", "") in common_types and item.get("날짜")
    ]
    if len(dates) < 2:
        return False
    earliest = date.fromisoformat(min(dates))
    latest = date.fromisoformat(max(dates))
    return (latest - earliest).days <= DENSITY_WINDOW_DAYS


def _score_case(
    current_data: dict[str, Any],
    current_tags_ordered: list[str],
    current_types: set[str],
    current_first_seen: dict[str, str],
    case: dict[str, Any],
) -> dict[str, Any]:
    case_tags = set(_ordered_unique_tags(case))
    case_types = _type_set(case)
    case_first_seen = _first_seen_dates(case)

    matched_tags = [tag for tag in current_tags_ordered if tag in case_tags]
    matched_types_set = current_types & case_types
    matched_types = sorted(matched_types_set, key=lambda t: case_first_seen.get(t, ""))

    tag_score = len(matched_tags) * TAG_MATCH_SCORE
    type_score = len(matched_types_set) * DISCLOSURE_TYPE_MATCH_SCORE
    reasons: list[str] = [f"{tag} 일치" for tag in matched_tags]

    sequence_bonus = 0
    if _order_matches(matched_types_set, current_first_seen, case_first_seen):
        sequence_bonus = ORDER_MATCH_SCORE
        reasons.append(" → ".join(matched_types) + " 순서 동일")

    cluster_bonus = 0
    if _density_within_window(matched_types_set, current_data) and _density_within_window(matched_types_set, case):
        cluster_bonus = DENSITY_MATCH_SCORE
        reasons.append("공통 사건이 3개월 이내 집중 발생")

    raw_score = tag_score + type_score + sequence_bonus + cluster_bonus  # cap 없음(그대로 유지)

    return {
        "기업": case.get("기업명", ""),
        "종목코드": case.get("종목코드", ""),
        "rawScore": raw_score,
        "sequenceBonus": sequence_bonus,
        "clusterBonus": cluster_bonus,
        "일치태그": matched_tags,
        "일치공시": matched_types,
        "매칭근거": reasons,
    }


def _sort_key(entry: dict[str, Any], result_date: str) -> tuple:
    result_ordinal = date.fromisoformat(result_date).toordinal() if result_date else 0
    return (
        -entry["rawScore"],
        -entry["sequenceBonus"],
        -entry["clusterBonus"],
        -result_ordinal,  # 더 최근 사례가 앞에 오도록 내림차순
        entry["종목코드"],
    )
