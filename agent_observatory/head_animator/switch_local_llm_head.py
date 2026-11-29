#!/usr/bin/env python3
"""Set the HGC Local-LLM leading head."""
import sys

from heads import set_target_head


def main(argv):
    if len(argv) != 2:
        print("usage: python switch_local_llm_head.py <head-slug>", file=sys.stderr)
        return 2
    catalog = set_target_head("local_llm", argv[1])
    print("local_llm", catalog["assignments"].get("local_llm"))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
