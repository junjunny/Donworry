# OpenDartReader 조사 결과: 정기보고서 / 재무제표 / 감사의견

`.venv`에 설치된 `OpenDartReader==0.2.2` 소스와 실제 API 호출(삼성전자 005930)로 검증함.

## 1. 정기보고서(사업/반기/분기) 조회

두 가지 방법이 있음.

**(A) 공시 목록에서 정기보고서만 필터링** — `dart.list()`의 `kind='A'` (정기공시)
```python
df = dart.list('005930', start='2025-01-01', end='2026-07-21', kind='A')
```
결과의 `report_nm` 컬럼으로 "사업보고서" / "반기보고서" / "분기보고서" 구분.

**(B) 재무데이터를 연도+보고서코드로 직접 조회** — 실무적으로 더 많이 쓰는 방식. `reprt_code`로 보고서 종류 지정.

| reprt_code | 의미 |
|---|---|
| `11011` | 사업보고서 (연간) |
| `11012` | 반기보고서 |
| `11013` | 1분기보고서 |
| `11014` | 3분기보고서 |

## 2. 재무제표 추출

- **`dart.finstate(corp, bsns_year, reprt_code)`**
  단일회사 주요계정만 (자산총계, 부채총계 등 핵심 항목). 내부적으로 `fnlttSinglAcnt` API 호출.
- **`dart.finstate_all(corp, bsns_year, reprt_code, fs_div='CFS')`**
  단일회사 **전체** 재무제표 (모든 계정과목). 내부적으로 `fnlttSinglAcntAll` API 호출.
  `fs_div='CFS'`=연결재무제표, `'OFS'`=별도(개별)재무제표.

실제 테스트 결과 (삼성전자, 2025 사업보고서, `finstate`):
```
account_nm  thstrm_amount(당기)         frmtrm_amount(전기)
유동자산     247,684,612,000,000       227,062,266,000,000
자산총계     566,942,110,000,000       514,531,948,000,000
부채총계     130,621,773,000,000       112,339,878,000,000
```

## 3. 감사의견 추출

**`dart.report(corp, key_word, bsns_year, reprt_code)`**
사업보고서 안의 특정 항목을 키워드로 조회하는 함수. 감사의견은 `key_word='회계감사'`
(내부적으로 `accnutAdtorNmNdAdtOpinion` API 호출).

실제 테스트 결과 (삼성전자):
```
adtor(감사인)  adt_opinion(감사의견)  core_adt_matter(핵심감사사항)
삼정회계법인    적정의견              건설중인자산의 감가상각개시시점 평가...
```

`adt_opinion` 컬럼이 위험신호 판단 로직(예: 적정의견이 아니면 즉시 고위험 플래그)에
바로 쓸 수 있는 핵심 필드.

## 참고: `report()`가 지원하는 다른 key_word

`dart_report.py`의 `key_word_map`에 정의된 항목들 (일부):
- `'회계감사'` → 회계감사인의 명칭 및 감사의견
- `'감사용역'` → 감사용역체결현황
- `'최대주주변동'` → 최대주주 변동현황
- `'자기주식'` → 자기주식 취득 및 처분 현황
- `'배당'` → 배당에 관한 사항
- `'증자'` → 증자(감자) 현황

전체 목록은 `.venv/lib/python3.12/site-packages/OpenDartReader/dart_report.py`의
`key_word_map` 딕셔너리 참고.
