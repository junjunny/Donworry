"""DART(전자공시시스템)에서 원본 데이터만 가져오는 서비스.

이 모듈은 절대로 LLM을 호출하지 않는다. 오직 DART 데이터만 반환한다.

수시공시 각 항목에는 공시 제목(report_nm)뿐 아니라, DART "공시서류원본파일"
API(document.xml, OpenDartReader.document())로 조회한 공시 본문 발췌
("공시원문")도 함께 담는다. 이 API는 공시 제목이 아니라 실제 신고서
서식(예: 대표이사변경의 "변경사유", 소송의 "청구내용", 횡령ㆍ배임의
"사고발생내용")을 담고 있어, Analyst(ai_service.py)가 제목이 아니라 진짜
공시 원문을 근거로 추출할 수 있게 해준다. 원문 조회가 실패하거나 문서가
없으면 "공시원문"은 빈 문자열이 되며, 그 경우에도 파이프라인은 제목만
가지고 계속 동작한다(Analyst 프롬프트가 제목으로 폴백한다).

수시공시 유형 분류에 쓰인 키워드 패턴은 추측이 아니라, 실제 DART
list() 응답의 report_nm 값을 콘솔에 출력해 확인한 뒤 정한 것이다
(2026-07 기준, 전체시장/기간별 조회로 검증):
  - 유상증자: "유상증자결정", "주요사항보고서(유상증자결정)", "주요사항보고서(유무상증자결정)" 등
  - CB(전환사채): "주요사항보고서(전환사채권발행결정)" 등
  - BW(신주인수권부사채): "주요사항보고서(신주인수권부사채권발행결정)" 등
  - 대표이사변경: "대표이사변경", "대표이사(대표집행임원)변경(안내공시)" 등 (kind='I' 거래소공시)
  - 최대주주변경: "최대주주변경" (kind='I'). "최대주주등소유주식변동신고서"는 별개의
    정기적 지분변동 신고이므로 제외한다.
  - 횡령/배임: "횡령ㆍ배임혐의발생", "횡령ㆍ배임혐의진행사항", "횡령ㆍ배임사실확인" 등 (kind='I')
  - 소송: "주요사항보고서(소송등의제기)"(kind='B'), "소송등의제기ㆍ신청(...)"(kind='I') 등 -
    여러 kind에 걸쳐 나타나므로 kind로 미리 좁히지 않고 corp별 전체 목록에서
    report_nm 문자열로 필터링한다.
정기보고서 report_nm은 "사업보고서 (2025.12)" / "반기보고서 (2025.06)" /
"분기보고서 (2025.03|2025.09)" 형태이며, 괄호 안 연월로 bsns_year/reprt_code를
결정론적으로 계산할 수 있음을 실제 응답으로 확인했다.
"""

from __future__ import annotations

import logging
import re
import time
import warnings
from datetime import date, datetime, timedelta
from typing import Any, Callable, TypeVar

import pandas as pd
from bs4 import BeautifulSoup, XMLParsedAsHTMLWarning

from config import MAX_API_RETRIES, get_dart_client

# DART 공시서류원본파일은 HTML에 가까운 XML을 반환하는데, html.parser로
# 파싱하면 매번 이 경고가 뜬다. 의도적으로 html.parser를 쓰는 것이므로 끈다.
warnings.filterwarnings("ignore", category=XMLParsedAsHTMLWarning)

logger = logging.getLogger(__name__)

T = TypeVar("T")

# 수시공시 대상 8개 유형 -> report_nm에 포함되어 있으면 매칭되는 키워드(들).
# 하나의 공시가 여러 유형에 동시에 해당할 수 있다 (예: "횡령ㆍ배임혐의발생"은
# 횡령과 배임 둘 다에 매칭).
DISCLOSURE_TYPE_PATTERNS: dict[str, tuple[str, ...]] = {
    "유상증자": ("유상증자", "유무상증자"),
    "CB": ("전환사채",),
    "BW": ("신주인수권부사채",),
    "대표이사변경": ("대표이사",),
    "최대주주변경": ("최대주주변경",),
    "횡령": ("횡령",),
    "배임": ("배임",),
    "소송": ("소송",),
}

# 정기보고서 report_nm 패턴: "사업보고서 (2025.12)" 등
_PERIODIC_REPORT_RE = re.compile(r"^(사업보고서|반기보고서|분기보고서)\s*\((\d{4})\.(\d{2})\)$")
_REPRT_CODE_BY_TYPE_MONTH: dict[tuple[str, str], str] = {
    ("사업보고서", "12"): "11011",
    ("반기보고서", "06"): "11012",
    ("분기보고서", "03"): "11013",
    ("분기보고서", "09"): "11014",
}
MAX_PERIODIC_REPORTS = 4
AD_HOC_LOOKBACK_DAYS = 180  # 최근 6개월
PERIODIC_LOOKBACK_DAYS = 365 * 2  # 최대 4개를 채우기에 충분한 조회 기간
DART_DOCUMENT_URL = "https://dart.fss.or.kr/dsaf001/main.do?rcpNo={rcept_no}"

DOCUMENT_EXCERPT_MAX_CHARS = 2000  # 공시원문 발췌 최대 길이 (LLM 입력 크기를 예측 가능하게 유지)
# DART 공시서식 편집기가 쓰는 조건부 삽입 지시어/개행 이스케이프가, 해당
# 필드가 비어 있을 때 원문에 그대로 노출되는 경우가 있어 정제 단계에서
# 제거한다 (예: "◆click◆", "『...』 삽입", "&cr;", "*.dsl", "*.LCommon").
_DOCUMENT_NOISE_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"◆.*?◆"),
    re.compile(r"『.*?』\s*삽입"),
    re.compile(r"&cr;"),
    re.compile(r"\S+\.dsl"),
    re.compile(r"\S+\.LCommon"),
)

_ACCOUNT_NAMES: tuple[str, ...] = ("자산총계", "부채총계", "자본총계", "매출액", "영업이익", "당기순이익")


def fetch_disclosures(corp_code: str, reference_date: str) -> dict[str, list[dict[str, Any]]]:
    """referenceDate 기준 수시공시(최근 6개월)와 정기보고서(최대 4개)를 조회한다.

    Args:
        corp_code: 종목코드 (예: '005930')
        reference_date: 기준일, 'YYYY-MM-DD' 형식

    Returns:
        {"기업명": str | None, "수시공시": [...], "정기보고서": [...]}
        DART 호출 자체가 실패하면 예외를 던지지 않고 빈 리스트를 반환한다
        (오류는 로그로 남긴다). "기업명"은 수시공시 목록 조회 응답(corp_name
        컬럼)에서 함께 얻는 DART 데이터이며, 별도의 LLM 호출은 없다.
        "수시공시"의 각 항목에는 공시서류원본파일 API로 조회한 본문 발췌
        "공시원문"이 포함된다 (조회 실패 시 빈 문자열).
    """
    ref = _parse_reference_date(reference_date)

    corp_name, ad_hoc = _fetch_ad_hoc_disclosures(corp_code, ref)
    periodic = _fetch_periodic_reports(corp_code, ref)

    return {"기업명": corp_name, "수시공시": ad_hoc, "정기보고서": periodic}


# --- 수시공시 ----------------------------------------------------------


def _fetch_ad_hoc_disclosures(corp_code: str, reference_date: date) -> tuple[str | None, list[dict[str, Any]]]:
    dart = get_dart_client()
    start = reference_date - timedelta(days=AD_HOC_LOOKBACK_DAYS)

    # final=True -> DART API의 last_reprt_at='Y' : 정정된 건은 원본이 빠지고
    # 최신 정정본만 반환된다. (정정본은 자기 report_nm에 "[기재정정]" 등이
    # 그대로 붙어 나오며, 이는 별도 항목이 아니라 그 공시 자체의 최종본이다.)
    df = _call_with_retry(
        lambda: dart.list(corp_code, start=start.isoformat(), end=reference_date.isoformat(), final=True),
        description=f"{corp_code} 수시공시 목록 조회",
    )
    if df is None or df.empty:
        return None, []

    corp_name = str(df.iloc[0]["corp_name"]).strip() or None

    # report_nm은 추측하지 않고 실제 응답을 먼저 콘솔에 출력해 확인한다.
    unique_names = sorted({str(name).strip() for name in df["report_nm"]})
    print(f"[dart_service] {corp_code} 최근 6개월 원본 report_nm 목록 ({len(unique_names)}종):")
    for name in unique_names:
        print(f"  - {name}")

    items: list[dict[str, Any]] = []
    for _, row in df.iterrows():
        title = str(row["report_nm"]).strip()
        tags = _match_disclosure_types(title)
        if not tags:
            continue
        rcept_no = str(row["rcept_no"])
        items.append(
            {
                "공시일": _format_date(str(row["rcept_dt"])),
                "보고서명": title,
                "유형태그": tags,
                "공시번호": rcept_no,
                "출처링크": DART_DOCUMENT_URL.format(rcept_no=rcept_no),
                "공시원문": _fetch_document_excerpt(rcept_no),
            }
        )

    items.sort(key=lambda item: item["공시일"])  # 과거 -> 최근
    return corp_name, items


def _match_disclosure_types(title: str) -> list[str]:
    return [
        type_name
        for type_name, keywords in DISCLOSURE_TYPE_PATTERNS.items()
        if any(keyword in title for keyword in keywords)
    ]


def _fetch_document_excerpt(rcept_no: str) -> str:
    """공시서류원본파일 API(document.xml)로 공시 본문을 조회해 정제한다.

    반환된 원본은 DART 공시서식 XML/HTML이므로 태그를 제거해 순수
    텍스트만 남기고, 서식 편집기의 조건부 삽입 지시어 잔재를 지운 뒤
    DOCUMENT_EXCERPT_MAX_CHARS까지만 남긴다. 조회 자체가 실패하거나(문서
    없음 등) 결과가 비어 있으면 빈 문자열을 반환한다 - 이 함수 하나의
    실패로 해당 공시 항목 전체를 건너뛰지 않는다(제목만으로도 파이프라인은
    계속 동작해야 하므로).
    """
    dart = get_dart_client()
    xml_text = _call_with_retry(lambda: dart.document(rcept_no), description=f"{rcept_no} 공시원문 조회")
    if not xml_text:
        return ""

    text = " ".join(BeautifulSoup(xml_text, "html.parser").get_text(separator=" ", strip=True).split())
    for pattern in _DOCUMENT_NOISE_PATTERNS:
        text = pattern.sub(" ", text)
    text = " ".join(text.split())

    if len(text) > DOCUMENT_EXCERPT_MAX_CHARS:
        text = text[:DOCUMENT_EXCERPT_MAX_CHARS] + "…"
    return text


# --- 정기보고서 ----------------------------------------------------------


def _fetch_periodic_reports(corp_code: str, reference_date: date) -> list[dict[str, Any]]:
    dart = get_dart_client()
    start = reference_date - timedelta(days=PERIODIC_LOOKBACK_DAYS)

    df = _call_with_retry(
        lambda: dart.list(corp_code, start=start.isoformat(), end=reference_date.isoformat(), kind="A", final=True),
        description=f"{corp_code} 정기보고서 목록 조회",
    )
    if df is None or df.empty:
        return []

    candidates: list[dict[str, Any]] = []
    for _, row in df.iterrows():
        parsed = _parse_periodic_report_name(str(row["report_nm"]))
        if parsed is None:
            continue
        bsns_year, reprt_code = parsed
        candidates.append(
            {
                "보고서명": str(row["report_nm"]).strip(),
                "bsns_year": bsns_year,
                "reprt_code": reprt_code,
                "rcept_dt": str(row["rcept_dt"]),
            }
        )

    # 최신순으로 정렬해 최대 4개만 남긴다. 4개 미만이면 있는 만큼만 반환한다.
    candidates.sort(key=lambda c: c["rcept_dt"], reverse=True)
    candidates = candidates[:MAX_PERIODIC_REPORTS]

    reports = [_build_periodic_report(corp_code, candidate) for candidate in candidates]
    return reports


def _parse_periodic_report_name(name: str) -> tuple[int, str] | None:
    match = _PERIODIC_REPORT_RE.match(name.strip())
    if match is None:
        return None
    report_type, year, month = match.group(1), int(match.group(2)), match.group(3)
    reprt_code = _REPRT_CODE_BY_TYPE_MONTH.get((report_type, month))
    if reprt_code is None:
        return None
    return year, reprt_code


def _build_periodic_report(corp_code: str, candidate: dict[str, Any]) -> dict[str, Any]:
    """정기보고서 1건에 대해 finstate()로 주요계정을, report()로 감사의견을 채운다.

    재무제표/감사의견 조회가 재시도 후에도 실패하면 해당 값만 null로 남기고
    보고서 항목 자체는 건너뛰지 않는다 (보고서명은 이미 목록 조회로 확보했으므로).
    """
    dart = get_dart_client()
    label = candidate["보고서명"]
    bsns_year = candidate["bsns_year"]
    reprt_code = candidate["reprt_code"]

    fin_df = _call_with_retry(
        lambda: dart.finstate(corp_code, bsns_year, reprt_code=reprt_code),
        description=f"{corp_code} {label} 재무제표 조회",
    )
    opinion_df = _call_with_retry(
        lambda: dart.report(corp_code, "회계감사", bsns_year, reprt_code),
        description=f"{corp_code} {label} 감사의견 조회",
    )

    return {
        "보고서명": label,
        "주요실적": _extract_accounts(fin_df),
        "감사의견": _extract_audit_opinion(opinion_df),
    }


def _extract_accounts(fin_df: pd.DataFrame | None) -> dict[str, int | None]:
    accounts: dict[str, int | None] = {name: None for name in _ACCOUNT_NAMES}
    required_columns = {"fs_div", "account_nm", "thstrm_amount"}
    if fin_df is None or fin_df.empty or not required_columns.issubset(fin_df.columns):
        return accounts

    # 연결재무제표(CFS)를 우선 사용하고, 없으면 별도재무제표(OFS)를 사용한다.
    scoped = fin_df[fin_df["fs_div"] == "CFS"]
    if scoped.empty:
        scoped = fin_df[fin_df["fs_div"] == "OFS"]
    if scoped.empty:
        scoped = fin_df

    for name in _ACCOUNT_NAMES:
        # 당기순이익은 실제 계정명이 "당기순이익(손실)"이므로 startswith로 매칭한다.
        matched = scoped[scoped["account_nm"].str.startswith(name)]
        if not matched.empty:
            accounts[name] = _parse_amount(matched.iloc[0]["thstrm_amount"])
    return accounts


def _extract_audit_opinion(opinion_df: pd.DataFrame | None) -> str | None:
    """감사의견을 반환한다. 분기보고서처럼 감사의견 자체가 없는 경우(NaN)나
    빈 문자열은 모두 None으로 정규화한다 ("감사의견이 없는 경우 null 반환").

    DART 응답 행들 중 일부 분기는 adt_opinion 필드 자체가 아예 존재하지
    않는 경우가 실제로 있다 (해당 필드를 가진 행이 하나도 없으면
    DataFrame에 그 컬럼 자체가 생기지 않음) - 그런 경우도 null로 처리한다.
    """
    if opinion_df is None or opinion_df.empty or "adt_opinion" not in opinion_df.columns:
        return None
    value = opinion_df.iloc[0]["adt_opinion"]
    if pd.isna(value):
        return None
    opinion = str(value).strip()
    return opinion or None


def _parse_amount(value: Any) -> int | None:
    if value is None:
        return None
    text = str(value).replace(",", "").strip()
    if not text or text in {"-", "nan", "None"}:
        return None
    try:
        return int(text)
    except ValueError:
        try:
            return int(float(text))
        except ValueError:
            return None


# --- 공통 유틸 -----------------------------------------------------------


def _parse_reference_date(reference_date: str) -> date:
    try:
        return datetime.strptime(reference_date, "%Y-%m-%d").date()
    except ValueError as exc:
        raise ValueError(f"referenceDate는 'YYYY-MM-DD' 형식이어야 합니다: {reference_date!r}") from exc


def _format_date(yyyymmdd: str) -> str:
    """'20260722' -> '2026-07-22'. 이미 포맷된 값이 들어오면 그대로 반환한다."""
    text = yyyymmdd.strip()
    if len(text) == 8 and text.isdigit():
        return f"{text[0:4]}-{text[4:6]}-{text[6:8]}"
    return text


def _call_with_retry(func: Callable[[], T], *, description: str) -> T | None:
    """DART API 호출을 최대 MAX_API_RETRIES회 재시도한다.

    재시도 후에도 계속 실패하면 예외를 던지지 않고 None을 반환하며
    오류 내용을 로그로 남긴다 (호출부는 None을 '이 항목은 건너뜀'으로 처리한다).

    주의: OpenDartReader는 DART API가 상태코드 오류(예: 잘못된 파라미터,
    조회 결과 없음)를 반환해도 예외를 던지지 않고 콘솔에 출력만 한 뒤 빈
    DataFrame을 돌려주는 경우가 많다. 그런 경우는 이 함수 입장에서는
    "성공(빈 결과)"으로 취급되며, 여기서 재시도되는 것은 네트워크 오류 등
    실제로 예외가 발생하는 경우다.
    """
    last_exc: Exception | None = None
    for attempt in range(1, MAX_API_RETRIES + 1):
        try:
            return func()
        except Exception as exc:  # noqa: BLE001 - DART/네트워크 예외를 폭넓게 잡아 재시도한다
            last_exc = exc
            logger.warning("%s 실패 (시도 %d/%d): %s", description, attempt, MAX_API_RETRIES, exc)
            if attempt < MAX_API_RETRIES:
                time.sleep(1.0 * attempt)
    logger.error("%s 최종 실패, 건너뜀: %s", description, last_exc)
    return None
