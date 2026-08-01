"""Matcher(유사사례)와 Action Guide(행동가이드)가 이미 결정한 결과를,
사람이 이해하기 쉬운 리포트로 변환한다.

이 모듈은 판단(위험도/유사사례 선택/행동가이드 생성)을 하지 않는다.
그 판단은 전부 matcher.py / action_guide.py의 코드 로직이 이미 끝낸
상태로 들어온다. Reporter가 LLM을 쓰는 유일한 목적은 "해설" 2~3문장을
자연스러운 문장으로 만드는 것뿐이며(CLAUDE.md 핵심 원칙: LLM은 판단하지
않는다, 정보 추출과 설명만 한다), 그마저도 실패하면 해설만 빈 문자열로
두고 나머지는 정상 반환한다.

프롬프트 지시문만으로는 LLM이 투자판단ㆍ예측 문장을 새어 내보내는 것을
막을 수 없으므로(실측으로 확인됨), LLM 응답 직후 validateExplanation()
으로 금지 표현 포함 여부를 검사하는 Validation Layer를 거친다. 검증에
실패하면 최대 1회 재생성하고, 그래도 실패하면 예외를 던지지 않고
해설=""로 처리한다 - 해설 하나 때문에 요약/유사사례/행동가이드까지
포함한 전체 리포트 생성이 실패해서는 안 된다.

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

from config import MAX_API_RETRIES, OPENAI_API_KEY, OPENAI_MODEL

logger = logging.getLogger(__name__)

_NO_MATCH_SUMMARY = "현재 기업과 유사한 검증 사례를 찾지 못했습니다."

_EXPLANATION_SYSTEM_PROMPT = """당신은 DART(전자공시시스템) 공시 흐름을 설명하는 도우미입니다.
아래 "입력 정보"에는 현재 기업 1곳과 유사 사례로 뽑힌 기업 {case_count}곳의
정보가 들어 있습니다. 이 정보만 사용해서, 현재 기업과 유사 사례 기업들의
공시 흐름이 왜 비슷한지, 유사 사례 기업들에서 어떤 흐름ㆍ결과로
이어졌는지, 그래서 행동가이드의 공시를 왜 확인해야 하는지를 자연스럽게
연결하는 설명을 씁니다.

## 절대 원칙
- 반드시 "현재 기업은 아래 {case_count}개 실제 사례와 공통적인 패턴을
  보였습니다."로 문장을 시작합니다.
- 입력 정보에 있는 유사 사례 {case_count}곳을 전부 종합해서 설명합니다.
  그중 한 곳(1위 사례)만 언급하고 나머지를 빠뜨리면 안 됩니다.
- 여러 사례에서 같은 패턴ㆍ공시유형ㆍ결과가 반복되면 "{case_count}개
  사례 모두"처럼 반복 여부를 적극적으로 표현합니다.
- 입력 정보에 없는 새로운 사실을 만들어내지 않습니다.
- 추론하거나 예측하지 않습니다.
- 투자판단을 내리지 않습니다. "위험합니다", "매도해야 합니다", "상승할
  것입니다" 같은 표현은 쓰지 않습니다.
- "유사사례", "매칭근거", "한줄요약", "감사의견", "행동가이드"에 있는
  내용만 자연스럽게 연결해서 설명합니다. 그 외 정보는 언급하지 않습니다.
- 존댓말로, 3~5문장으로 씁니다.
- 설명 외의 다른 텍스트(인사말, 코드블록 표시 등) 없이 설명 본문만
  출력합니다.

## 입력 정보
{input_block}
"""

# LLM 응답 직후 이 표현들이 포함되어 있으면 투자판단ㆍ예측 문장으로 보고
# Validation 실패로 판단한다 (validateExplanation() 참고).
_FORBIDDEN_EXPLANATION_MARKERS: tuple[str, ...] = (
    "위험합니다",
    "매도",
    "매수",
    "상승할",
    "하락할",
    "오를",
    "내릴",
    "보일 수 있습니다",
    "가능성이 높습니다",
    "예상됩니다",
    "전망됩니다",
    "반드시",
    "추천합니다",
)

_EXPLANATION_MAX_ATTEMPTS = 2  # 최초 생성 1회 + 검증 실패 시 재생성 최대 1회


def validateExplanation(text: str) -> bool:
    """해설 텍스트에 투자판단ㆍ예측성 표현이 없는지 검사한다.

    _FORBIDDEN_EXPLANATION_MARKERS 중 하나라도 포함되어 있으면 실패(False)
    다. 통과하면 True.
    """
    return not any(marker in text for marker in _FORBIDDEN_EXPLANATION_MARKERS)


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
) -> dict[str, Any]:
    action_items = actionGuide.get("다음확인공시", [])

    if not similarCases:
        return {
            "요약": _NO_MATCH_SUMMARY,
            "해설": "",
            "유사사례": [],
            "행동가이드": action_items,
        }

    try:
        explanation = _generate_explanation(
            current_data=currentData,
            similar_cases=similarCases,
            action_items=action_items,
            backend=backend or OpenAIExplanationBackend(),
        )
    except Exception:  # noqa: BLE001 - 해설 생성 중 예기치 못한 오류가 전체 리포트를 막으면 안 된다
        logger.exception("해설 생성 중 예상치 못한 오류, 해설 없이 진행합니다.")
        explanation = ""

    return {
        "요약": _build_summary(similarCases),
        "해설": explanation,
        "유사사례": [_strip_internal_fields(case) for case in similarCases],
        "행동가이드": action_items,
    }


def _common_items(lists: list[list[str]]) -> list[str]:
    """여러 목록에 공통으로 등장하는 항목만, 첫 번째 목록의 순서를 유지한
    채로 반환한다. Top3 사례들의 "일치태그"/"일치공시"처럼 사례별 목록을
    모아 "N개 사례 모두에 공통인 것"을 구할 때 쓴다."""
    if not lists:
        return []
    common = set(lists[0])
    for items in lists[1:]:
        common &= set(items)
    return [item for item in lists[0] if item in common]


def _build_summary(similar_cases: list[dict[str, Any]]) -> str:
    corp_names = ", ".join(case.get("기업", "") for case in similar_cases)
    common_tags = _common_items([case.get("일치태그", []) for case in similar_cases])
    if common_tags:
        tags_text = ", ".join(common_tags)
        return f"현재 기업은 {corp_names}와 {tags_text} 패턴이 공통으로 확인되었습니다. 다음 공시를 지속적으로 확인하시기 바랍니다."
    return f"현재 기업은 {corp_names}와 공통 패턴이 확인되었습니다. 다음 공시를 지속적으로 확인하시기 바랍니다."


def _strip_internal_fields(case: dict[str, Any]) -> dict[str, Any]:
    """similarityScore/datasetPath 등 내부 전용 필드를 제거하고, 사용자에게
    보여줄 필드(기업/종목코드/일치태그/일치공시/매칭근거)만 남긴다."""
    keys = ("기업", "종목코드", "일치태그", "일치공시", "매칭근거")
    return {key: case[key] for key in keys if key in case}


def _load_case_dataset(dataset_path: str) -> dict[str, Any] | None:
    """matcher.findSimilarCases()가 반환한 "datasetPath"로 정확히 그
    파일을 읽는다.

    종목코드로 다시 검색하지 않는 이유: 같은 종목코드로 시점이 다른
    dataset 파일이 여러 개 존재할 수 있는데, 종목코드만으로 다시 검색하면
    matcher가 실제로 채점(scoring)한 파일과 다른 파일을 불러올 수 있다
    (예: 알파벳/날짜순으로 가장 이른 파일을 잘못 집는 경우). datasetPath는
    matcher가 그 사례를 채점할 때 실제로 읽은 파일 경로이므로, 이 값을
    그대로 써야 "요약"/"매칭근거"가 가리키는 사례와 "해설"이 참고하는
    사례가 항상 같은 파일임이 보장된다.
    """
    if not dataset_path:
        return None
    path = Path(dataset_path)
    if not path.exists():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        logger.error("%s 사례 JSON 로드 실패: %s", dataset_path, exc)
        return None


def _latest_audit_opinion(periodic_summary: list[dict[str, Any]]) -> str | None:
    """정기보고서요약은 최신순(내림차순)으로 정렬되어 있으므로 0번째가
    가장 최근 보고서다. 감사의견이 없으면 None을 반환한다."""
    if not periodic_summary:
        return None
    return periodic_summary[0].get("감사의견") or None


def _generate_explanation(
    current_data: dict[str, Any],
    similar_cases: list[dict[str, Any]],
    action_items: list[dict[str, str]],
    backend: ExplanationBackend,
) -> str:
    """Top3(또는 그보다 적은 유사사례) 전체를 종합한 해설을 생성하고
    validateExplanation()으로 검증한다. 1위 사례만 참고하지 않는다.

    검증에 실패하면(투자판단ㆍ예측성 표현 포함 의심) 같은 프롬프트로 최대
    1회 재생성한다. 재생성도 실패하거나 LLM 호출 자체가 안 되면 예외를
    던지지 않고 빈 문자열을 반환한다 - 호출부는 이를 "해설 없이 나머지는
    정상 반환"으로 처리한다.
    """
    case_infos = []
    for case in similar_cases:
        case_dataset = _load_case_dataset(case.get("datasetPath", "")) or {}
        case_infos.append(
            {
                "기업명": case.get("기업", ""),
                "일치태그": case.get("일치태그", []),
                "일치공시": case.get("일치공시", []),
                "매칭근거": case.get("매칭근거", []),
                "결과": case_dataset.get("결과", ""),
                "한줄요약": case_dataset.get("한줄요약", ""),
                "감사의견": _latest_audit_opinion(case_dataset.get("정기보고서요약", [])),
            }
        )

    prompt = _build_explanation_prompt(
        current_corp_name=current_data.get("기업명", ""),
        case_infos=case_infos,
        action_items=action_items,
    )

    for attempt in range(1, _EXPLANATION_MAX_ATTEMPTS + 1):
        candidate = _call_with_retry(lambda: backend.complete(prompt), description="해설 생성 LLM 호출")
        if candidate is None:
            return ""  # 네트워크/API 재시도까지 이미 소진된 것이므로 더 재생성해도 의미 없다

        if validateExplanation(candidate):
            return candidate

        logger.warning(
            "해설 검증 실패(투자판단ㆍ예측성 표현 포함 의심), 재생성합니다 (%d/%d): %r",
            attempt, _EXPLANATION_MAX_ATTEMPTS, candidate,
        )

    logger.error("해설이 %d회 시도 후에도 검증을 통과하지 못해 해설 없이 진행합니다.", _EXPLANATION_MAX_ATTEMPTS)
    return ""


def _build_explanation_prompt(
    current_corp_name: str,
    case_infos: list[dict[str, Any]],
    action_items: list[dict[str, str]],
) -> str:
    common_tags = _common_items([info["일치태그"] for info in case_infos])
    common_types = _common_items([info["일치공시"] for info in case_infos])

    lines = [f"- 현재 기업명: {current_corp_name}"]
    for idx, info in enumerate(case_infos, start=1):
        lines.append(
            f"- 유사사례 {idx} 기업명: {info['기업명']} (결과: {info['결과']})"
        )
        lines.append(f"  - 매칭근거: {', '.join(info['매칭근거'])}")
        lines.append(f"  - 한줄요약: {info['한줄요약']}")
        if info["감사의견"]:
            lines.append(f"  - 최근 감사의견: {info['감사의견']}")
    if common_tags:
        lines.append(f"- {len(case_infos)}개 사례 공통 패턴: {', '.join(common_tags)}")
    if common_types:
        lines.append(f"- {len(case_infos)}개 사례 공통 공시유형: {', '.join(common_types)}")
    action_text = ", ".join(f"{item.get('공시', '')}({item.get('사유', '')})" for item in action_items)
    lines.append(f"- 다음확인공시: {action_text}")

    input_block = "\n".join(lines)
    return _EXPLANATION_SYSTEM_PROMPT.format(input_block=input_block, case_count=len(case_infos))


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
