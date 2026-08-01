"""프로젝트 전역 설정.

- .env에서 API 키를 읽어온다 (키 자체는 절대 코드에 하드코딩하지 않는다).
- OpenDartReader 클라이언트를 초기화하고 재사용할 수 있게 제공한다.
- 모든 서비스 모듈이 공통으로 쓰는 경로/상수를 정의한다.
"""

from __future__ import annotations

import os
from pathlib import Path

import OpenDartReader
from dotenv import load_dotenv

load_dotenv()

# --- 경로 --------------------------------------------------------------
BASE_DIR = Path(__file__).resolve().parent
OUTPUT_DIR = BASE_DIR / "output"
RAW_DIR = OUTPUT_DIR / "raw"
DATASET_DIR = OUTPUT_DIR / "dataset"  # main.py: 사용자가 입력한 실제 케이스 저장 위치
DATASET_PENDING_DIR = OUTPUT_DIR / "dataset_pending"  # promote_dataset.py: 검수 대기 중인 케이스 저장 위치
DATASET_TEST_DIR = OUTPUT_DIR / "dataset_test"  # test_pipeline.py: 테스트 실행 결과 저장 위치
REPORT_DIR = OUTPUT_DIR / "report"  # main.py: Matcher/ActionGuide/Reporter가 생성한 report.json 저장 위치
PROMPT_DIR = BASE_DIR / "prompts"
EXTRACTION_PROMPT_PATH = PROMPT_DIR / "extraction_prompt.md"
TEST_LOG_PATH = OUTPUT_DIR / "test_log.txt"
REVIEW_MD_PATH = OUTPUT_DIR / "review.md"
REVIEW_CSV_PATH = OUTPUT_DIR / "review.csv"

RAW_DIR.mkdir(parents=True, exist_ok=True)
DATASET_DIR.mkdir(parents=True, exist_ok=True)
DATASET_PENDING_DIR.mkdir(parents=True, exist_ok=True)
DATASET_TEST_DIR.mkdir(parents=True, exist_ok=True)
REPORT_DIR.mkdir(parents=True, exist_ok=True)

# --- 공통 상수 ------------------------------------------------------------
MAX_API_RETRIES = 3  # DART / LLM 호출 실패 시 재시도 횟수

# --- LLM 설정 (ai_service.py가 사용) ---
# ai_service.LLMBackend 인터페이스로 분리되어 있어 아래 두 백엔드 설정을
# 동시에 두고, 실제 사용할 백엔드만 ai_service.py에서 선택한다.
# 현재 활성 백엔드는 OpenAI (제출 전 하이퍼클로바X 등으로 교체 예정).
ANTHROPIC_API_KEY: str | None = os.environ.get("ANTHROPIC_API_KEY")
ANTHROPIC_MODEL: str = os.environ.get("ANTHROPIC_MODEL", "claude-opus-4-8")

OPENAI_API_KEY: str | None = os.environ.get("OPENAI_API_KEY")
OPENAI_MODEL: str = os.environ.get("OPENAI_MODEL", "gpt-4o")

# --- DART -----------------------------------------------------------------
_dart_client: OpenDartReader.OpenDartReader | None = None


def get_dart_client() -> OpenDartReader.OpenDartReader:
    """OpenDartReader 클라이언트를 최초 1회 초기화하고 이후 재사용한다.

    DART_API_KEY는 .env 파일에서 로드한다 (방금 발급받은 키를 .env의
    DART_API_KEY=... 항목에 넣어두면 된다). 코드에는 키를 직접 적지 않는다.
    """
    global _dart_client
    if _dart_client is None:
        api_key = os.environ.get("DART_API_KEY")
        if not api_key:
            raise RuntimeError(
                "DART_API_KEY가 설정되어 있지 않습니다. 프로젝트 루트의 .env 파일에 "
                "DART_API_KEY=발급받은키 형태로 추가하세요."
            )
        _dart_client = OpenDartReader(api_key)
    return _dart_client
