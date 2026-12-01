"""CLI: python -m jobs.check_answers [--split dev|test|holdout]

--split을 주지 않으면 general.jsonl의 개발용·시험용을 모두 대조한다(holdout 제외).
"""

import argparse
import asyncio
import sys

from app.db import dispose_engine, get_sessionmaker
from jobs.check_answers import SPLITS, run


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="평가셋 정답값을 DB와 대조")
    parser.add_argument("--split", choices=SPLITS, help="대조할 문항 구분(기본: dev와 test)")
    return parser


async def main() -> None:
    args = build_parser().parse_args()
    try:
        exit_code = await run(get_sessionmaker(), split=args.split)
    finally:
        await dispose_engine()
    sys.exit(exit_code)


if __name__ == "__main__":
    asyncio.run(main())
