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

TAG_MATCH_SCORE = 30
DISCLOSURE_TYPE_MATCH_SCORE = 8
ORDER_MATCH_SCORE = 20
DENSITY_MATCH_SCORE = 10
DENSITY_WINDOW_DAYS = 90
MAX_SCORE = 100
TOP_N = 3


def findSimilarCases(currentData: dict[str, Any], dataset_dir: Path = DATASET_DIR) -> list[dict[str, Any]]:
    """output/dataset/의 과거 사례들 중 currentData와 가장 유사한 Top3를 반환한다.

    반환되는 각 항목의 similarityScore는 Top3 선정을 위한 내부 정렬용
    점수다. Reporter/사용자 화면에서는 이 필드를 노출하지 않아야 한다
    (기업/일치태그/일치공시/매칭근거만 사용자에게 보여준다).
    """
    current_code = currentData.get("종목코드", "")
    current_tags_ordered = _ordered_unique_tags(currentData)
    current_types = _type_set(currentData)
    current_first_seen = _first_seen_dates(currentData)

    scored: list[tuple[dict[str, Any], int, str]] = []
    for path in sorted(dataset_dir.glob("*.json")):
        case = _load_case(path)
        if case is None or case.get("종목코드", "") == current_code:
            continue
        entry = _score_case(currentData, current_tags_ordered, current_types, current_first_seen, case)
        scored.append((entry, entry.pop("_typeMatchCount"), case.get("결과발생일", "")))

    scored.sort(key=lambda item: _sort_key(item[0], item[1], item[2]))

    return [entry for entry, _, _ in scored[:TOP_N]]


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
    if len(common_types) < 2:
        return False
    current_order = sorted(common_types, key=lambda t: current_first_seen[t])
    case_order = sorted(common_types, key=lambda t: case_first_seen[t])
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

    score = len(matched_tags) * TAG_MATCH_SCORE + len(matched_types_set) * DISCLOSURE_TYPE_MATCH_SCORE
    reasons: list[str] = [f"{tag} 일치" for tag in matched_tags]

    if _order_matches(matched_types_set, current_first_seen, case_first_seen):
        score += ORDER_MATCH_SCORE
        reasons.append(" → ".join(matched_types) + " 순서 동일")

    if _density_within_window(matched_types_set, current_data) and _density_within_window(matched_types_set, case):
        score += DENSITY_MATCH_SCORE
        reasons.append("공통 사건이 3개월 이내 집중 발생")

    score = min(score, MAX_SCORE)

    return {
        "기업": case.get("기업명", ""),
        "종목코드": case.get("종목코드", ""),
        "similarityScore": score,
        "일치태그": matched_tags,
        "일치공시": matched_types,
        "매칭근거": reasons,
        "_typeMatchCount": len(matched_types_set),  # 동점 처리용, 반환 전 제거됨
    }


def _sort_key(entry: dict[str, Any], type_match_count: int, result_date: str) -> tuple:
    result_ordinal = date.fromisoformat(result_date).toordinal() if result_date else 0
    return (
        -entry["similarityScore"],
        -len(entry["일치태그"]),
        -type_match_count,
        -result_ordinal,  # 더 최근 사례가 앞에 오도록 내림차순
        entry["종목코드"],
    )
