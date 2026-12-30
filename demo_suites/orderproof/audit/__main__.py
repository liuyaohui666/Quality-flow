import argparse
import sqlite3
import sys
from pathlib import Path

from .checks import discrepancies


def main():
    parser = argparse.ArgumentParser(description="以只读模式核对订单、资金与库存")
    parser.add_argument("database", type=Path)
    args = parser.parse_args()
    try:
        rows = discrepancies(args.database)
    except sqlite3.Error as exc:
        print(f"无法读取订单库，{exc}", file=sys.stderr)
        return 2
    if not rows:
        print("对账通过，未发现差异。")
        return 0
    print("规则\t关联项\t预期\t实际")
    for row in rows:
        print(*row, sep="\t")
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
