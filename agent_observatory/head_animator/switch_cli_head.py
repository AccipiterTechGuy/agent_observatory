#!/usr/bin/env python3
"""Set the HGC CLI/coding-agent leading head."""
import sys

from heads import set_target_head


def main(argv):
    if len(argv) != 2:
        print("usage: python switch_cli_head.py <head-slug>", file=sys.stderr)
        return 2
    catalog = set_target_head("cli", argv[1])
    print("cli", catalog["assignments"].get("cli"))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
