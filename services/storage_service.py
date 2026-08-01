"""ai_service가 반환한 JSON에 코드로 계산한 파생 필드를 추가하고 저장한다.

LLM은 호출하지 않는다. 모든 파생 필드는 코드 로직만으로 계산한다
(CLAUDE.md 핵심 원칙: 위험도/요약 판단은 항상 코드가 내린다).
"""

from __future__ import annotations

import json
import logging
import re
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

# 패턴태그는 위험도 판단이 아니라 최근 공시 흐름의 특징을 구조화하기 위한
# 메타데이터다. 반복/조합된 흐름이 확인될 때만 생성한다 (단일 공시로는
# 생성하지 않는 것이 원칙이나, 회계부실형/부정행위형/소송분쟁형은 성격상
# 단일 공시만으로도 생성 가능한 예외로 둔다).

# 자금조달(유상증자/CB/BW) 공시의 핵심내용ㆍ근거 텍스트에서 조달 목적을
# 찾을 때 쓰는 키워드. dart_service가 별도 "목적" 필드를 수집하지 않으므로
# 텍스트에 이 키워드가 그대로 등장하는 경우에만 근거에 괄호로 덧붙인다
# (못 찾아도 반복 조달이면 태그는 그대로 생성한다 - 목적 무관 조건).
_FUNDING_PURPOSE_MARKERS: tuple[str, ...] = (
    "시설자금",
    "운영자금",
    "타법인증권취득",
    "채무상환",
    "연구개발",
    "시설투자",
    "생산설비",
    "영업양수",
)

# 대표이사변경/최대주주변경 공시라도 아래 키워드가 핵심내용ㆍ근거에 있으면
# 경영권변동형 판단에서 제외한다 (단순 인사이동으로 간주).
_MANAGEMENT_CONTROL_EXCLUDE_MARKERS: tuple[str, ...] = ("임기만료", "사명변경", "지주회사", "조직개편")

# 감사의견에 이 문자열 중 하나라도 포함되면 회계부실형으로 본다.
# 실제 DART 값은 "적정의견"/"한정의견"/"부적정의견"/"의견거절" 형태이므로
# 정확히 일치가 아니라 포함(in) 여부로 판단한다. "계속기업" 불확실성 기재는
# dart_service가 감사의견 외 별도 필드로 수집하지 않으므로, 감사의견
# 문자열 안에 함께 적혀 있는 경우에 한해서만 인식된다.
_ADVERSE_AUDIT_OPINION_MARKERS: tuple[str, ...] = ("거절", "부적정", "한정")
_GOING_CONCERN_MARKERS: tuple[str, ...] = ("계속기업",)

# 부정행위형: 횡령/배임은 dart_service가 수집하는 정식 유형이다.
# 분식회계/내부회계관리제도 비적정은 아직 dart_service의 DISCLOSURE_TYPE_PATTERNS에
# 없는 유형이라 실제로는 수집되지 않지만, 핵심내용ㆍ근거 텍스트에 우연히
# 등장하는 경우까지 놓치지 않도록 텍스트 검색으로도 함께 잡는다.
_MISCONDUCT_TYPE_MARKERS: tuple[str, ...] = ("횡령", "배임")
_MISCONDUCT_TEXT_MARKERS: tuple[str, ...] = ("분식회계", "내부회계관리제도")

# 실적급락형 조건③: 영업이익이 직전 보고서 대비 이 비율 이상 감소하면
# (흑자 유지 상태에서도) 급락으로 본다.
_EARNINGS_DECLINE_RATIO = 0.5

# DART finstate의 영업이익/당기순이익 "당기금액"은 회계연도 시작일부터의
# 누적치다(예: 사업보고서(12월)=1~12월 누적, 분기보고서(3월)=1~3월 누적).
# 그래서 사업보고서(전년도 12개월 누적) 바로 다음 보고서가 신규 회계연도의
# 분기보고서(3개월 누적)면, 누적 기준이 완전히 초기화되므로 두 금액을 직접
# 비교하면 실제로는 실적이 안정적이어도 "50% 이상 감소"처럼 보인다. 이를
# 막기 위해 인접한 두 보고서의 회계연도(보고서명의 "(YYYY.MM)" 중 YYYY)가
# 다르면 그 쌍은 비교하지 않는다.
_PERIODIC_REPORT_YEAR_RE = re.compile(r"\((\d{4})\.\d{2}\)")

# 소송분쟁형: dart_service가 실제로 수집하는 수시공시 유형은 "소송"뿐이라
# (가압류/회생절차/파산은 DISCLOSURE_TYPE_PATTERNS에 아직 없어 별도 유형으로는
# 들어오지 않는다), 아래 마커는 "소송" 유형 공시의 핵심내용ㆍ근거 텍스트
# 검색으로 보강한다.
_LEGAL_DISPUTE_MARKERS: tuple[str, ...] = ("소송", "가압류", "회생절차", "파산")
_LEGAL_DISPUTE_EXCLUDE_MARKERS: tuple[str, ...] = ("계약분쟁",)

# 정상기업: "위험이 없는 기업"이 아니라 "최근 6개월간 시스템이 정의한 6개
# 위험 패턴이 모두 검출되지 않은 기업"이라는 뜻이다. 패턴태그가 조건 없이
# 코드로 계산되므로, 이 값은 result_label로 "정상기업"이 넘어왔을 때
# _build_pattern_tags() 결과가 실제로 비어있는지 코드가 다시 검증하는 데
# 쓴다(호출자가 잘못 넘긴 라벨을 그대로 믿지 않는다 - CLAUDE.md 핵심 원칙).
NORMAL_CASE_LABEL = "정상기업"
_NORMAL_CASE_RESULT_DESCRIPTION = "최근 6개월간 시스템이 정의한 위험 패턴이 검출되지 않음"
_NORMAL_CASE_OBSERVATION = "최근 6개월간 정의된 위험 패턴 미검출"

# 관찰기업: 패턴태그는 감지됐지만 상장폐지ㆍ관리종목지정ㆍ거래정지ㆍ주가급락ㆍ
# 투자주의환기처럼 KRX 등으로 확인되는 실제 결과는 아직 없는 기업이다.
# "정상기업"과 정반대로, 이 라벨이 넘어왔는데 _build_pattern_tags() 결과가
# 비어있으면(=아무 패턴도 안 잡혔으면) 코드가 거부한다 - 그 경우는
# "정상기업"이어야 한다.
WATCHLIST_LABEL = "관찰기업"
_WATCHLIST_RESULT_DESCRIPTION = "패턴태그가 감지되었으나 상장폐지ㆍ관리종목지정 등 실제 결과는 확인되지 않음"

# 최종 승격된 output/dataset/는 "결과" 값에 따라 정상기업/관찰기업/위험기업
# 세 하위 폴더로 나뉜다. "정상기업"/"관찰기업"이 아닌 나머지 모든 결과값
# (상장폐지/관리종목지정/거래정지/주가급락-50%이상/주가급락-30~50%/
# 투자주의환기)은 KRX 등으로 확인된 실제 나쁜 결과이므로 전부 "위험기업"
# 폴더로 묶는다("결과" 필드 자체는 원래 값 그대로 유지되고, 폴더 이름만
# 이렇게 묶인다).
RISK_CATEGORY_LABEL = "위험기업"


def dataset_category(result_label: str) -> str:
    """result_label이 저장될 output/dataset/ 하위 폴더 이름을 반환한다."""
    if result_label == NORMAL_CASE_LABEL:
        return NORMAL_CASE_LABEL
    if result_label == WATCHLIST_LABEL:
        return WATCHLIST_LABEL
    return RISK_CATEGORY_LABEL


# 최종분류: 패턴태그의 개수ㆍ종류와, "결과"가 실제 KRX 등으로 확인된
# 결과인지 여부를 함께 보고 코드가 자동으로 매기는 분류다.
#
# ① 패턴태그 0개 -> "정상기업"
# ② 패턴태그가 정확히 1개이고, 그 태그가 자금조달반복형 또는 실적급락형
#    -> "관찰기업"
# ③ 그 외 모든 경우(2개 이상, 또는 1개지만 ②에 해당하지 않는 태그)이면서
#    "결과"가 실제로 확인된 결과(정상기업/관찰기업이 아닌, 상장폐지 등
#    6개 라벨 중 하나)일 때만 -> "위험기업"
# ③': ③ 조건을 만족하더라도 "결과"가 실제로 확인된 결과가 아니면(즉
#     result_label이 "정상기업"/"관찰기업"이면, 아직 아무 실제 사건도
#     KRX 등으로 확인되지 않았다는 뜻이므로) "위험기업"으로 격상하지 않고
#     "관찰기업"으로 유지한다 - 패턴만으로 실제 결과가 없는 기업을
#     "위험기업"이라고 단정하지 않는다.
_WATCHLIST_ELIGIBLE_SINGLE_TAGS: frozenset[str] = frozenset({"자금조달반복형", "실적급락형"})


def determine_final_classification(pattern_tags: list[dict[str, Any]], result_label: str) -> str:
    if not pattern_tags:
        return NORMAL_CASE_LABEL
    if len(pattern_tags) == 1 and pattern_tags[0].get("태그") in _WATCHLIST_ELIGIBLE_SINGLE_TAGS:
        return WATCHLIST_LABEL
    has_confirmed_result = result_label not in (NORMAL_CASE_LABEL, WATCHLIST_LABEL)
    if not has_confirmed_result:
        return WATCHLIST_LABEL
    return RISK_CATEGORY_LABEL


def build_dataset_record(
    ai_result: dict[str, Any],
    raw_data: dict[str, Any],
    result_label: str,
    reference_date: str,
    *,
    result_source: list[str] | None = None,
) -> dict[str, Any]:
    """ai_result에 코드로 계산한 파생 필드를 추가한 최종 dataset 레코드를 만든다.

    Args:
        ai_result: ai_service.analyze_ad_hoc_disclosures()가 반환한 JSON
        raw_data: dart_service.fetch_disclosures()가 반환한 원본 데이터
                  (정기보고서 요약을 여기서 그대로 복사해온다)
        result_label: 결과 카테고리 (상장폐지/관리종목지정/거래정지/
                      주가급락-50%이상/주가급락-30~50%/투자주의환기/정상기업/
                      관찰기업 중 하나). "정상기업"이면 _build_pattern_tags()
                      결과가 비어있는지 코드로 검증하고(비어있지 않으면
                      ValueError), 고정된 결과설명/관찰사항/핵심Trigger를
                      채운다. "관찰기업"이면 반대로 결과가 비어있지 않은지
                      검증하고(비어있으면 ValueError - 그 경우는 "정상기업"),
                      고정된 결과설명만 추가하고 관찰사항/핵심Trigger/
                      한줄요약은 실제 감지된 내용으로 채운다.
        reference_date: 결과발생일 ('YYYY-MM-DD'). "정상기업"/"관찰기업"인
                        경우 위험 결과가 발생한 날짜가 아니라 분석 기준일을
                        의미한다.
        result_source: "결과"를 확인한 출처 목록 (예: ["KRX"], ["KRX", "DART"]).
                       지정하지 않으면 ["KRX"]로 둔다.

    "최종분류" 필드는 determine_final_classification() 규칙으로 계산되어
    채워진다("결과"와 값이 다를 수 있다 - 예: 패턴태그 2개 이상이라도
    "결과"가 실제로 확인된 결과가 아니면 "위험기업"이 아니라 "관찰기업"이
    된다).
    """
    record = dict(ai_result)
    disclosures = record.get("공시흐름", [])

    record["결과"] = result_label
    record["결과발생일"] = reference_date
    record["결과근거"] = result_source if result_source is not None else ["KRX"]
    record["조사자"] = ""
    record["정기보고서요약"] = _build_periodic_summary(raw_data.get("정기보고서", []))
    record["패턴태그"] = _build_pattern_tags(disclosures, record["정기보고서요약"])
    record["최종분류"] = determine_final_classification(record["패턴태그"], result_label)

    if result_label == NORMAL_CASE_LABEL:
        if record["패턴태그"]:
            detected = ", ".join(tag["태그"] for tag in record["패턴태그"])
            raise ValueError(
                f"result_label이 '{NORMAL_CASE_LABEL}'이지만 위험 패턴이 검출되었습니다: {detected}. "
                "정상기업 판정은 6개 위험 패턴이 모두 검출되지 않을 때만 가능합니다."
            )
        record["결과설명"] = _NORMAL_CASE_RESULT_DESCRIPTION
        record["관찰사항"] = _NORMAL_CASE_OBSERVATION
        record["핵심Trigger"] = None
        record["한줄요약"] = _build_normal_case_summary(record.get("기업명", ""), reference_date)
    else:
        if result_label == WATCHLIST_LABEL:
            if not record["패턴태그"]:
                raise ValueError(
                    f"result_label이 '{WATCHLIST_LABEL}'이지만 위험 패턴이 전혀 검출되지 않았습니다. "
                    f"패턴이 없으면 '{NORMAL_CASE_LABEL}'을 사용하세요."
                )
            record["결과설명"] = _WATCHLIST_RESULT_DESCRIPTION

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

    각 태그는 {"태그": "", "근거": "", "증거수": 0} 형태이며, 조건을
    만족하는 태그만 포함한다 (조건 미달 태그는 아예 넣지 않는다). 패턴태그는
    위험도가 아니라 공시 흐름의 특징을 나타내는 메타데이터이며, 동일 기업에
    여러 태그가 동시에 붙을 수 있다.
    """
    builders = (
        _build_funding_repeat_tag,
        _build_management_control_tag,
        lambda _disclosures: _build_audit_opinion_tag(periodic_summary),
        _build_misconduct_tag,
        lambda _disclosures: _build_earnings_decline_tag(periodic_summary),
        _build_legal_dispute_tag,
    )
    tags: list[dict[str, Any]] = []
    for build in builders:
        tag = build(disclosures)
        if tag is not None:
            tags.append(tag)
    return tags


def _make_tag(tag_name: str, evidence: str, evidence_count: int) -> dict[str, Any]:
    return {"태그": tag_name, "근거": evidence, "증거수": evidence_count}


def _matches_any(type_value: str, markers: tuple[str, ...]) -> bool:
    return bool(type_value) and any(marker in type_value for marker in markers)


def _disclosure_text(item: dict[str, Any]) -> str:
    return f"{item.get('핵심내용', '')} {item.get('근거', '')}"


def _filter_by_type_markers(disclosures: list[dict[str, Any]], markers: tuple[str, ...]) -> list[dict[str, Any]]:
    return [item for item in disclosures if _matches_any(str(item.get("유형", "")), markers)]


def _exclude_by_text_markers(items: list[dict[str, Any]], markers: tuple[str, ...]) -> list[dict[str, Any]]:
    return [item for item in items if not any(marker in _disclosure_text(item) for marker in markers)]


def _detect_funding_purpose(item: dict[str, Any]) -> str | None:
    text = _disclosure_text(item)
    for marker in _FUNDING_PURPOSE_MARKERS:
        if marker in text:
            return marker
    return None


def _tally_by_type(items: list[dict[str, Any]]) -> dict[str, int]:
    """항목들을 "유형" 값별로 센다 (첫 등장 순서 유지, 이중 집계 없음)."""
    counts: Counter[str] = Counter()
    for item in items:
        counts[str(item.get("유형", ""))] += 1
    return dict(counts)


def _build_funding_repeat_tag(disclosures: list[dict[str, Any]]) -> dict[str, Any] | None:
    """최근 6개월 공시흐름에서 유상증자ㆍCBㆍBW 합계가 2건 이상이면 생성한다.
    조달 목적(시설투자/연구개발 등)은 태그 생성 여부와 무관하며, 확인되는
    경우에만 근거에 건별로 괄호 표기한다.
    """
    matches = _filter_by_type_markers(disclosures, ("CB", "BW", "유상증자"))
    if len(matches) < 2:
        return None
    fragments = []
    for item in matches:
        label = item.get("유형", "")
        purpose = _detect_funding_purpose(item)
        fragments.append(f"{label}({purpose})" if purpose else label)
    return _make_tag("자금조달반복형", ", ".join(fragments), len(matches))


def _build_management_control_tag(disclosures: list[dict[str, Any]]) -> dict[str, Any] | None:
    """대표이사변경+최대주주변경 동시 발생, 또는 둘 중 하나가 2회 이상이면
    생성한다. 임기만료/단순 사명변경/지주회사 조직개편으로 판단되는 건은
    제외한다.
    """
    ceo_changes = _exclude_by_text_markers(
        _filter_by_type_markers(disclosures, ("대표이사변경",)), _MANAGEMENT_CONTROL_EXCLUDE_MARKERS
    )
    owner_changes = _exclude_by_text_markers(
        _filter_by_type_markers(disclosures, ("최대주주변경",)), _MANAGEMENT_CONTROL_EXCLUDE_MARKERS
    )
    ceo_count, owner_count = len(ceo_changes), len(owner_changes)
    if not ((ceo_count >= 1 and owner_count >= 1) or ceo_count >= 2 or owner_count >= 2):
        return None

    parts = []
    if ceo_count:
        parts.append(f"대표이사 변경 {ceo_count}건")
    if owner_count:
        parts.append(f"최대주주 변경 {owner_count}건")
    return _make_tag("경영권변동형", ", ".join(parts), ceo_count + owner_count)


def _build_audit_opinion_tag(periodic_summary: list[dict[str, Any]]) -> dict[str, Any] | None:
    """최근 정기보고서 중 감사의견이 의견거절/부적정/한정이거나 계속기업
    불확실성이 기재된 보고서가 하나 이상 있으면 생성한다.
    """
    matches = []
    for report in periodic_summary:
        opinion = report.get("감사의견") or ""
        if any(marker in opinion for marker in _ADVERSE_AUDIT_OPINION_MARKERS + _GOING_CONCERN_MARKERS):
            matches.append(f"{report.get('보고서명', '')} 감사의견: {opinion}")
    if not matches:
        return None
    return _make_tag("회계부실형", "; ".join(matches), len(matches))


def _build_misconduct_tag(disclosures: list[dict[str, Any]]) -> dict[str, Any] | None:
    """횡령/배임(또는 텍스트상 확인되는 분식회계/내부회계관리제도 비적정)이
    하나 이상 확인되면 생성한다.
    """
    matches = _filter_by_type_markers(disclosures, _MISCONDUCT_TYPE_MARKERS)
    matched_ids = {id(item) for item in matches}
    for item in disclosures:
        if id(item) in matched_ids:
            continue
        if any(marker in _disclosure_text(item) for marker in _MISCONDUCT_TEXT_MARKERS):
            matches.append(item)
    if not matches:
        return None
    counts = _tally_by_type(matches)
    evidence = ", ".join(f"{type_name} {count}건" for type_name, count in counts.items())
    return _make_tag("부정행위형", evidence, len(matches))


def _report_year(report: dict[str, Any]) -> int | None:
    match = _PERIODIC_REPORT_YEAR_RE.search(report.get("보고서명", ""))
    return int(match.group(1)) if match else None


def _build_earnings_decline_tag(periodic_summary: list[dict[str, Any]]) -> dict[str, Any] | None:
    """정기보고서요약을 시간순(과거->최근)으로 비교해 아래 중 하나라도
    확인되면 생성한다: ①영업이익 흑자->적자 ②당기순이익 흑자->적자
    ③영업이익이 직전 보고서 대비 50% 이상 감소(흑자 유지 상태 포함).
    periodic_summary는 dart_service가 이미 최신순(내림차순)으로 정렬해
    반환하므로, 여기서 뒤집어 과거->최근 순으로 만든 뒤 인접한 두
    보고서씩 비교한다. ①과 ③은 같은 구간에서 중복 집계하지 않는다.

    회계연도가 다른 두 보고서는 비교하지 않는다(_PERIODIC_REPORT_YEAR_RE
    설명 참고 - 누적 기준이 회계연도 시작일마다 초기화되므로 직접 비교하면
    항상 급락처럼 보인다).
    """
    chronological = list(reversed(periodic_summary))  # 과거 -> 최근

    evidences: list[str] = []
    for previous, current in zip(chronological, chronological[1:]):
        if _report_year(previous) != _report_year(current):
            continue

        prev_op = (previous.get("주요실적") or {}).get("영업이익")
        curr_op = (current.get("주요실적") or {}).get("영업이익")
        if prev_op is not None and curr_op is not None and prev_op > 0:
            if curr_op < 0:
                evidences.append(
                    f"영업이익 {previous.get('보고서명', '')}({prev_op:,}) -> "
                    f"{current.get('보고서명', '')}({curr_op:,}) 흑자->적자 전환"
                )
            elif curr_op <= prev_op * _EARNINGS_DECLINE_RATIO:
                evidences.append(
                    f"영업이익 {previous.get('보고서명', '')}({prev_op:,}) -> "
                    f"{current.get('보고서명', '')}({curr_op:,}) 50% 이상 감소"
                )

        prev_ni = (previous.get("주요실적") or {}).get("당기순이익")
        curr_ni = (current.get("주요실적") or {}).get("당기순이익")
        if prev_ni is not None and curr_ni is not None and prev_ni > 0 and curr_ni < 0:
            evidences.append(
                f"당기순이익 {previous.get('보고서명', '')}({prev_ni:,}) -> "
                f"{current.get('보고서명', '')}({curr_ni:,}) 흑자->적자 전환"
            )

    if not evidences:
        return None
    return _make_tag("실적급락형", "; ".join(evidences), len(evidences))


def _build_legal_dispute_tag(disclosures: list[dict[str, Any]]) -> dict[str, Any] | None:
    """소송 제기/가압류/회생절차 개시/파산 신청 등 중요한 법적 분쟁이 하나
    이상 확인되면 생성한다. 단순 계약분쟁으로 텍스트에서 확인되는 건은
    제외한다.
    """
    matches = _exclude_by_text_markers(
        _filter_by_type_markers(disclosures, _LEGAL_DISPUTE_MARKERS), _LEGAL_DISPUTE_EXCLUDE_MARKERS
    )
    if not matches:
        return None
    counts = _tally_by_type(matches)
    evidence = ", ".join(f"{type_name} {count}건" for type_name, count in counts.items())
    return _make_tag("소송분쟁형", evidence, len(matches))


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


def _build_normal_case_summary(corp_name: str, reference_date: str) -> str:
    return f"{corp_name}은 {reference_date} 기준 최근 6개월간 시스템이 정의한 위험 패턴이 검출되지 않았다."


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
    # output/dataset/(실제 승격된 데이터셋)에 저장하는 경우에만 정상기업/
    # 관찰기업/위험기업 하위 폴더로 나눈다. dataset_pending/dataset_test는
    # 검수 전 대기열/테스트용이라 계속 평평한(flat) 구조를 유지한다.
    target_dir = dataset_dir / dataset_category(record.get("결과", "")) if dataset_dir == DATASET_DIR else dataset_dir
    target_dir.mkdir(parents=True, exist_ok=True)
    path = target_dir / f"{corp_code}_{reference_date}.json"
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
