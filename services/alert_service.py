"""alert_service.py — CEP(Complex Event Processing) 기반 실시간 알림 서비스.

파이프라인 상 위치:
    DART → Rule Engine(storage_service) → Matcher(matcher) → Reporter(reporter)
         → Alert Service(본 모듈)

Rule Engine이 이미 내린 판단(패턴태그, 결과)과 Matcher/Reporter가 만든 산출물
(유사사례, 행동가이드, 요약/해설)이 누적된 report 하나를 입력으로 받아,
사전에 정의된 CEP Rule Table(_CEP_RULES)을 순회하며 조건을 만족하는 이벤트만
Alert로 변환한다.

LLM을 호출하지 않는다. 모든 판단은 if문 / 딕셔너리 / 규칙표만으로 이루어지는
결정론적 로직이며, 동일한 report 입력에는 항상 동일한 Alert가 출력된다.

CEP 논문(Kolchinsky & Schuster, "Efficient Adaptive Detection of Complex Event
Patterns")의 구조에 대응시키면:
    _CEP_RULES        ≈ Evaluation Plan (미리 정의된 패턴 조합)
    generateAlert()   ≈ Evaluation Mechanism (스트림을 규칙에 대조)
    각 detect 함수      ≈ 개별 Complex Event 판정기
"""

from __future__ import annotations

import logging
from datetime import date, datetime, timedelta
from typing import Any, Literal

logger = logging.getLogger(__name__)

AlertLevel = Literal["INFO", "WARNING", "CRITICAL"]

# ---------------------------------------------------------------------------
# reporter.py의 감사의견 판단 로직을 재사용한다.
# (동일 로직이 두 곳에서 따로 관리되면 감사의견 판정 기준이 어긋날 수 있으므로,
#  가능하면 항상 reporter.py의 구현을 그대로 가져다 쓴다. import 경로가 다르면
#  아래 폴백 구현이 대신 쓰인다 — 폴백을 쓰는 경우 reporter.py와 로직이 실제로
#  같은지 한 번은 확인 필요.)
# ---------------------------------------------------------------------------
try:
    from services.reporter import _latest_audit_opinion  # type: ignore
except ImportError:  # pragma: no cover - reporter.py 경로/이름이 다를 때의 안전장치
    def _latest_audit_opinion(periodicReports: list[dict[str, Any]]) -> str | None:
        """정기보고서요약 리스트에서 가장 최근 감사의견을 반환한다. (폴백 구현)

        정기보고서요약은 최신순(내림차순)으로 정렬되어 있으므로 0번째가
        가장 최근 보고서다 (reporter.py의 _latest_audit_opinion과 동일 가정).
        """
        if not periodicReports:
            return None
        return periodicReports[0].get("감사의견")


# ---------------------------------------------------------------------------
# Rule 1: 자금조달 반복
# ---------------------------------------------------------------------------
_FUNDING_DISCLOSURE_TYPES = {"CB", "BW", "유상증자", "전환사채", "신주인수권부사채"}
_FUNDING_WINDOW_DAYS = 30
_FUNDING_MIN_COUNT = 2

# ---------------------------------------------------------------------------
# Rule 2: 경영권 변동
# ---------------------------------------------------------------------------
_CEO_CHANGE_TYPES = {"대표이사변경"}
_MAJOR_SHAREHOLDER_CHANGE_TYPES = {"최대주주변경"}
_MANAGEMENT_WINDOW_DAYS = 30

# ---------------------------------------------------------------------------
# Rule 4: 부정행위 (횡령ㆍ배임)
# ---------------------------------------------------------------------------
_FRAUD_DISCLOSURE_TYPES = {"횡령", "배임", "횡령ㆍ배임", "횡령·배임"}
_FRAUD_PATTERN_TAG = "부정행위형"


# ---------------------------------------------------------------------------
# 공통 헬퍼
# ---------------------------------------------------------------------------
def _parseDate(value: str) -> date | None:
    """'YYYY-MM-DD' 형식 문자열을 date로 변환한다. 형식이 다르면 None."""
    try:
        return datetime.strptime(value.strip(), "%Y-%m-%d").date()
    except (ValueError, AttributeError):
        logger.debug("날짜 파싱 실패, 해당 공시는 건너뜀: %r", value)
        return None


def _disclosureDatesByType(report: dict[str, Any], types: set[str]) -> list[date]:
    """공시흐름에서 주어진 유형에 해당하는 날짜만 추려 반환한다."""
    disclosures = report.get("공시흐름") or []
    dates: list[date] = []
    for item in disclosures:
        if item.get("유형") in types:
            parsed = _parseDate(item.get("날짜", ""))
            if parsed is not None:
                dates.append(parsed)
    return dates


def _countRecentEvents(dates: list[date], windowDays: int) -> int:
    """가장 최근 날짜를 기준으로, 그로부터 windowDays일 이전까지 발생한 이벤트 수를 센다."""
    if not dates:
        return 0
    latest = max(dates)
    threshold = latest - timedelta(days=windowDays)
    return sum(1 for d in dates if threshold <= d <= latest)


def _hasPairWithinWindow(datesA: list[date], datesB: list[date], windowDays: int) -> bool:
    """두 날짜 목록에서 windowDays일 이내로 붙어있는 쌍이 하나라도 있으면 True."""
    return any(abs((a - b).days) <= windowDays for a in datesA for b in datesB)


def _determineAlertLevel(patternTags: list[str] | None) -> AlertLevel:
    """PatternTag 개수 기준으로 기본 AlertLevel을 정한다.
    - 0~1개: INFO
    - 2개 이상: WARNING
    (Rule 3, 4는 이 함수를 거치지 않고 항상 CRITICAL로 고정된다.)
    """
    tagCount = len(patternTags or [])
    return "WARNING" if tagCount >= 2 else "INFO"


def _buildAlert(
    report: dict[str, Any],
    *,
    event: str,
    reason: str,
    action: str,
    level: AlertLevel,
) -> dict[str, Any]:
    """모든 detect 함수가 공통으로 사용하는 Alert 출력 스키마."""
    return {
        "기업명": report.get("기업명", ""),
        "AlertLevel": level,
        "Event": event,
        "Reason": reason,
        "Action": action,
        "Timestamp": datetime.now().isoformat(timespec="seconds"),
    }


# ---------------------------------------------------------------------------
# CEP Rule 1~5: 독립 함수로 구현
# ---------------------------------------------------------------------------
def detectFundingRepeat(report: dict[str, Any]) -> list[dict[str, Any]]:
    """Rule 1: 최근 30일 이내 CB/BW/유상증자성 공시가 2회 이상이면
    '자금조달 반복' 알림을 발생시킨다."""
    dates = _disclosureDatesByType(report, _FUNDING_DISCLOSURE_TYPES)
    recentCount = _countRecentEvents(dates, _FUNDING_WINDOW_DAYS)
    if recentCount < _FUNDING_MIN_COUNT:
        return []

    return [_buildAlert(
        report,
        event="자금조달 반복",
        reason=f"최근 {_FUNDING_WINDOW_DAYS}일 이내 CB/BW/유상증자성 공시 {recentCount}건",
        action="자금조달 이후 실제 자금 집행 여부 및 자금 사용 목적 확인",
        level=_determineAlertLevel(report.get("패턴태그")),
    )]


def detectManagementChange(report: dict[str, Any]) -> list[dict[str, Any]]:
    """Rule 2: 대표이사 변경과 최대주주 변경이 30일 이내에 함께 발생하면
    '경영권 변동' 알림을 발생시킨다."""
    ceoDates = _disclosureDatesByType(report, _CEO_CHANGE_TYPES)
    shareholderDates = _disclosureDatesByType(report, _MAJOR_SHAREHOLDER_CHANGE_TYPES)
    if not ceoDates or not shareholderDates:
        return []
    if not _hasPairWithinWindow(ceoDates, shareholderDates, _MANAGEMENT_WINDOW_DAYS):
        return []

    return [_buildAlert(
        report,
        event="경영권 변동",
        reason="대표이사 변경 + 최대주주 변경",
        action="최대주주 변경 공시 확인",
        level=_determineAlertLevel(report.get("패턴태그")),
    )]


def detectAuditRisk(report: dict[str, Any]) -> list[dict[str, Any]]:
    """Rule 3: 최신 감사의견이 '거절'이면 즉시 Critical Alert를 발생시킨다."""
    opinion = _latest_audit_opinion(report.get("정기보고서요약") or [])
    if not opinion or "거절" not in opinion:
        return []

    return [_buildAlert(
        report,
        event="감사의견 거절",
        reason=f"최신 감사의견: {opinion}",
        action="사업보고서 재무상태 및 상장폐지 요건 해당 여부 확인",
        level="CRITICAL",
    )]


def detectFraud(report: dict[str, Any]) -> list[dict[str, Any]]:
    """Rule 4: 횡령ㆍ배임 관련 공시(또는 부정행위형 패턴태그)가 있으면
    즉시 Critical Alert를 발생시킨다."""
    fraudDates = _disclosureDatesByType(report, _FRAUD_DISCLOSURE_TYPES)
    hasFraudTag = _FRAUD_PATTERN_TAG in (report.get("패턴태그") or [])
    if not fraudDates and not hasFraudTag:
        return []

    return [_buildAlert(
        report,
        event="횡령ㆍ배임",
        reason="횡령ㆍ배임 관련 공시 발생",
        action="추가 공시 및 거래소 조치(거래정지 등) 여부 확인",
        level="CRITICAL",
    )]


def detectReminder(report: dict[str, Any]) -> list[dict[str, Any]]:
    """Rule 5: Action Guide(다음확인공시)가 있으면, 사용자가 다음 공시를
    확인하도록 Reminder를 생성한다. 항목이 여러 개면 각각 별도 알림으로 만든다."""
    actionItems = (report.get("행동가이드") or {}).get("다음확인공시", [])
    if not actionItems:
        return []

    level = _determineAlertLevel(report.get("패턴태그"))
    reminders: list[dict[str, Any]] = []
    for item in actionItems:
        # action_guide.generateActionGuide()가 실제로 반환하는 형태:
        # {"공시": "반기보고서", "사유": "..."} (튜플이 아니라 dict).
        discType = item.get("공시", "")
        reasonText = item.get("사유", "")

        reminders.append(_buildAlert(
            report,
            event="다음 공시 확인 Reminder",
            reason=reasonText or f"{discType} 공시 확인 필요",
            action=f"{discType} 공시 확인",
            level=level,
        ))
    return reminders


# ---------------------------------------------------------------------------
# CEP Rule Table — 각 독립 함수를 하나의 표로 묶는다.
# ---------------------------------------------------------------------------
_CEP_RULES: tuple[dict[str, Any], ...] = (
    {"ruleId": "RULE_1_FUNDING_REPEAT", "detector": detectFundingRepeat},
    {"ruleId": "RULE_2_MANAGEMENT_CHANGE", "detector": detectManagementChange},
    {"ruleId": "RULE_3_AUDIT_RISK", "detector": detectAuditRisk},
    {"ruleId": "RULE_4_FRAUD", "detector": detectFraud},
    {"ruleId": "RULE_5_REMINDER", "detector": detectReminder},
)


def generateAlert(report: dict[str, Any]) -> list[dict[str, Any]]:
    """Rule Engine → Matcher → Reporter를 거쳐 완성된 report 하나를 받아,
    CEP Rule Table(_CEP_RULES)을 순회하며 조건에 맞는 모든 Alert를 생성해
    리스트로 반환한다. (동시에 여러 Rule이 발동하면 여러 개가 반환된다.)
    LLM을 호출하지 않으며, 순수하게 if / dict 기반 규칙만으로 판단한다.
    """
    alerts: list[dict[str, Any]] = []
    for rule in _CEP_RULES:
        try:
            alerts.extend(rule["detector"](report))
        except Exception:  # noqa: BLE001 - 규칙 하나가 실패해도 나머지는 계속 평가
            logger.exception("%s 평가 중 오류 발생, 해당 규칙은 건너뜀", rule["ruleId"])
    return alerts


# ---------------------------------------------------------------------------
# 데모 / 수동 테스트
# ---------------------------------------------------------------------------
if __name__ == "__main__":
    import json

    sampleReport: dict[str, Any] = {
        "기업명": "예시기업",
        "종목코드": "000000",
        "패턴태그": ["자금조달반복형", "경영권변동형"],
        "결과": "위험기업",
        "공시흐름": [
            {"날짜": "2026-06-05", "유형": "CB", "핵심내용": "제8회 CB 발행"},
            {"날짜": "2026-06-25", "유형": "CB", "핵심내용": "제9회 CB 발행"},
            {"날짜": "2026-07-01", "유형": "대표이사변경", "핵심내용": "대표이사 김OO → 이OO"},
            {"날짜": "2026-07-20", "유형": "최대주주변경", "핵심내용": "최대주주 변경"},
        ],
        "정기보고서요약": [
            {"사업연도": "2025", "감사의견": "적정"},
        ],
        "행동가이드": {
            "다음확인공시": [
                {"공시": "반기보고서", "사유": "자금조달 이후 실제 자금 집행 여부를 확인하기 위해"},
            ]
        },
    }

    for alert in generateAlert(sampleReport):
        print(json.dumps(alert, ensure_ascii=False, indent=2))
