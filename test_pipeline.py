"""main.py 파이프라인을 삼성전자(005930)로 실행하는 테스트 스크립트.

main.py(실제 케이스)와 결과가 섞이지 않도록, 이 스크립트는 항상
output/dataset_test/에 dataset JSON을 저장한다 (config.DATASET_TEST_DIR).
raw.json 수집 캐시(output/raw/)는 DART 원본 데이터 그대로이므로 실제
파이프라인과 공유한다.

콘솔에 다음을 모두 출력한다: 수집한 공시 개수, 정기보고서 개수, raw.json을
새로 가져왔는지 기존 파일을 재사용했는지, 생성된 JSON, 저장 위치.
콘솔 출력은 output/test_log.txt에도 그대로 저장하며, 실행할 때마다 덮어쓴다.

삼성전자는 매우 안정적인 대형주라 최근 6개월간 대상 8개 유형(유상증자/CB/BW/
대표이사변경/최대주주변경/횡령/배임/소송)의 수시공시가 실제로 0건일 수
있다. 그 경우에도 파이프라인이 끝까지 정상적으로 동작하는지(빈 배열을
정상 처리하는지) 확인하는 것 자체가 이 테스트의 목적이다.
"""

from __future__ import annotations

import json
import logging
import sys
from typing import TextIO

from config import DATASET_TEST_DIR, TEST_LOG_PATH
from main import run_pipeline

STOCK_CODE = "005930"  # 삼성전자
REFERENCE_DATE = "2026-07-22"
# 실제 상장폐지/관리종목 사례가 아니라, 파이프라인 배관(plumbing)을
# 점검하기 위한 테스트용 예시 라벨이다.
RESULT_LABEL = "주가급락-30~50%"


class _Tee:
    """write()를 여러 스트림에 동시에 전달한다 (print와 logging 출력을 파일에도 남기기 위함)."""

    def __init__(self, *streams: TextIO) -> None:
        self._streams = streams

    def write(self, data: str) -> int:
        for stream in self._streams:
            stream.write(data)
        return len(data)

    def flush(self) -> None:
        for stream in self._streams:
            stream.flush()


def main() -> None:
    TEST_LOG_PATH.parent.mkdir(parents=True, exist_ok=True)

    with open(TEST_LOG_PATH, "w", encoding="utf-8") as log_file:
        tee = _Tee(sys.stdout, log_file)
        original_stdout = sys.stdout
        sys.stdout = tee

        # logging 출력(WARNING/ERROR 등)도 같은 tee로 보내서, 콘솔에 보이는
        # 내용이 test_log.txt에도 빠짐없이 그대로 남게 한다.
        root_logger = logging.getLogger()
        root_logger.handlers.clear()
        handler = logging.StreamHandler(tee)
        handler.setFormatter(logging.Formatter("%(levelname)s %(name)s: %(message)s"))
        root_logger.addHandler(handler)
        root_logger.setLevel(logging.INFO)

        try:
            _run_test()
        finally:
            sys.stdout = original_stdout


def _run_test() -> None:
    print(f"=== 돈워리 파이프라인 테스트: 삼성전자({STOCK_CODE}) ===")
    print(f"referenceDate={REFERENCE_DATE}, resultLabel={RESULT_LABEL}")
    print(f"dataset 저장 위치(테스트 전용): {DATASET_TEST_DIR}\n")

    result = run_pipeline(STOCK_CODE, REFERENCE_DATE, RESULT_LABEL, dataset_dir=DATASET_TEST_DIR)

    raw_data = result["raw_data"]
    ad_hoc_count = len(raw_data.get("수시공시", []))
    periodic_count = len(raw_data.get("정기보고서", []))
    reused_text = "기존 raw.json 재사용 (DART 재호출 없음)" if result["raw_reused"] else "DART에서 새로 수집"

    print("--- 수집 결과 ---")
    print(f"raw.json 경로: {result['raw_path']}")
    print(f"raw.json 수집 방식: {reused_text}")
    print(f"수집한 수시공시 개수: {ad_hoc_count}건")
    print(f"수집한 정기보고서 개수: {periodic_count}건")

    print("\n--- 생성된 dataset JSON ---")
    print(json.dumps(result["record"], ensure_ascii=False, indent=2))

    print(f"\n저장 위치: {result['dataset_path']}")

    if result["report"] is not None:
        alerts = result["report"].get("alerts", [])
        if alerts:
            print(f"\nAlert {len(alerts)}건 발생:")
            for alert in alerts:
                print(f"  [{alert['AlertLevel']}] {alert['Event']} - {alert['Reason']}")


if __name__ == "__main__":
    main()
