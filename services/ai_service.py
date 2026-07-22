"""raw.json의 "수시공시" 데이터를 LLM에 넣어 정리된 JSON을 만드는 서비스.

CLAUDE.md 핵심 원칙: LLM은 판단하지 않는다. 정보 추출과 설명만 한다.
그래서 이 모듈이 LLM에게 시키는 일은 prompts/extraction_prompt.md에 정의된
"원문에 있는 사실만 정리하기"뿐이며, 위험도 판단이나 요약/인과관계 해석은
하지 않는다.

다른 LLM으로 교체할 수 있도록, 실제 LLM API를 호출하는 부분은 LLMBackend
인터페이스로 분리되어 있다. 각 구현체(OpenAIBackend, ClaudeBackend)에서
실제 API를 호출하는 코드는 complete() 함수 하나로 격리되어 있다 - 다른
LLM으로 교체할 때는 새 백엔드 클래스만 구현하고
analyze_ad_hoc_disclosures()의 기본 backend만 바꾸면 된다.

현재 활성 백엔드는 OpenAI(OpenAIBackend)이다. ClaudeBackend는 인터페이스가
실제로 여러 LLM을 지원한다는 것을 보여주는 대체 구현체로 함께 남겨둔다
(둘 다 lazy import이므로 사용하지 않는 백엔드의 SDK 패키지가 없어도 된다).
"""

from __future__ import annotations

import json
import logging
import time
from abc import ABC, abstractmethod
from typing import Any

from config import (
    ANTHROPIC_API_KEY,
    ANTHROPIC_MODEL,
    EXTRACTION_PROMPT_PATH,
    MAX_API_RETRIES,
    OPENAI_API_KEY,
    OPENAI_MODEL,
)

logger = logging.getLogger(__name__)

PROMPT_VERSION = "v1.0"

VALID_PATTERN_TAGS = (
    "자금조달반복형",
    "경영진리스크형",
    "실적급락형",
    "회계부실형",
    "부정행위형",
)

# LLM 응답을 강제하는 JSON 스키마. OpenAI/Claude 모두 이 스키마의 구조화된
# 출력 기능을 지원하므로, 코드에서 마크다운 코드블록 등을 벗겨내는 불안정한
# 파싱을 하지 않아도 항상 이 구조의 유효한 JSON을 받는다.
_OUTPUT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "기업명": {"type": "string"},
        "종목코드": {"type": "string"},
        "promptVersion": {"type": "string"},
        "공시흐름": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "날짜": {"type": "string"},
                    "유형": {"type": "string"},
                    "핵심내용": {"type": "string"},
                    "근거": {"type": "string"},
                    "공시번호": {"type": "string"},
                    "출처링크": {"type": "string"},
                },
                "required": ["날짜", "유형", "핵심내용", "근거", "공시번호", "출처링크"],
                "additionalProperties": False,
            },
        },
        "패턴태그후보": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "태그": {"type": "string", "enum": list(VALID_PATTERN_TAGS)},
                    "근거": {"type": "string"},
                },
                "required": ["태그", "근거"],
                "additionalProperties": False,
            },
        },
    },
    "required": ["기업명", "종목코드", "promptVersion", "공시흐름", "패턴태그후보"],
    "additionalProperties": False,
}


class LLMBackend(ABC):
    """LLM 호출 인터페이스. 다른 LLM으로 교체하려면 이 클래스를 구현한다."""

    @abstractmethod
    def complete(self, prompt: str) -> str:
        """프롬프트를 LLM에 보내고, 구조화된 JSON 문자열 응답을 반환한다."""


class OpenAIBackend(LLMBackend):
    """현재 활성 LLM 백엔드 (OpenAI API).

    다른 LLM으로 교체 예정이므로, 실제 API 호출 코드는 이 complete() 함수
    하나로 격리되어 있다.
    """

    def __init__(self, model: str = OPENAI_MODEL) -> None:
        self._model = model
        self._client: Any = None

    def complete(self, prompt: str) -> str:
        import openai  # 지연 import: 다른 백엔드 사용 시 openai 패키지가 없어도 되도록

        if self._client is None:
            if not OPENAI_API_KEY:
                raise RuntimeError(
                    "OPENAI_API_KEY가 설정되어 있지 않습니다. 프로젝트 루트의 .env 파일에 "
                    "OPENAI_API_KEY=발급받은키 형태로 추가하세요."
                )
            self._client = openai.OpenAI(api_key=OPENAI_API_KEY)

        response = self._client.chat.completions.create(
            model=self._model,
            messages=[{"role": "user", "content": prompt}],
            response_format={
                "type": "json_schema",
                "json_schema": {
                    "name": "disclosure_extraction",
                    "schema": _OUTPUT_SCHEMA,
                    "strict": True,
                },
            },
        )
        return response.choices[0].message.content or ""


class ClaudeBackend(LLMBackend):
    """대체 LLM 백엔드 (Claude API). 인터페이스가 여러 LLM을 지원한다는 것을
    보여주는 예시 구현체로 남겨둔다. 실제 API 호출 코드는 이 complete()
    함수 하나로 격리되어 있다.
    """

    def __init__(self, model: str = ANTHROPIC_MODEL) -> None:
        self._model = model
        self._client: Any = None

    def complete(self, prompt: str) -> str:
        import anthropic  # 지연 import: 다른 백엔드 사용 시 anthropic 패키지가 없어도 되도록

        if self._client is None:
            if not ANTHROPIC_API_KEY:
                raise RuntimeError(
                    "ANTHROPIC_API_KEY가 설정되어 있지 않습니다. 프로젝트 루트의 .env 파일에 "
                    "ANTHROPIC_API_KEY=발급받은키 형태로 추가하세요."
                )
            self._client = anthropic.Anthropic(api_key=ANTHROPIC_API_KEY)

        response = self._client.messages.create(
            model=self._model,
            max_tokens=8000,
            messages=[{"role": "user", "content": prompt}],
            output_config={"format": {"type": "json_schema", "schema": _OUTPUT_SCHEMA}},
        )
        return "".join(block.text for block in response.content if block.type == "text")


def analyze_ad_hoc_disclosures(
    raw_data: dict[str, Any],
    corp_code: str,
    backend: LLMBackend | None = None,
) -> dict[str, Any] | None:
    """raw_data["수시공시"]를 LLM에 입력해 공시흐름/패턴태그후보 JSON을 만든다.

    Args:
        raw_data: dart_service.fetch_disclosures()가 반환한 dict
                  ({"기업명", "수시공시", "정기보고서"}). 정기보고서 데이터는
                  여기서 다루지 않는다.
        corp_code: 종목코드 (LLM 출력의 "종목코드"에 코드로 확정해 넣는다)
        backend: LLM 백엔드. 지정하지 않으면 OpenAIBackend를 사용한다.

    Returns:
        추출된 JSON(dict). LLM 호출이 재시도 후에도 계속 실패하면 예외를
        던지지 않고 None을 반환한다 (오류는 로그로 남긴다).
    """
    backend = backend or OpenAIBackend()
    corp_name = raw_data.get("기업명") or ""
    disclosures = raw_data.get("수시공시", [])

    prompt = _build_prompt(corp_name=corp_name, stock_code=corp_code, disclosures=disclosures)

    raw_text = _call_with_retry(lambda: backend.complete(prompt), description=f"{corp_code} 수시공시 LLM 추출")
    if raw_text is None:
        return None

    try:
        result = json.loads(raw_text)
    except json.JSONDecodeError as exc:
        logger.error("%s LLM 응답이 유효한 JSON이 아닙니다, 건너뜀: %s", corp_code, exc)
        return None

    # 기업명/종목코드/promptVersion은 이미 코드가 확정적으로 알고 있는 값이므로,
    # LLM이 잘못 옮겨 적었을 가능성을 배제하기 위해 코드에서 강제로 덮어쓴다.
    result["기업명"] = corp_name
    result["종목코드"] = corp_code
    result["promptVersion"] = PROMPT_VERSION
    result.setdefault("공시흐름", [])
    result.setdefault("패턴태그후보", [])
    return result


def _build_prompt(corp_name: str, stock_code: str, disclosures: list[dict[str, Any]]) -> str:
    template = EXTRACTION_PROMPT_PATH.read_text(encoding="utf-8")
    disclosures_json = json.dumps(disclosures, ensure_ascii=False, indent=2)
    return (
        template.replace("{{CORP_NAME}}", corp_name)
        .replace("{{STOCK_CODE}}", stock_code)
        .replace("{{DISCLOSURES_JSON}}", disclosures_json)
    )


def _call_with_retry(func, *, description: str) -> str | None:
    """LLM API 호출을 최대 MAX_API_RETRIES회 재시도한다.

    재시도 후에도 계속 실패하면 예외를 던지지 않고 None을 반환하며 오류
    내용을 로그로 남긴다.
    """
    last_exc: Exception | None = None
    for attempt in range(1, MAX_API_RETRIES + 1):
        try:
            return func()
        except Exception as exc:  # noqa: BLE001 - LLM API 예외를 폭넓게 잡아 재시도한다
            last_exc = exc
            logger.warning("%s 실패 (시도 %d/%d): %s", description, attempt, MAX_API_RETRIES, exc)
            if attempt < MAX_API_RETRIES:
                time.sleep(1.0 * attempt)
    logger.error("%s 최종 실패, 건너뜀: %s", description, last_exc)
    return None


# TODO(나중에, 이 파일 아님): 반복 호출되는 실시간 매칭/설명 서비스를 만들 때
# 프롬프트 캐싱 적용 검토
