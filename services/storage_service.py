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
