"""Matcher(유사사례)와 Action Guide(행동가이드)가 이미 결정한 결과를,
사람이 이해하기 쉬운 리포트로 변환한다.

이 모듈은 판단(위험도/유사사례 선택/행동가이드 생성)을 하지 않는다.
그 판단은 전부 matcher.py / action_guide.py의 코드 로직이 이미 끝낸
상태로 들어온다. Reporter가 LLM을 쓰는 유일한 목적은 "해설" 2~3문장을
자연스러운 문장으로 만드는 것뿐이며(CLAUDE.md 핵심 원칙: LLM은 판단하지
않는다, 정보 추출과 설명만 한다), 그마저도 실패하면 해설만 빈 문자열로
두고 나머지는 정상 반환한다.

다른 LLM(하이퍼클로바X 등)으로 교체할 수 있도록, 실제 API를 호출하는
코드는 ExplanationBackend 구현체의 complete() 함수 하나로 격리되어 있다.
"""

from __future__ import annotations

import json
import logging
import time
from abc import ABC, abstractmethod
from pathlib import Path
from typing import Any

from config import DATASET_DIR, MAX_API_RETRIES, OPENAI_API_KEY, OPENAI_MODEL

logger = logging.getLogger(__name__)

_NO_MATCH_SUMMARY = "현재 기업과 유사한 검증 사례를 찾지 못했습니다."

_EXPLANATION_SYSTEM_PROMPT = """당신은 DART(전자공시시스템) 공시 흐름을 설명하는 도우미입니다.
아래 "입력 정보"만 사용해서, 현재 기업과 유사 사례 기업의 공시 흐름이 왜
비슷한지, 유사 사례 기업에서 어떤 흐름이 이어졌는지, 그래서 행동가이드의
공시를 왜 확인해야 하는지를 자연스럽게 연결하는 설명을 씁니다.

## 절대 원칙
- 입력 정보에 없는 새로운 사실을 만들어내지 않습니다.
- 추론하거나 예측하지 않습니다.
- 투자판단을 내리지 않습니다. "위험합니다", "매도해야 합니다", "상승할
  것입니다" 같은 표현은 쓰지 않습니다.
- "매칭근거", "한줄요약", "감사의견", "행동가이드"에 있는 내용만
  자연스럽게 연결해서 설명합니다. 그 외 정보는 언급하지 않습니다.
- 존댓말로, 2~3문장으로 씁니다.
- 설명 외의 다른 텍스트(인사말, 코드블록 표시 등) 없이 설명 본문만
  출력합니다.

## 입력 정보
{input_block}
"""


class ExplanationBackend(ABC):
    """해설 생성용 LLM 호출 인터페이스. 다른 LLM으로 교체하려면 이 클래스를 구현한다."""

    @abstractmethod
    def complete(self, prompt: str) -> str:
        """프롬프트를 LLM에 보내고, 설명 텍스트(문자열)를 반환한다."""


class OpenAIExplanationBackend(ExplanationBackend):
    """현재 활성 백엔드 (OpenAI API). 실제 API 호출 코드는 이 complete()
    함수 하나로 격리되어 있다 (제출 전 하이퍼클로바X 등으로 교체 예정).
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
        )
        return (response.choices[0].message.content or "").strip()


def generateReport(
    currentData: dict[str, Any],
    similarCases: list[dict[str, Any]],
    actionGuide: dict[str, Any],
    *,
    backend: ExplanationBackend | None = None,
    dataset_dir: Path = DATASET_DIR,
) -> dict[str, Any]:
    action_items = actionGuide.get("다음확인공시", [])

    if not similarCases:
        return {
            "요약": _NO_MATCH_SUMMARY,
            "해설": "",
            "유사사례": [],
            "행동가이드": action_items,
        }

    top_case = similarCases[0]
    explanation = _generate_explanation(
        current_data=currentData,
        top_case=top_case,
        action_items=action_items,
        backend=backend or OpenAIExplanationBackend(),
        dataset_dir=dataset_dir,
    )

    return {
        "요약": _build_summary(top_case),
        "해설": explanation,
        "유사사례": [_strip_internal_fields(case) for case in similarCases],
        "행동가이드": action_items,
    }


def _build_summary(top_case: dict[str, Any]) -> str:
    corp_name = top_case.get("기업", "")
    tags = ", ".join(top_case.get("일치태그", []))
    return f"현재 기업은 {corp_name}과 {tags} 패턴이 공통으로 확인되었습니다. 다음 공시를 지속적으로 확인하시기 바랍니다."


def _strip_internal_fields(case: dict[str, Any]) -> dict[str, Any]:
    """similarityScore 등 내부 정렬용 필드를 제거하고, 사용자에게 보여줄
    필드(기업/종목코드/일치태그/일치공시/매칭근거)만 남긴다."""
    keys = ("기업", "종목코드", "일치태그", "일치공시", "매칭근거")
    return {key: case[key] for key in keys if key in case}


def _load_case_dataset(stock_code: str, dataset_dir: Path) -> dict[str, Any] | None:
    matches = sorted(dataset_dir.glob(f"{stock_code}_*.json"))
    if not matches:
        return None
    try:
        return json.loads(matches[0].read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        logger.error("%s 사례 JSON 로드 실패: %s", stock_code, exc)
        return None


def _latest_audit_opinion(periodic_summary: list[dict[str, Any]]) -> str | None:
    """정기보고서요약은 최신순(내림차순)으로 정렬되어 있으므로 0번째가
    가장 최근 보고서다. 감사의견이 없으면 None을 반환한다."""
    if not periodic_summary:
        return None
    return periodic_summary[0].get("감사의견") or None


def _generate_explanation(
    current_data: dict[str, Any],
    top_case: dict[str, Any],
    action_items: list[dict[str, str]],
    backend: ExplanationBackend,
    dataset_dir: Path,
) -> str:
    case_dataset = _load_case_dataset(top_case.get("종목코드", ""), dataset_dir)
    one_line_summary = (case_dataset or {}).get("한줄요약", "")
    audit_opinion = _latest_audit_opinion((case_dataset or {}).get("정기보고서요약", []))

    prompt = _build_explanation_prompt(
        current_corp_name=current_data.get("기업명", ""),
        case_corp_name=top_case.get("기업", ""),
        matching_reasons=top_case.get("매칭근거", []),
        one_line_summary=one_line_summary,
        audit_opinion=audit_opinion,
        action_items=action_items,
    )

    text = _call_with_retry(lambda: backend.complete(prompt), description="해설 생성 LLM 호출")
    return text or ""


def _build_explanation_prompt(
    current_corp_name: str,
    case_corp_name: str,
    matching_reasons: list[str],
    one_line_summary: str,
    audit_opinion: str | None,
    action_items: list[dict[str, str]],
) -> str:
    lines = [
        f"- 현재 기업명: {current_corp_name}",
        f"- 유사사례 기업명: {case_corp_name}",
        f"- 매칭근거: {', '.join(matching_reasons)}",
        f"- 유사사례 한줄요약: {one_line_summary}",
    ]
    if audit_opinion:
        lines.append(f"- 유사사례 최근 감사의견: {audit_opinion}")
    action_text = ", ".join(f"{item.get('공시', '')}({item.get('사유', '')})" for item in action_items)
    lines.append(f"- 다음확인공시: {action_text}")

    input_block = "\n".join(lines)
    return _EXPLANATION_SYSTEM_PROMPT.format(input_block=input_block)


def _call_with_retry(func, *, description: str) -> str | None:
    """LLM API 호출을 최대 MAX_API_RETRIES(기본 3)회 재시도한다.

    재시도 후에도 계속 실패하면 예외를 던지지 않고 None을 반환한다
    (호출부는 이를 해설="" 로 처리하고, 요약/유사사례/행동가이드는 그대로
    정상 반환한다 - LLM 실패가 전체 리포트 생성을 막지 않는다).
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
    logger.error("%s 최종 실패, 해설 없이 진행: %s", description, last_exc)
    return None
