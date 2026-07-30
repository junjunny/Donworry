"""파이프라인 진입점.

DART 수집(dart_service) -> LLM 추출(ai_service) -> 파생 필드 계산/저장
(storage_service) 순서로 실행한다. 각 단계는 독립된 모듈이며, main.py는
그 순서만 조율한다.
"""

from __future__ import annotations

import argparse
import json
import logging
from datetime import datetime, timezone
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
from typing import Any

from config import DATASET_DIR, RAW_DIR
from services import ai_service, dart_service, storage_service

logger = logging.getLogger(__name__)

VALID_RESULT_LABELS: tuple[str, ...] = (
    "상장폐지",
    "관리종목지정",
    "거래정지",
    "주가급락-50%이상",
    "주가급락-30~50%",
    "투자주의환기",
)


def run_pipeline(
    corp_code: str,
    reference_date: str,
    result_label: str,
    *,
    result_source: list[str] = ("KRX",),
    use_firestore: bool = False,
    dataset_dir: Path = DATASET_DIR,
) -> dict[str, Any]:
    """전체 파이프라인을 실행하고 실행 결과 요약을 반환한다.

    Args:
        corp_code: 종목코드 (예: '005930')
        reference_date: 기준일 'YYYY-MM-DD'
        result_label: 결과 카테고리. VALID_RESULT_LABELS 중 하나.
        result_source: 결과("결과" 필드)의 근거 출처 목록 (예: ["KRX"], ["KRX", "DART"]).
                       DART 공시로도 확인되면 "DART"를 포함시킨다.
        use_firestore: True면 Firestore에도 dataset을 저장한다.
        dataset_dir: dataset JSON을 저장할 디렉터리. main.py CLI는 항상 기본값인
                     output/dataset/을 쓴다. test_pipeline.py는 실제 데이터와
                     섞이지 않도록 config.DATASET_TEST_DIR을 넘겨서 사용한다.

    Returns:
        {"raw_path", "raw_data", "raw_reused", "record", "dataset_path"}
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

    return {
        "raw_path": raw_path,
        "raw_data": raw_data,
        "raw_reused": raw_reused,
        "record": record,
        "dataset_path": dataset_path,
    }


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
    return parser.parse_args()


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    args = _parse_args()
    result = run_pipeline(args.corp_code, args.reference_date, args.result_label, use_firestore=args.firestore)
    print(json.dumps(result["record"], ensure_ascii=False, indent=2))
    print(f"저장 위치: {result['dataset_path']}")
