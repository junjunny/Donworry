#!/usr/bin/env bash
# 이 개발 환경(Nix 기반 Firebase Studio/IDX 컨테이너)에서는 pip로 설치한
# numpy/pandas의 C 확장이 시스템 libstdc++/libz를 기본 경로에서 찾지 못해
# 세그폴트가 나는 문제가 있다. LD_PRELOAD로 명시적으로 지정해 우회한다.
#
# 사용법: ./run.sh main.py 005930 2026-07-22 관리종목지정
#        ./run.sh test_samsung.py
#        ./run.sh generate_review.py
set -euo pipefail
export LD_PRELOAD="/usr/lib/libstdc++.so.6:/usr/lib/libz.so.1"
exec "$(dirname "$0")/.venv/bin/python" "$@"
