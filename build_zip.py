#!/usr/bin/env python3
"""OHAYOチェック（selfcheck）の配布用ZIPを作る（許可リスト方式、標準ライブラリのみ）。

含めるファイルは下の FILES に明示したものだけ。REVIEW-PACKET.md、
__pycache__、一時ファイル等は、フォルダ内にあっても混ざらない。
各ファイルの更新日時はZIP内でも保持する（examples/messy/memory.md の
「放置」判定が更新日時に依存するため）。

使い方:
    python3 build_zip.py [--output PATH]
既定の出力先は、このフォルダの親にある selfcheck-v0.4.zip。
"""
import argparse
import os
import sys
import tempfile
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent
ARC_ROOT = "selfcheck"
VERSION = "v0.4"

# (相対パス, 必須か)。
FILES = [
    ("selfcheck.py", True),
    ("README.md", True),
    ("SKILL.md", True),
    ("build_zip.py", True),
    ("tests/test_selfcheck.py", True),
    ("examples/messy/instructions.md", True),
    ("examples/messy/memory.md", True),
    ("examples/tidy/instructions.md", True),
    ("LICENSE", True),
]


def build(output: Path) -> list[str]:
    """許可リストのファイルだけをZIPに書き、収録名の一覧を返す。"""
    entries = []
    for rel, required in FILES:
        path = ROOT / rel
        if not path.is_file():
            if required:
                raise FileNotFoundError(f"必須ファイルがありません: {rel}")
            continue
        entries.append((path, f"{ARC_ROOT}/{rel}"))
    output.parent.mkdir(parents=True, exist_ok=True)
    # 一時ファイルに書いてから置き換える。途中で中断（Ctrl+C等）しても
    # 壊れたZIPが残らず、既存のZIPも失われない。
    fd, tmp_name = tempfile.mkstemp(
        dir=output.parent, prefix=output.name + ".", suffix=".tmp")
    os.close(fd)
    os.chmod(tmp_name, 0o644)  # mkstemp の 0600 のまま配布しない
    tmp = Path(tmp_name)
    try:
        with zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED) as zf:
            for path, arcname in entries:
                # write() はファイルの更新日時をZIP内でも保持する
                zf.write(path, arcname)
        os.replace(tmp, output)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    return [arcname for _, arcname in entries]


def main() -> int:
    parser = argparse.ArgumentParser(description="OHAYOチェック（selfcheck）の配布用ZIPを作る")
    parser.add_argument(
        "--output", type=Path,
        default=ROOT.parent / f"selfcheck-{VERSION}.zip",
        help="出力先（既定: 親フォルダの selfcheck-v0.4.zip）")
    args = parser.parse_args()
    try:
        names = build(args.output)
    except KeyboardInterrupt:
        print("\n中断しました（既存のZIPはそのまま残っています）",
              file=sys.stderr)
        return 130
    except OSError as e:
        print(f"エラー: {e}", file=sys.stderr)
        return 2
    print(f"{args.output} を作成しました（{len(names)}ファイル）:")
    for name in names:
        print(f"  {name}")
    return 0


if __name__ == "__main__":
    try:
        import signal
        signal.signal(signal.SIGPIPE, signal.SIG_DFL)
    except (ImportError, AttributeError, ValueError, OSError):
        pass
    raise SystemExit(main())
