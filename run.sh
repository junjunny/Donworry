#!/usr/bin/env bash
# Linux 편의 실행 스크립트 (선택 사항). 기본 실행 방법은 README의
# `python main.py ...`이며, 이 스크립트는 그 대신 쓰는 것이 아니다.
#
# 일부 Linux 환경(예: Nix 기반 컨테이너)에서는 pip로 설치한 numpy/pandas의
# C 확장이 시스템 libstdc++/libz를 기본 경로에서 찾지 못해 세그폴트가
# 나는 문제가 있다. 이 문제를 겪을 때만 LD_PRELOAD로 우회하는 용도다.
#
# 사용법: ./run.sh main.py 005930 2026-07-22 관리종목지정
#        ./run.sh test_samsung.py
#        ./run.sh generate_review.py
set -euo pipefail
export LD_PRELOAD="/usr/lib/libstdc++.so.6:/usr/lib/libz.so.1"
exec "$(dirname "$0")/.venv/bin/python" "$@"
