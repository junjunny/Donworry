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

Extractive Prompt(원문 그대로만 옮기라는 지시)만으로는 hallucination을
막을 수 없으므로, LLM 응답 직후 Validation Layer(_validate_disclosure_flow)
를 거친다. 입력 데이터(raw_data["수시공시"])와 항목 단위로 대조해 (1)
공시번호 존재 여부 (2) 공시일 일치 여부 (3) 공시흐름 개수가 입력 개수를
넘지 않는지 (4) 근거가 입력 텍스트 안에 실제 있는지 (5) 존재하지 않는
공시유형을 만들지 않았는지를 검사한다. 검증에 실패한 항목은 예외를
던지지 않고 로그만 남긴 뒤 결과에서 제거하며, 응답 전체가 통째로
검증에 실패하면(항목이 하나도 안 남으면) LLM을 한 번 더 호출해 재시도한다.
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

# LLM 응답을 강제하는 JSON 스키마. OpenAI/Claude 모두 이 스키마의 구조화된
# 출력 기능을 지원하므로, 코드에서 마크다운 코드블록 등을 벗겨내는 불안정한
# 파싱을 하지 않아도 항상 이 구조의 유효한 JSON을 받는다.
#
# 패턴 태그는 여기서 다루지 않는다 - LLM은 공시흐름(날짜/유형/핵심내용/근거/
# 공시번호/출처링크) 추출만 담당하고, 패턴 태그 판단은 storage_service.py가
# 코드 로직으로 계산한다 (CLAUDE.md 핵심 원칙: LLM은 판단하지 않는다).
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
    },
    "required": ["기업명", "종목코드", "promptVersion", "공시흐름"],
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
    """raw_data["수시공시"]를 LLM에 입력해 공시흐름 JSON을 만든다.

    패턴 태그는 여기서 만들지 않는다 - storage_service.build_dataset_record()가
    이 함수의 결과("공시흐름")를 입력받아 코드 로직으로 "패턴태그"를 계산한다.

    Args:
        raw_data: dart_service.fetch_disclosures()가 반환한 dict
                  ({"기업명", "수시공시", "정기보고서"}). 정기보고서 데이터는
                  여기서 다루지 않는다.
        corp_code: 종목코드 (LLM 출력의 "종목코드"에 코드로 확정해 넣는다)
        backend: LLM 백엔드. 지정하지 않으면 OpenAIBackend를 사용한다.

    Returns:
        추출된 JSON(dict). LLM 호출이 재시도 후에도 계속 실패하면 예외를
        던지지 않고 None을 반환한다 (오류는 로그로 남긴다). "공시흐름"은
        Validation Layer를 통과한 항목만 남는다 (검증 실패 항목은 제거).
    """
    backend = backend or OpenAIBackend()
    corp_name = raw_data.get("기업명") or ""
    disclosures = raw_data.get("수시공시", [])

    prompt = _build_prompt(corp_name=corp_name, stock_code=corp_code, disclosures=disclosures)

    result: dict[str, Any] | None = None
    for attempt in range(1, MAX_API_RETRIES + 1):
        raw_text = _call_with_retry(lambda: backend.complete(prompt), description=f"{corp_code} 수시공시 LLM 추출")
        if raw_text is None:
            return None  # _call_with_retry가 이미 재시도를 다 소진한 뒤 실패한 것이므로 더 재시도해도 의미 없다

        try:
            candidate = json.loads(raw_text)
        except json.JSONDecodeError as exc:
            logger.error("%s LLM 응답이 유효한 JSON이 아닙니다, 건너뜀: %s", corp_code, exc)
            return None

        items = candidate.get("공시흐름", []) or []
        validated_items = _validate_disclosure_flow(items, disclosures, corp_code)

        # 원래 항목이 있었는데 전부 검증에 실패했다면(응답 자체가 통째로
        # 못쓸 정도로 나쁜 경우), 항목만 제거하지 않고 LLM을 다시 호출해본다.
        if items and not validated_items and attempt < MAX_API_RETRIES:
            logger.warning(
                "%s LLM이 반환한 공시흐름(%d건)이 검증을 전부 통과하지 못했습니다. 재시도합니다 (%d/%d).",
                corp_code, len(items), attempt, MAX_API_RETRIES,
            )
            continue

        candidate["공시흐름"] = validated_items
        result = candidate
        break

    if result is None:
        return None

    # 기업명/종목코드/promptVersion은 이미 코드가 확정적으로 알고 있는 값이므로,
    # LLM이 잘못 옮겨 적었을 가능성을 배제하기 위해 코드에서 강제로 덮어쓴다.
    result["기업명"] = corp_name
    result["종목코드"] = corp_code
    result["promptVersion"] = PROMPT_VERSION
    result.setdefault("공시흐름", [])
    return result


def _validate_disclosure_flow(
    items: list[dict[str, Any]],
    source_disclosures: list[dict[str, Any]],
    corp_code: str,
) -> list[dict[str, Any]]:
    """LLM이 반환한 "공시흐름" 각 항목을 입력 데이터(raw_data["수시공시"])와
    대조해 검증한다. 검증에 실패한 항목은 예외를 던지지 않고 로그만 남긴 뒤
    결과에서 제거한다 (한 항목의 hallucination이 전체 추출을 실패시키지 않는다).
    """
    if len(items) > len(source_disclosures):
        logger.warning(
            "%s LLM이 반환한 공시흐름(%d건)이 입력 수시공시(%d건)보다 많습니다. 중복/허위 항목을 제거합니다.",
            corp_code, len(items), len(source_disclosures),
        )

    source_by_no: dict[str, dict[str, Any]] = {}
    for source_item in source_disclosures:
        disclosure_no = str(source_item.get("공시번호", ""))
        if disclosure_no:
            source_by_no.setdefault(disclosure_no, source_item)

    validated: list[dict[str, Any]] = []
    seen_numbers: set[str] = set()

    for item in items:
        disclosure_no = str(item.get("공시번호", ""))
        reason = _find_validation_failure(item, disclosure_no, source_by_no)
        if reason is None and disclosure_no in seen_numbers:
            reason = "같은 공시번호가 공시흐름에 중복으로 등장함(3: 개수 검증)"

        if reason is not None:
            logger.warning(
                "%s LLM 추출 결과 검증 실패, 항목 제거: %s | 항목=%s",
                corp_code, reason, {k: item.get(k) for k in ("날짜", "유형", "공시번호")},
            )
            continue

        seen_numbers.add(disclosure_no)
        validated.append(item)

    return validated


def _find_validation_failure(
    item: dict[str, Any],
    disclosure_no: str,
    source_by_no: dict[str, dict[str, Any]],
) -> str | None:
    """검증 실패 사유를 문자열로 반환한다. 문제 없으면 None."""
    # 1) 공시번호가 입력 데이터에 존재하는지
    source = source_by_no.get(disclosure_no)
    if source is None:
        return f"입력 데이터에 없는 공시번호({disclosure_no!r})(1: 공시번호 검증)"

    # 2) 공시일이 입력 데이터와 일치하는지
    if item.get("날짜") != source.get("공시일"):
        return f"공시일 불일치(LLM={item.get('날짜')!r}, 원본={source.get('공시일')!r})(2: 공시일 검증)"

    # 4) 근거가 입력 텍스트(공시원문 우선, 없으면 보고서명) 안에 실제 존재하는지
    evidence = str(item.get("근거", "")).strip()
    source_text = f"{source.get('공시원문', '')} {source.get('보고서명', '')}"
    if not evidence or evidence not in source_text:
        return "근거가 입력 텍스트(공시원문/보고서명)에서 확인되지 않음(4: 근거 검증)"

    # 5) 존재하지 않는 공시유형을 생성하지 않았는지 (입력의 "유형태그"에 없는 값 사용 금지)
    allowed_types = set(source.get("유형태그", []))
    output_types = {t for t in str(item.get("유형", "")).split("ㆍ") if t}
    if not output_types or not output_types.issubset(allowed_types):
        return f"입력 유형태그{sorted(allowed_types)}에 없는 유형{sorted(output_types)} 생성(5: 유형 검증)"

    return None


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
