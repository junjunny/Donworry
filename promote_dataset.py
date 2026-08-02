"""output/dataset_pending/의 JSON을 검수 완료 여부와 함께 검사한 뒤
output/dataset/으로 승격(이동)시키는 스크립트.

각 파일에 대해 순서대로 다음을 검사한다:
1) "조사자" 필드가 존재하지 않으면 이동을 중단한다.
2) "조사자" 필드가 빈 문자열("")이면 이동을 중단한다.
3) "패턴태그" 배열이 비어있으면 경고만 출력하고, 계속 진행할지(Y/N)를
   사용자에게 확인한다. 단, "결과"가 "정상기업"이면 패턴태그가 비어있는
   것이 정상적인 판정 결과이므로 경고하지 않는다.
검사를 통과한 파일은 output/dataset/ 아래 "결과" 값에 따라 정상기업/
관찰기업/위험기업 세 하위 폴더 중 하나로 이동한다
(storage_service.dataset_category() 참고). 하나 이상 이동에 성공하면
review.md/review.csv를 다시 생성한다.
"""

from __future__ import annotations

import argparse
import json
import shutil
from pathlib import Path
from typing import Any

import generate_review
from config import DATASET_DIR, DATASET_PENDING_DIR
from services import storage_service


def promote_all(filenames: list[str] | None = None, *, assume_yes: bool = False) -> int:
    """대상 JSON 파일들을 검사한 뒤 승격한다.

    filenames가 주어지면 output/dataset_pending/ 안의 해당 파일들만,
    없으면 output/dataset_pending/*.json 전체를 대상으로 한다.
    assume_yes=True면 Y/N 확인을 모두 예(Y)로 간주한다 (자동화용).

    Returns:
        승격(이동)에 성공한 파일 수
    """
    targets = _resolve_targets(filenames)
    if not targets:
        print("이동할 대상 JSON 파일이 없습니다.")
        return 0

    promoted = 0
    for path in targets:
        if _promote_one(path, assume_yes=assume_yes):
            promoted += 1

    if promoted:
        generate_review.generate()
        print(f"review.md / review.csv 재생성 완료: {generate_review.REVIEW_MD_PATH}, {generate_review.REVIEW_CSV_PATH}")

    print(f"완료: 총 {len(targets)}개 중 {promoted}개 승격")
    return promoted


def _resolve_targets(filenames: list[str] | None) -> list[Path]:
    if not filenames:
        return sorted(DATASET_PENDING_DIR.glob("*.json"))

    targets: list[Path] = []
    for name in filenames:
        path = DATASET_PENDING_DIR / name
        if not path.exists():
            print(f"[건너뜀] {name}: output/dataset_pending/에 존재하지 않습니다.")
            continue
        targets.append(path)
    return targets


def _promote_one(path: Path, *, assume_yes: bool) -> bool:
    try:
        record = _load_record(path)
    except (OSError, json.JSONDecodeError) as exc:
        print(f"[실패] {path.name}: 파일을 읽을 수 없습니다 ({exc}).")
        return False

    if not isinstance(record, dict):
        print(f"[실패] {path.name}: JSON 최상위가 객체(dict)가 아닙니다.")
        return False

    if "조사자" not in record:
        print("조사자 필드가 존재하지 않습니다.")
        return False

    investigator = record["조사자"]
    if investigator == "":
        print("조사자 필드가 비어있어 이동할 수 없습니다.")
        return False

    pattern_tags = record.get("패턴태그") or []
    if not pattern_tags and record.get("결과") != storage_service.NORMAL_CASE_LABEL:
        print(f"[경고] {path.name}: 패턴태그가 비어있습니다.")
        if not _confirm(f"{path.name}을(를) 계속 진행하시겠습니까? (Y/N): ", assume_yes=assume_yes):
            print(f"[건너뜀] {path.name}: 사용자가 진행을 취소했습니다.")
            return False

    destination = DATASET_DIR / storage_service.dataset_category(record.get("결과", "")) / path.name
    destination.parent.mkdir(parents=True, exist_ok=True)
    if destination.exists():
        if not _confirm(f"{destination}이(가) 이미 존재합니다. 덮어쓰시겠습니까? (Y/N): ", assume_yes=assume_yes):
            print(f"[건너뜀] {path.name}: 기존 파일을 덮어쓰지 않기로 했습니다.")
            return False

    try:
        shutil.move(str(path), str(destination))
    except OSError as exc:
        print(f"[실패] {path.name}: 이동 중 오류가 발생했습니다 ({exc}).")
        return False

    print(
        f"[승격 완료] 파일명: {path.name} | 조사자: {investigator} | "
        f"결과: {record.get('결과', '')} | 최종분류: {record.get('최종분류', '')} | "
        f"패턴태그 개수: {len(pattern_tags)}"
    )
    return True


def _load_record(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def _confirm(prompt: str, *, assume_yes: bool) -> bool:
    if assume_yes:
        return True
    try:
        answer = input(prompt).strip().lower()
    except EOFError:
        return False
    return answer == "y"


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="output/dataset_pending/의 JSON을 검사 후 output/dataset/으로 승격"
    )
    parser.add_argument(
        "files",
        nargs="*",
        help="승격할 파일명 (output/dataset_pending/ 기준, 예: 005930_2026-07-22.json). "
        "생략하면 output/dataset_pending/의 모든 JSON을 대상으로 한다.",
    )
    parser.add_argument("-y", "--yes", action="store_true", help="모든 확인(Y/N)을 자동으로 예(Y)로 처리")
    return parser.parse_args()


if __name__ == "__main__":
    args = _parse_args()
    promote_all(args.files or None, assume_yes=args.yes)
