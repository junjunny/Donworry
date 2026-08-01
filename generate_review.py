"""output/dataset/의 모든 JSON 파일을 모아 output/review.md와
output/review.csv를 생성하는 스크립트.

review.md는 표 형태이며, "뉴스검색키워드"가 비어있지 않은 행은
"⚠️ 뉴스 확인 필요"로 눈에 띄게 표시한다.
review.csv는 "공시흐름"/"패턴태그"/"뉴스검색키워드"처럼 배열/객체인
필드를 콤마로 구분된 문자열로 평탄화해서 저장한다.
"""

from __future__ import annotations

import csv
import json
from typing import Any

from config import DATASET_DIR, REVIEW_CSV_PATH, REVIEW_MD_PATH

COLUMNS: tuple[str, ...] = (
    "기업명",
    "결과",
    "결과발생일",
    "조사자",
    "공시흐름",
    "패턴태그",
    "관찰사항",
    "핵심Trigger",
    "한줄요약",
    "뉴스검색키워드",
)


def generate() -> None:
    records = _load_records()
    rows = [_flatten_record(record) for record in records]

    _write_markdown(rows)
    _write_csv(rows)


def _load_records() -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []
    # output/dataset/ 아래 정상기업/관찰기업/위험기업 세 하위 폴더를 모두
    # 포함해 재귀적으로 찾는다 (rglob은 하위 폴더가 없는 과거 평평한(flat)
    # 구조에서도 동일하게 동작한다).
    for path in sorted(DATASET_DIR.rglob("*.json")):
        try:
            records.append(json.loads(path.read_text(encoding="utf-8")))
        except json.JSONDecodeError as exc:
            print(f"[generate_review] {path} 파싱 실패, 건너뜀: {exc}")
    return records


def _flatten_record(record: dict[str, Any]) -> dict[str, str]:
    return {
        "기업명": str(record.get("기업명", "")),
        "결과": str(record.get("결과", "")),
        "결과발생일": str(record.get("결과발생일", "")),
        "조사자": str(record.get("조사자", "")),
        "공시흐름": _flatten_disclosures(record.get("공시흐름") or []),
        "패턴태그": _flatten_tags(record.get("패턴태그") or []),
        "관찰사항": str(record.get("관찰사항", "")),
        "핵심Trigger": str(record.get("핵심Trigger", "")),
        "한줄요약": str(record.get("한줄요약", "")),
        "뉴스검색키워드": ", ".join(str(k) for k in (record.get("뉴스검색키워드") or [])),
    }


def _flatten_disclosures(disclosures: list[dict[str, Any]]) -> str:
    return ", ".join(f"{item.get('날짜', '')} {item.get('유형', '')}".strip() for item in disclosures)


def _flatten_tags(tags: list[dict[str, Any]]) -> str:
    return ", ".join(str(tag.get("태그", "")) for tag in tags)


def _write_csv(rows: list[dict[str, str]]) -> None:
    with open(REVIEW_CSV_PATH, "w", encoding="utf-8-sig", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=COLUMNS)
        writer.writeheader()
        for row in rows:
            writer.writerow(row)


def _write_markdown(rows: list[dict[str, str]]) -> None:
    lines = [
        "| " + " | ".join(COLUMNS) + " |",
        "| " + " | ".join("---" for _ in COLUMNS) + " |",
    ]

    for row in rows:
        cells = []
        for column in COLUMNS:
            value = row[column].replace("|", "\\|").replace("\n", " ")
            if column == "뉴스검색키워드" and value:
                value = f"⚠️ 뉴스 확인 필요 ({value})"
            cells.append(value)
        lines.append("| " + " | ".join(cells) + " |")

    REVIEW_MD_PATH.write_text("\n".join(lines) + "\n", encoding="utf-8")


if __name__ == "__main__":
    generate()
    print(f"생성 완료: {REVIEW_MD_PATH}")
    print(f"생성 완료: {REVIEW_CSV_PATH}")
