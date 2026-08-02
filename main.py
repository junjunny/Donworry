"""파이프라인 진입점.

DART 수집(dart_service) -> LLM 추출(ai_service) -> 파생 필드 계산/저장
(storage_service) -> 유사사례 매칭(matcher) -> 행동가이드(action_guide)
-> 리포트 생성(reporter) 순서로 실행한다. 각 단계는 독립된 모듈이며,
main.py는 그 순서만 조율한다.

Matcher/Action Guide/Reporter 단계는 dataset 구축이 끝난 뒤에 실행되며,
이 단계가 실패하더라도 이미 완료된 dataset 구축 결과(record/dataset_path)에는
영향을 주지 않는다 (report만 생성되지 않을 뿐 예외를 던지지 않는다).

dataset 저장 위치는 기본적으로 output/dataset_pending/이다 (Human
Validation 대기열). promote_dataset.py에서 "조사자" 필드를 채워 검수를
마쳐야 output/dataset/으로 승격된다. 검수 없이 output/dataset/에 바로
저장하려면 CLI에 --direct-dataset을 명시해야 한다 (기본 동작 아님).
"""

from __future__ import annotations

import argparse
import json
import logging
from datetime import datetime, timezone
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
from typing import Any

from config import DATASET_DIR, DATASET_PENDING_DIR, RAW_DIR, REPORT_DIR
from services import action_guide, ai_service, alert_service, dart_service, matcher, reporter, storage_service

logger = logging.getLogger(__name__)

VALID_RESULT_LABELS: tuple[str, ...] = (
    "상장폐지",
    "관리종목지정",
    "거래정지",
    "주가급락-50%이상",
    "주가급락-30~50%",
    "투자주의환기",
    "정상기업",  # 최근 6개월간 6개 위험 패턴이 모두 검출되지 않은 경우
    "관찰기업",  # 위험 패턴은 검출됐지만 위 5개 실제 결과는 아직 없는 경우
)


def run_pipeline(
    corp_code: str,
    reference_date: str,
    result_label: str,
    *,
    result_source: list[str] = ("KRX",),
    use_firestore: bool = False,
    dataset_dir: Path = DATASET_PENDING_DIR,
) -> dict[str, Any]:
    """전체 파이프라인을 실행하고 실행 결과 요약을 반환한다.

    Args:
        corp_code: 종목코드 (예: '005930')
        reference_date: 기준일 'YYYY-MM-DD'
        result_label: 결과 카테고리. VALID_RESULT_LABELS 중 하나. "정상기업"이면
                      storage_service가 6개 위험 패턴이 모두 검출되지 않았는지
                      코드로 검증한 뒤 고정된 결과설명/관찰사항을 채운다.
        result_source: 결과("결과" 필드)의 근거 출처 목록 (예: ["KRX"], ["KRX", "DART"]).
                       DART 공시로도 확인되면 "DART"를 포함시킨다.
        use_firestore: True면 Firestore에도 dataset을 저장한다.
        dataset_dir: dataset JSON을 저장할 디렉터리. 기본값은 Human Validation
                     대기열인 output/dataset_pending/이다 (CLAUDE.md 원칙: 새
                     케이스는 검수를 거쳐야 output/dataset/에 들어간다).
                     main.py CLI에서 --direct-dataset을 쓰면 output/dataset/에
                     직접 저장하도록 config.DATASET_DIR을 넘긴다. test_pipeline.py는
                     실제 데이터와 섞이지 않도록 config.DATASET_TEST_DIR을 넘겨서
                     사용한다.

    Returns:
        {"raw_path", "raw_data", "raw_reused", "record", "dataset_path",
         "report", "report_path"}. report/report_path는 Matcher/Action
        Guide/Reporter 단계가 실패하면 None이 된다 (dataset 구축 결과는
        영향받지 않는다). report가 생성되면 report["alerts"]에 Alert
        Service(CEP)가 만든 알림 목록도 포함된다.
    """
    if result_label not in VALID_RESULT_LABELS:
        raise ValueError(f"resultLabel은 {VALID_RESULT_LABELS} 중 하나여야 합니다: {result_label!r}")

    # 1) & 2) raw.json이 있으면 재사용, 없으면 dart_service로 수집 후 저장
    raw_path, raw_data, raw_reused = _load_or_fetch_raw(corp_code, reference_date)

    # 3) 수시공시를 ai_service에 입력해서 결과 JSON 생성
    ai_result = ai_service.analyze_ad_hoc_disclosures(raw_data, corp_code)
    if ai_result is None:
        logger.error("%s LLM 추출에 최종 실패했습니다. 공시흐름 없이 나머지 필드만 채웁니다.", corp_code)
        ai_result = {
            "기업명": raw_data.get("기업명", ""),
            "종목코드": corp_code,
            "promptVersion": ai_service.PROMPT_VERSION,
            "공시흐름": [],
        }

    # 4) storage_service로 파생 필드를 추가하고 dataset JSON 저장
    record = storage_service.build_dataset_record(
        ai_result, raw_data, result_label, reference_date, result_source=list(result_source)
    )
    dataset_path = storage_service.save_dataset(
        record, corp_code, reference_date, use_firestore=use_firestore, dataset_dir=dataset_dir
    )

    # 5) Matcher -> Action Guide -> Reporter까지 실행해 report.json을 만든다.
    # dataset 구축은 이미 끝난 뒤이므로, 이 단계가 실패해도 record/dataset_path는
    # 그대로 유지된다 (기존 dataset 구축 기능이 깨지지 않도록 예외를 여기서 흡수한다).
    report: dict[str, Any] | None = None
    report_path: Path | None = None
    try:
        report = _build_report(record)
        report_path = _save_report(report, corp_code, reference_date)
    except Exception:
        logger.exception(
            "%s Matcher/Action Guide/Reporter 파이프라인 실패, report 생성 없이 진행합니다.", corp_code
        )

    return {
        "raw_path": raw_path,
        "raw_data": raw_data,
        "raw_reused": raw_reused,
        "record": record,
        "dataset_path": dataset_path,
        "report": report,
        "report_path": report_path,
    }


def _build_report(current_data: dict[str, Any]) -> dict[str, Any]:
    """Risk Engine이 만든 record(currentData)를 Matcher -> Action Guide ->
    Reporter 순서로 통과시켜 최종 report를 만들고, Alert Service(CEP)까지
    실행해 report["alerts"]에 담는다.

    reporter.generateReport()의 반환값(요약/해설/유사사례/행동가이드)에는
    alert_service가 필요로 하는 공시흐름ㆍ패턴태그ㆍ정기보고서요약이 없으므로
    (사람이 읽는 리포트용으로 축약된 형태), alert_service에는 reporter의
    반환값이 아니라 current_data(Risk Engine 원본 record)와 guide를 그대로
    넘긴다."""
    pattern_tags = [tag.get("태그", "") for tag in current_data.get("패턴태그", [])]

    similar_cases = matcher.findSimilarCases(current_data)
    guide = action_guide.generateActionGuide(pattern_tags)
    report = reporter.generateReport(current_data, similar_cases, guide)
    report["alerts"] = alert_service.generateAlert({
        "기업명": current_data.get("기업명", ""),
        "공시흐름": current_data.get("공시흐름", []),
        "패턴태그": pattern_tags,
        "정기보고서요약": current_data.get("정기보고서요약", []),
        "행동가이드": guide,
    })
    return report


def _save_report(report: dict[str, Any], corp_code: str, reference_date: str) -> Path:
    REPORT_DIR.mkdir(parents=True, exist_ok=True)
    path = REPORT_DIR / f"{corp_code}_{reference_date}.json"
    path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    return path


def _load_or_fetch_raw(corp_code: str, reference_date: str) -> tuple[Path, dict[str, Any], bool]:
    """raw.json이 이미 있으면 재사용하고, 없으면 DART를 호출해 새로 만든다."""
    raw_path = RAW_DIR / f"{corp_code}_{reference_date}.json"

    if raw_path.exists():
        raw_data = json.loads(raw_path.read_text(encoding="utf-8"))
        return raw_path, raw_data, True

    fetched = dart_service.fetch_disclosures(corp_code, reference_date)
    raw_data: dict[str, Any] = {
        "corpCode": corp_code,
        "referenceDate": reference_date,
        "collectedAt": datetime.now(timezone.utc).isoformat(),
        "dartVersion": _get_dart_version(),
        **fetched,
    }
    raw_path.write_text(json.dumps(raw_data, ensure_ascii=False, indent=2), encoding="utf-8")
    return raw_path, raw_data, False


def _get_dart_version() -> str:
    try:
        return version("OpenDartReader")
    except PackageNotFoundError:
        return "unknown"


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="DART 공시 기반 위험 사례 데이터셋 생성")
    parser.add_argument("corp_code", help="종목코드 (예: 005930)")
    parser.add_argument("reference_date", help="기준일 'YYYY-MM-DD'")
    parser.add_argument("result_label", choices=VALID_RESULT_LABELS, help="결과 카테고리")
    parser.add_argument("--firestore", action="store_true", help="Firestore에도 저장")
    parser.add_argument(
        "--direct-dataset",
        action="store_true",
        help="Human Validation(promote_dataset.py)을 건너뛰고 output/dataset/에 직접 저장한다. "
        "지정하지 않으면 기본값인 output/dataset_pending/에 저장된다.",
    )
    return parser.parse_args()


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    args = _parse_args()
    dataset_dir = DATASET_DIR if args.direct_dataset else DATASET_PENDING_DIR
    result = run_pipeline(
        args.corp_code,
        args.reference_date,
        args.result_label,
        use_firestore=args.firestore,
        dataset_dir=dataset_dir,
    )
    print(json.dumps(result["record"], ensure_ascii=False, indent=2))
    print(f"저장 위치: {result['dataset_path']}")
    if result["report_path"] is not None:
        print(f"리포트 저장 위치: {result['report_path']}")
        alerts = (result["report"] or {}).get("alerts", [])
        if alerts:
            print(f"Alert {len(alerts)}건 발생:")
            for alert in alerts:
                print(f"  [{alert['AlertLevel']}] {alert['Event']} - {alert['Reason']}")
