"""명시적 오프라인 전환. 구버전이 정지했고 과거 주소가 차단됐을 때만 사용한다."""
import argparse
import sys
from pathlib import Path

from core.compat import IncompatibleDatabase
from core.offline import convert


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("source", type=Path)
    p.add_argument("target", type=Path)
    p.add_argument("--sha256", required=True)
    p.add_argument("--old-service-stopped", action="store_true", required=True)
    p.add_argument("--old-links-blocked", action="store_true", required=True)
    args = p.parse_args()
    try:
        convert(args.source, args.target, expected=args.sha256,
                stopped=args.old_service_stopped, blocked=args.old_links_blocked)
    except IncompatibleDatabase:
        print("전환을 거부했습니다. 기존 자료와 미완성 사본을 보존하세요.", file=sys.stderr)
        return 2
    print("검증된 새 사본을 만들었습니다. 새 소유자가 확인하기 전까지 잠깁니다.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
