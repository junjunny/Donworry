"""ai_service가 반환한 JSON에 코드로 계산한 파생 필드를 추가하고 저장한다.

LLM은 호출하지 않는다. 모든 파생 필드는 코드 로직만으로 계산한다
(CLAUDE.md 핵심 원칙: 위험도/요약 판단은 항상 코드가 내린다).
"""

from __future__ import annotations

import json
import logging
from collections import Counter
from pathlib import Path
from typing import Any

from config import DATASET_DIR

logger = logging.getLogger(__name__)

ACCOUNT_KEYS: tuple[str, ...] = ("자산총계", "부채총계", "자본총계", "매출액", "영업이익", "당기순이익")

# "유형"(또는 유형을 ㆍ로 이어붙인 문자열) 안에 이 마커가 들어있으면 해당
# 뉴스검색키워드를 추가한다. ai_service의 프롬프트가 "유형"을 dart_service의
# DISCLOSURE_TYPE_PATTERNS 키(유상증자/CB/BW/대표이사변경/최대주주변경/횡령/
# 배임/소송) 그대로 사용하도록 지시하므로, 이 마커들은 그 키와 정확히
# 일치한다.
_NEWS_KEYWORD_RULES: tuple[tuple[str, str], ...] = (
    ("횡령", "횡령"),
    ("배임", "배임"),
    ("대표이사변경", "대표이사 변경"),
    ("최대주주변경", "최대주주 변경"),
    ("소송", "소송"),
)

# 패턴태그별 규칙 ID. dataset.json의 "패턴태그" 각 항목에 "ruleId"로 그대로 붙는다.
RULE_IDS: dict[str, str] = {
    "자금조달반복형": "FUNDING_REPEAT_V1",
    "경영진리스크형": "MANAGEMENT_RISK_V1",
    "회계부실형": "AUDIT_OPINION_V1",
    "부정행위형": "MISCONDUCT_V1",
    "실적급락형": "EARNINGS_DECLINE_V1",
}

# 감사의견에 이 문자열 중 하나라도 포함되면 회계부실형으로 본다.
# 실제 DART 값은 "적정의견"/"한정의견"/"부적정의견"/"의견거절" 형태이므로
# 정확히 일치가 아니라 포함(in) 여부로 판단한다.
_ADVERSE_AUDIT_OPINION_MARKERS: tuple[str, ...] = ("거절", "부적정", "한정")


def build_dataset_record(
    ai_result: dict[str, Any],
    raw_data: dict[str, Any],
    result_label: str,
    reference_date: str,
) -> dict[str, Any]:
    """ai_result에 코드로 계산한 파생 필드를 추가한 최종 dataset 레코드를 만든다.

    Args:
        ai_result: ai_service.analyze_ad_hoc_disclosures()가 반환한 JSON
        raw_data: dart_service.fetch_disclosures()가 반환한 원본 데이터
                  (정기보고서 요약을 여기서 그대로 복사해온다)
        result_label: 결과 카테고리 (상장폐지/관리종목지정/거래정지/
                      주가급락-50%이상/주가급락-30~50% 중 하나)
        reference_date: 결과발생일 ('YYYY-MM-DD')
    """
    record = dict(ai_result)
    disclosures = record.get("공시흐름", [])

    record["결과"] = result_label
    record["결과발생일"] = reference_date
    record["조사자"] = ""
    record["정기보고서요약"] = _build_periodic_summary(raw_data.get("정기보고서", []))
    record["패턴태그"] = _build_pattern_tags(disclosures, record["정기보고서요약"])
    record["관찰사항"] = _build_observation(disclosures)
    record["핵심Trigger"] = _build_key_trigger(disclosures)
    record["한줄요약"] = _build_one_line_summary(
        corp_name=record.get("기업명", ""),
        result_label=result_label,
        reference_date=reference_date,
        observation=record["관찰사항"],
    )
    record["뉴스검색키워드"] = _build_news_keywords(
        corp_name=record.get("기업명", ""),
        disclosures=disclosures,
        periodic_summary=record["정기보고서요약"],
    )
    record["뉴스근거"] = []

    return record


def _build_periodic_summary(periodic_reports: list[dict[str, Any]]) -> list[dict[str, Any]]:
    summary = []
    for report in periodic_reports:
        raw_accounts = report.get("주요실적") or {}
        summary.append(
            {
                "보고서명": report.get("보고서명", ""),
                "주요실적": {key: raw_accounts.get(key) for key in ACCOUNT_KEYS},
                "감사의견": report.get("감사의견"),
            }
        )
    return summary


def _build_pattern_tags(
    disclosures: list[dict[str, Any]],
    periodic_summary: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """LLM 호출 없이 코드 로직만으로 패턴태그를 계산한다.

    각 태그는 {"태그": "", "ruleId": "", "근거": ""} 형태이며, 조건을
    만족하는 태그만 포함한다 (조건 미달 태그는 아예 넣지 않는다).
    """
    tags: list[dict[str, Any]] = []

    funding = _build_funding_repeat_tag(disclosures)
    if funding is not None:
        tags.append(funding)

    management = _build_management_risk_tag(disclosures)
    if management is not None:
        tags.append(management)

    audit = _build_audit_opinion_tag(periodic_summary)
    if audit is not None:
        tags.append(audit)

    misconduct = _build_misconduct_tag(disclosures)
    if misconduct is not None:
        tags.append(misconduct)

    earnings = _build_earnings_decline_tag(periodic_summary)
    if earnings is not None:
        tags.append(earnings)

    return tags


def _make_tag(tag_name: str, evidence: str) -> dict[str, Any]:
    return {"태그": tag_name, "ruleId": RULE_IDS[tag_name], "근거": evidence}


def _tally_matching_types(disclosures: list[dict[str, Any]], markers: tuple[str, ...]) -> dict[str, int]:
    """공시흐름 중 marker 키워드를 하나라도 포함하는 "유형" 값별 개수를 센다.

    "유형"이 "횡령ㆍ배임"처럼 여러 카테고리를 합쳐 표기된 경우에도 그
    문자열을 그대로 하나의 키로 집계한다 (이중 집계 방지). 첫 등장 순서를
    유지한다.
    """
    counts: Counter[str] = Counter()
    for item in disclosures:
        type_value = str(item.get("유형", ""))
        if type_value and any(marker in type_value for marker in markers):
            counts[type_value] += 1
    return dict(counts)


def _build_funding_repeat_tag(disclosures: list[dict[str, Any]]) -> dict[str, Any] | None:
    counts = _tally_matching_types(disclosures, ("CB", "BW", "유상증자"))
    total = sum(counts.values())
    if total < 2:
        return None
    evidence = ", ".join(f"{type_name} {count}건" for type_name, count in counts.items())
    return _make_tag("자금조달반복형", evidence)


def _build_management_risk_tag(disclosures: list[dict[str, Any]]) -> dict[str, Any] | None:
    counts = _tally_matching_types(disclosures, ("대표이사변경", "최대주주변경"))
    if sum(counts.values()) < 1:
        return None
    evidence = ", ".join(f"{type_name} {count}건" for type_name, count in counts.items())
    return _make_tag("경영진리스크형", evidence)


def _build_misconduct_tag(disclosures: list[dict[str, Any]]) -> dict[str, Any] | None:
    counts = _tally_matching_types(disclosures, ("횡령", "배임"))
    if sum(counts.values()) < 1:
        return None
    evidence = ", ".join(f"{type_name} {count}건" for type_name, count in counts.items())
    return _make_tag("부정행위형", evidence)


def _build_audit_opinion_tag(periodic_summary: list[dict[str, Any]]) -> dict[str, Any] | None:
    matches = []
    for report in periodic_summary:
        opinion = report.get("감사의견")
        if opinion and any(marker in opinion for marker in _ADVERSE_AUDIT_OPINION_MARKERS):
            matches.append(f"{report.get('보고서명', '')} 감사의견: {opinion}")
    if not matches:
        return None
    return _make_tag("회계부실형", "; ".join(matches))


def _build_earnings_decline_tag(periodic_summary: list[dict[str, Any]]) -> dict[str, Any] | None:
    """정기보고서요약을 최신순으로 받아, 시간순(과거->최근)으로 비교했을 때
    영업이익 또는 당기순이익이 흑자(양수)에서 적자(음수)로 전환된 지점이
    있으면 태그를 반환한다. periodic_summary는 dart_service가 이미 최신순
    (내림차순)으로 정렬해 반환하므로, 여기서 뒤집어 과거->최근 순으로 만든
    뒤 인접한 두 보고서씩 비교한다.
    """
    chronological = list(reversed(periodic_summary))  # 과거 -> 최근

    evidences: list[str] = []
    for metric in ("영업이익", "당기순이익"):
        for previous, current in zip(chronological, chronological[1:]):
            prev_value = (previous.get("주요실적") or {}).get(metric)
            curr_value = (current.get("주요실적") or {}).get(metric)
            if prev_value is None or curr_value is None:
                continue
            if prev_value > 0 and curr_value < 0:
                evidences.append(
                    f"{metric} {previous.get('보고서명', '')}({prev_value:,}) -> "
                    f"{current.get('보고서명', '')}({curr_value:,}) 흑자->적자 전환"
                )

    if not evidences:
        return None
    return _make_tag("실적급락형", "; ".join(evidences))


def _build_observation(disclosures: list[dict[str, Any]]) -> str:
    types = [item.get("유형", "") for item in disclosures if item.get("유형")]
    if not types:
        return ""
    counts = Counter(types)  # 첫 등장 순서를 유지한다 (dict/Counter는 삽입 순서를 보존)
    return ", ".join(f"{type_name} {count}건" for type_name, count in counts.items())


def _build_key_trigger(disclosures: list[dict[str, Any]]) -> str:
    if not disclosures:
        return ""
    earliest = min(disclosures, key=lambda item: item.get("날짜", ""))
    return earliest.get("유형", "")


def _build_one_line_summary(corp_name: str, result_label: str, reference_date: str, observation: str) -> str:
    if observation:
        return f"{corp_name}은 {reference_date}에 {result_label} 처리되었으며, 이전 6개월간 {observation}이 발생했다."
    return f"{corp_name}은 {reference_date}에 {result_label} 처리되었으며, 이전 6개월간 특이 수시공시가 없었다."


def _build_news_keywords(
    corp_name: str,
    disclosures: list[dict[str, Any]],
    periodic_summary: list[dict[str, Any]],
) -> list[str]:
    keywords: list[str] = []
    combined_types = " ".join(str(item.get("유형", "")) for item in disclosures)

    for marker, keyword_suffix in _NEWS_KEYWORD_RULES:
        if marker in combined_types:
            keywords.append(f"{corp_name} {keyword_suffix}")

    # 실제 DART 감사의견 값은 "의견거절"(예: 적정의견/한정의견/부적정의견/의견거절)이므로
    # 정확히 "거절"과 일치하는지가 아니라 "거절"이 포함되는지로 판단한다.
    if any("거절" in (report.get("감사의견") or "") for report in periodic_summary):
        keywords.append(f"{corp_name} 감사의견 거절")

    return keywords


def save_dataset(
    record: dict[str, Any],
    corp_code: str,
    reference_date: str,
    *,
    use_firestore: bool = False,
    firestore_collection: str = "risk_cases",
    dataset_dir: Path = DATASET_DIR,
) -> Path:
    """완성된 dataset 레코드를 저장한다.

    JSON 파일(dataset_dir/{종목코드}_{referenceDate}.json)로는 항상 저장한다
    (review.md/csv 생성 스크립트가 output/dataset/의 이 파일들을 읽는다).
    dataset_dir을 지정하지 않으면 output/dataset/(실제 케이스용)에 저장한다.
    test_pipeline.py처럼 테스트 실행 결과를 실제 데이터와 분리하고 싶으면
    config.DATASET_TEST_DIR 등 다른 경로를 넘기면 된다.
    use_firestore=True이면 Firestore에도 함께 저장한다. Firestore 저장이
    실패해도(패키지 미설치, 인증 정보 없음 등) 예외를 던지지 않고 로그만
    남기며, JSON 파일 저장 결과는 그대로 유지된다.

    Returns:
        저장된 JSON 파일 경로
    """
    json_path = _save_to_json_file(record, corp_code, reference_date, dataset_dir)

    if use_firestore:
        _save_to_firestore(record, corp_code, reference_date, firestore_collection)

    return json_path


def _save_to_json_file(record: dict[str, Any], corp_code: str, reference_date: str, dataset_dir: Path) -> Path:
    dataset_dir.mkdir(parents=True, exist_ok=True)
    path = dataset_dir / f"{corp_code}_{reference_date}.json"
    path.write_text(json.dumps(record, ensure_ascii=False, indent=2), encoding="utf-8")
    return path


def _save_to_firestore(record: dict[str, Any], corp_code: str, reference_date: str, collection: str) -> None:
    try:
        from google.cloud import firestore  # 지연 import: Firestore 미사용 시 의존성 없어도 되도록
    except ImportError:
        logger.error("google-cloud-firestore 패키지가 설치되어 있지 않아 Firestore 저장을 건너뜁니다.")
        return

    try:
        client = firestore.Client()
        doc_id = f"{corp_code}_{reference_date}"
        client.collection(collection).document(doc_id).set(record)
    except Exception as exc:  # noqa: BLE001 - Firestore 인증/연결 오류를 폭넓게 잡는다
        logger.error("Firestore 저장 실패 (JSON 파일 저장은 유지됨): %s", exc)
