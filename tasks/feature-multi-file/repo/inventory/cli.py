import argparse
import sys

from . import storage


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="inventory")
    sub = parser.add_subparsers(dest="cmd", required=True)
    for name in ("list", "value", "low-stock"):
        p = sub.add_parser(name)
        p.add_argument("file")
    args = parser.parse_args(argv)

    inv = storage.load(args.file)
    if args.cmd == "list":
        for item in inv.items():
            print(f"{item.sku}\t{item.name}\t{item.quantity}")
    elif args.cmd == "value":
        print(f"{inv.total_value():.2f}")
    elif args.cmd == "low-stock":
        low = inv.low_stock()
        if not low:
            print("No low-stock items.")
        for item in low:
            print(f"{item.sku}\t{item.name}\t{item.quantity}/{item.reorder_level}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
