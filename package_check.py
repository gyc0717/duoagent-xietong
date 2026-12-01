#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""打包自检：出包前跑一遍，防止「空目录被 zip 丢掉」这类问题复发。

背景：2026-11-30 部署包缺 cohort_l3/quarantine，导致验收 14/15。
根因不是功能缺陷，而是**空目录在 zip/复制时会被丢弃**，
而 quarantine 只在命中注入载荷时才被创建，平时为空。

规则：关键目录里必须至少有一个文件（哪怕是 README 占位），
      这样打包工具不会丢掉目录本身。

用法：python package_check.py
"""
from __future__ import annotations

import sys
from pathlib import Path

PROJECT = Path(__file__).resolve().parent
WS = PROJECT / "cohort_l3"

# 方案 §5.1 要求的 8 个关键目录
REQUIRED_DIRS = ["inbox", "claims", "artifacts", "reviews", "eval", "memory",
                 "quarantine", "outbox"]

# 必须随包带的文件
REQUIRED_FILES = [
    "acceptance.py",
    "run_tests.py",
    "l3/workspace.py",
    "l3/gateway.py",
    "tests/test_l3.py",
    "DECISIONS.md",
]


def main() -> int:
    ok = True

    print("== 关键目录（必须存在且非空）==")
    for d in REQUIRED_DIRS:
        p = WS / d
        if not p.is_dir():
            print(f"  ✗ 缺目录：cohort_l3/{d}")
            ok = False
            continue
        files = [x for x in p.rglob("*") if x.is_file()]
        if not files:
            print(f"  ✗ 目录为空（打包会丢）：cohort_l3/{d}")
            ok = False
        else:
            print(f"  ✓ cohort_l3/{d}  ({len(files)} 个文件)")

    print("\n== 必需文件 ==")
    for f in REQUIRED_FILES:
        p = PROJECT / f
        if p.exists():
            print(f"  ✓ {f}")
        else:
            print(f"  ✗ 缺文件：{f}")
            ok = False

    print("\n== 结论 ==")
    if ok:
        print("  包完整，可以出包。")
    else:
        print("  包不完整：请补齐上面标 ✗ 的目录/文件（空目录放一个 README.md 占位）。")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
