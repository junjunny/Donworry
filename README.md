# 돈워리 (Don't Worry)



DART 공시 데이터를 기반으로, 보유 종목의 위험 신호를 자동 감지하고
**과거 유사 위험 사례와 비교**해 보여주는 AI Agent입니다.
"위험 점수 몇 점" 대신 "이 흐름은 과거 OO기업의 상장폐지 직전 흐름과
닮았습니다"라는 식으로, 근거를 확인할 수 있는 형태로 경고합니다.

## 핵심 원칙

- **LLM은 판단하지 않는다.** 공시 원문에서 사실을 추출하고, 결과를
  자연어로 설명하는 역할만 한다. 패턴 분류·유사사례 선정·행동가이드
  같은 판단은 전부 코드 로직(규칙 기반)이 내린다.
- **숫자 점수 대신 실제 사례로 보여준다.** 내부적으로 유사도 점수를
  계산하긴 하지만, 사용자에게는 절대 노출하지 않고 정렬 용도로만 쓴다.

## 아키텍처

```mermaid
flowchart LR
    A[Collector\ndart_service.py] --> B[Analyst LLM\nai_service.py]
    B --> C[Risk Reasoning Engine\nstorage_service.py]
    C --> P[(dataset_pending/)]
    P --> H{Human Validation\npromote_dataset.py}
    H --> DS[(dataset/)]
    DS --> D[Retriever\nmatcher.py]
    D --> E[Action Guide\naction_guide.py]
    E --> F[Reporter LLM\nreporter.py]
```

| 단계 | 모듈 | 역할 | LLM 호출 |
|---|---|---|---|
| Collector | `services/dart_service.py` | DART Open API에서 수시공시·정기보고서 원본만 수집 | 없음 |
| Analyst | `services/ai_service.py` | 공시 원문을 정해진 스키마로 구조화(추출 전용, 판단 없음) | 1회 |
| Risk Reasoning Engine | `services/storage_service.py` | 패턴태그·관찰사항·핵심Trigger·최종분류 등 파생 필드를 코드 규칙으로 계산, 기본적으로 `output/dataset_pending/`에 저장 | 없음 |
| Human Validation | `promote_dataset.py` | "조사자" 필드를 채운 검수 완료 사례만 `output/dataset_pending/` → `output/dataset/`으로 승격 | 없음 |
| Retriever | `services/matcher.py` | 검증 완료된 과거 위험사례(`output/dataset/위험기업/`)와 패턴·순서·밀집도를 비교해 Top3 매칭 | 없음 |
| Action Guide | `services/action_guide.py` | 매칭된 패턴태그를 기준으로 "다음에 확인할 공시" 체크리스트 생성 | 없음 |
| Reporter | `services/reporter.py` | 위 결과를 사람이 읽기 쉬운 요약·해설로 변환 (실패해도 나머지 결과는 정상 반환) | 1회 |

각 단계는 독립 모듈이며, LLM을 호출하는 코드는 모듈마다
`complete()` 함수 하나로 격리되어 있습니다. 대회 제출 전 OpenAI →
하이퍼클로바X로 교체할 때 이 함수만 바꾸면 됩니다.

새 케이스는 반드시 `dataset_pending/` → Human Validation → `dataset/`
순서를 거칩니다. 검수 없이 `dataset/`에 바로 쓰는 것은 `main.py`에
`--direct-dataset`을 명시했을 때만 허용되는 예외 동작입니다.

"결과"(result_label)는 `상장폐지`/`관리종목지정`/`거래정지`/
`주가급락-50%이상`/`주가급락-30~50%`/`투자주의환기`(KRX 등으로 실제
확인된 결과) 외에 `정상기업`(위험 패턴 미검출)과 `관찰기업`(패턴은
검출됐지만 확정된 실제 결과는 아직 없음)도 포함합니다. 이와 별개로
`storage_service.determine_final_classification()`이 패턴태그
개수·종류만으로 자동 계산하는 "최종분류" 필드가 모든 레코드에 추가로
채워지며, `output/dataset/`은 이 세 카테고리(`위험기업/`/`관찰기업/`/
`정상기업/`) 하위 폴더로 나뉘어 저장됩니다.

## 기술 스택

- **데이터 소스**: DART Open API (`OpenDartReader`)
- **LLM**: 현재 Claude / OpenAI API, 제출 전 하이퍼클로바X로 교체 예정
- **저장**: JSON 파일 (신규 케이스는 기본적으로 `output/dataset_pending/`에
  저장 → Human Validation 후 `output/dataset/`으로 승격) + 선택적
  Firestore 연동
- **예정**: Next.js / Firebase Functions 프런트엔드·배포

## 디렉터리 구조

```
services/
  dart_service.py      # Collector
  ai_service.py         # Analyst (LLM)
  storage_service.py    # Risk Reasoning Engine
  matcher.py             # Retriever
  action_guide.py        # Action Guide
  reporter.py             # Reporter (LLM)
main.py                 # Collector→...→Reporter 전체 파이프라인 CLI
                         # (기본: dataset_pending/에 저장, --direct-dataset으로 dataset/ 직접 저장)
promote_dataset.py      # dataset_pending/ 검수 완료 사례를 dataset/으로 승격 (Human Validation)
test_pipeline.py        # 파이프라인 배관 점검용 테스트 스크립트
output/
  raw/                   # DART 원본 수집 캐시
  dataset/                # 검증 완료된 사례. "결과"에 따라 3개 폴더로 나뉜다
    위험기업/               #   상장폐지 등 실제 결과가 확인된 사례 (Retriever가 비교 대상으로 사용)
    관찰기업/               #   패턴은 검출됐지만 확정된 실제 결과는 아직 없는 사례
    정상기업/               #   위험 패턴이 검출되지 않은 사례
  dataset_pending/        # 검수 대기 중인 신규 사례 (main.py 기본 저장 위치)
  dataset_test/           # test_pipeline.py 전용 저장 위치 (실 데이터와 분리)
  report/                 # main.py가 생성한 최종 report.json
```

## 실행 방법

```bash
# 0) 가상환경 생성 및 활성화
python -m venv .venv

# Windows
.venv\Scripts\activate

# Linux/macOS
source .venv/bin/activate

# 1) 의존성 설치
pip install -r requirements.txt

# 2) .env.example을 복사해 API 키 채우기
cp .env.example .env

# 3) 신규 사례 하나 수집 → 추출 → 위험 판단 → 유사사례/행동가이드/리포트까지 실행
#    기본적으로 output/dataset_pending/에 저장됩니다 (Human Validation 대기).
python main.py 005930 2026-07-22 관리종목지정

# 3-1) 검수를 건너뛰고 output/dataset/에 바로 저장해야 하면 --direct-dataset을 명시합니다.
python main.py 005930 2026-07-22 관리종목지정 --direct-dataset

# 4) 배관 점검 테스트 (output/dataset_test/에 저장, 실 데이터와 분리)
python test_pipeline.py

# 5) output/dataset_pending/의 검수 완료 사례("조사자" 필드를 채운 것)를
#    output/dataset/으로 승격
python promote_dataset.py
```

Linux 환경에서 pip로 설치한 numpy/pandas가 시스템 libstdc++를 못 찾는
경우가 있습니다. 이런 문제가 발생하면 `pip install --force-reinstall
numpy pandas`로 재설치를 시도하거나, `run.sh`(Linux 편의 실행
스크립트 — `LD_PRELOAD`로 우회, 예: `./run.sh main.py 005930
2026-07-22 관리종목지정`)를 대신 사용할 수 있습니다. 기본 실행 방법은
`run.sh`가 아니라 위의 `python ...` 명령입니다.

`main.py`는 Risk Reasoning Engine 실행 후, 그 결과(currentData)를 곧바로
`services/matcher.py` → `services/action_guide.py` → `services/reporter.py`
에 통과시켜 `output/report/{종목코드}_{기준일}.json`을 생성합니다. 이
세 함수(`findSimilarCases()` / `generateActionGuide()` / `generateReport()`)
는 독립적으로도 호출할 수 있습니다.
