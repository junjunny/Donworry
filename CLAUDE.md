# 프로젝트: 돈워리 (Don't Worry)

2026 미래에셋증권 AI 페스티벌 10회 주제3(공시 Agent) 출품작.
DART 공시 데이터 기반, 미래에셋 고객이 보유한 종목의 위험 신호를
자동 감지해 과거 유사 위험사례와 비교하며 경고하는 AI Agent.

## 핵심 원칙
- LLM은 판단하지 않는다. 정보 추출과 설명만 한다. 위험도 최종
  판단은 항상 코드 로직이 내린다.
- 숫자 점수 대신, 실제 과거 유사 사례를 비교해서 보여준다.

## 아키텍처
Collector(DART수집, dart_service.py) → Analyst(LLM, 추출전용,
ai_service.py) → Risk Reasoning Engine(패턴태그·최종분류를 코드
규칙으로 계산, storage_service.py) → Human Validation(조사자 검수,
promote_dataset.py) → Retriever(DNA Dataset인 output/dataset/에서
유사사례 검색, matcher.py) → Action Guide(action_guide.py) →
Reporter(사례+설명 출력, reporter.py)

## 기술 스택
Next.js / Firebase Functions / Firestore / DART API
(OpenDartReader) / LLM은 현재 Claude API, 제출 전 하이퍼클로바X로
교체 예정 (LLM 호출은 함수 하나로 격리해서 작성)
