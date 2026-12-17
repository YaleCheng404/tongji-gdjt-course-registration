"""Entrypoint for GDJT-Renew.exe."""
import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from gdjt_renew.app import run_gui, run_self_check  # noqa: E402


def main(argv=None):
    ap = argparse.ArgumentParser(description="同济高等讲堂 Windows 续期助手")
    ap.add_argument("--self-check", action="store_true", help="运行打包与环境自检后退出")
    args = ap.parse_args(argv)
    return run_self_check() if args.self_check else run_gui()


if __name__ == "__main__":
    raise SystemExit(main())
