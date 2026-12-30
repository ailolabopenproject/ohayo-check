#!/usr/bin/env python3
"""selfcheck — AIの「身の回り」の健康診断。

会話を始める前に、AIの指示・メモリ・設定ファイル（外から見える蓄積物）を
走査し、矛盾・重複・期限切れ・放置・圧縮候補を報告する。
自動削除はしない。掃除は承認制で、判断は人間が行う。

測れないもの: モデルの正確なバージョンや内部メモリ使用量は、AIの
自己申告では信頼できないため、この道具では扱わない。

使い方:
  python3 selfcheck.py <ファイルまたはフォルダ...> [--json] [--today YYYY-MM-DD]
  --today は期限切れ判定の基準日（省略時は今日）。テスト用。
"""
import argparse
import difflib
import json
import re
import sys
from collections import Counter, defaultdict
from datetime import date, datetime
from functools import lru_cache
from pathlib import Path

TEXT_SUFFIXES = {".md", ".txt", ".yaml", ".yml", ".json", ".toml", ".ini", ".cfg"}
STALE_DAYS = 90          # これ以上更新がなければ「放置の可能性」
LARGE_BYTES = 50_000     # 圧縮・分割を提案する目安
# 行数が少なくても1行が非常に長いファイルは、圧縮候補として提案だけする
# （検出にはしない）。10KB以上で、空でない行1行あたり平均350バイト以上。
DENSE_BYTES = 10_000
DENSE_BYTES_PER_LINE = 350

# 矛盾しやすい指示の対（一般化した対義パターン）
CONFLICT_PAIRS = [
    ("簡潔に", "詳しく"), ("短く", "長く"), ("短く答", "長く書"),
    ("敬語", "タメ口"), ("絵文字は使わない", "絵文字をたくさん"),
    ("絵文字なし", "絵文字を使って"),
    ("確認してから", "確認せずに"), ("質問してから", "質問せずに"),
    ("日本語で", "英語で"), ("箇条書きで", "文章で"),
    ("concise", "detailed"), ("brief", "verbose"),
    ("formal", "casual"), ("ask first", "without asking"),
]
# 文脈による例外・意図的な使い分け（誤検出を抑える）
CONTEXT_EXCEPTION = re.compile(
    r"(ただし|基本は|原則|場合|とき|場面|例外|except|only|when)", re.I)
ALLOW_MARK = re.compile(r"selfcheck:\s*allow", re.I)

_DATE = (r"(?:\d{4}[-/.]\d{1,2}[-/.]\d{1,2}|\d{4}年\d{1,2}月\d{1,2}日)")
DATE_PATTERNS = [
    re.compile(r"(\d{4})[-/.](\d{1,2})[-/.](\d{1,2})"),
    re.compile(r"(\d{4})年(\d{1,2})月(\d{1,2})日"),
]
# 期限の語が日付のすぐ前か後ろにある場合だけ期限とみなす
_AFTER = r"\s*(?:[（(][^）)]{0,6}[）)])?\s*(?:まで|期限|締切|に?予定|有効)"
_BEFORE = r"(?:期限|締切|締め切り|予定日|deadline|until)\s*(?:[:：は]\s*)?"
DEADLINE_DATE = re.compile(
    rf"(?:{_BEFORE}({_DATE}))|(?:({_DATE}){_AFTER})", re.I)
_MD = r"(?<![\d年])\d{1,2}月\d{1,2}日"
YEARLESS_DEADLINE = re.compile(
    rf"(?:{_BEFORE}{_MD})|(?:{_MD}{_AFTER})", re.I)
OLD_REF = re.compile(
    r"(旧(?:版|ファイル|仕様|ルール|設定|バージョン|形式)|[（(]旧[）)]|"
    r"以前の|前の版|old version|deprecated)", re.I)
# 数値だけが違う行を拾うための手がかり
LIMIT_WORDS = re.compile(
    r"(上限|下限|以内|以下|以上|最大|最小|まで|limit|max|min)", re.I)
SECRET_PATTERNS = [
    (re.compile(r"""((?:api[_-]?key|token|secret|passw(?:or)?d|パスワード)"""
                r"""["']?\s*[:=：]\s*["']?)[^\s"',]+""", re.I), r"\1[伏せ字]"),
    (re.compile(r"\b(?:sk-[A-Za-z0-9_-]{8,}|gh[pousr]_[A-Za-z0-9]{8,}|"
                r"AKIA[0-9A-Z]{16})"), "[伏せ字]"),
]


def show(line: str, limit: int = 70) -> str:
    """表示用。機密らしい値を伏せてから切り詰める。"""
    text = line.strip()
    for pat, repl in SECRET_PATTERNS:
        text = pat.sub(repl, text)
    return text[:limit]


def number_conflict(a: str, b: str) -> bool:
    """正規化済みの2行が、数値だけ違う上限・下限の指示かどうか。"""
    a, b = a.rstrip("。."), b.rstrip("。.")
    if any(p.search(x) for p in DATE_PATTERNS for x in (a, b)):
        return False
    return (a != b and bool(LIMIT_WORDS.search(a))
            and re.findall(r"\d+", a) != re.findall(r"\d+", b)
            and re.sub(r"\d+", "#", a) == re.sub(r"\d+", "#", b))


_NUMBER = re.compile(r"[0-9０-９]+(?:[.,][0-9０-９]+)*")


def numbers_only_difference(a: str, b: str) -> bool:
    """正規化済みの2文が、日付・数字だけ違う定型文かどうか。

    数字を伏せて完全一致する対は、別の日の記録である可能性が高く、
    近い重複としては咎めない。ただし上限等の数値の食い違いは
    number_conflict 側で矛盾として扱う（除外は近い重複だけ）。
    漢数字は「一度／二度」のような指示の違いもあり得るため伏せない。
    """
    return (a != b and bool(_NUMBER.search(a)) and bool(_NUMBER.search(b))
            and _NUMBER.sub("#", a) == _NUMBER.sub("#", b))


_LIST_MARK = re.compile(r"^(?:[-*+・]|\d+[.)](?!\d))")


# 対象の識別子を示す語（章・ページ・手順など）。ここの数字が違うのは
# 「対象が違う」のであって、指示の食い違いではない。ただし上限系
# （number_conflict、確度：高）の経路では除外しない。
_TARGET_NUMBER_PATTERNS = [
    (re.compile(r"第[0-9０-９]+(章|節|項|巻|話|回|編|部|課|講|問)"),
     r"第#\1"),
    (re.compile(r"[0-9０-９]+(ページ|頁|行目|番目|章|節|巻|話)"), r"#\1"),
    (re.compile(r"(手順|ステップ|step)[0-9０-９]+"), r"\1#"),
]


def _mask_target_numbers(s: str) -> str:
    """対象の識別子の数字だけを伏せる。"""
    for pat, repl in _TARGET_NUMBER_PATTERNS:
        s = pat.sub(repl, s)
    return s


def instruction_number_difference(a: str, b: str) -> bool:
    """正規化済みの2文が、数字だけ違う指示文かどうか（時刻・回数など）。

    命令形を含む文が対象。年月日が違うだけの文は対象外。
    対象の識別子（第1章／第2章、10ページ／20ページ、手順1／手順2等）の
    数字だけが違う対も対象外。ただし対象と時刻など、ほかの数字も
    違えば対象に戻る（伏せた後も文が一致しないため）。
    """
    a, b = (_LIST_MARK.sub("", x).rstrip("。.") for x in (a, b))
    if any(p.search(x) for p in DATE_PATTERNS for x in (a, b)):
        return False
    if _mask_target_numbers(a) == _mask_target_numbers(b):
        return False
    return (numbers_only_difference(a, b)
            and bool(_IMPERATIVE.search(a) or _IMPERATIVE.search(b)))


# 設定形（「通知は7時」「返事：500文字」のような短い宣言形）。
# 命令形がなくても設定の食い違いであり得るが、「夕食は20時」のような
# 記録文と文面だけでは区別がつかない。そのため、主語が設定らしい語
# （通知・返事・上限・間隔等、または数・量・率・時刻・時間で終わる語）を
# 含む場合に限る。単位も時・分・回・文字等に絞り、人・件・歳など
# 記録文に多い単位は外す。
_SETTING_SUBJECT = re.compile(
    r"(通知|返事|回答|返信|報告|確認|送信|更新|実行|開始|終了|締切|期限|"
    r"上限|下限|制限|設定|間隔|頻度|リマインダー|アラーム|タイマー|"
    r"バックアップ|同期|要約|出力|表示|保存|保持|音量|速度|明るさ|"
    r"サイズ|予算|長さ|数|量|率|時刻|時間)$")
_SETTING_UNIT = r"(?:時|分|秒|回|文字|行|日|週間|か月|ヶ月|カ月|月|年|倍|パーセント|%|円)"
_SETTING_FORM = re.compile(
    r"^(.{1,20}?)(?:は|：|:)"
    r"(?:毎朝|毎晩|毎日|毎週|午前|午後)?"
    rf"((?:[0-9０-９]+(?:[.,][0-9０-９]+)?{_SETTING_UNIT})+)"
    r"(?:以内|以下|以上)?(?:です|である)?$")


def _setting_form(s: str):
    """設定形なら (主語, 値の数字列, 単位の並び) を返す。"""
    m = _SETTING_FORM.match(_LIST_MARK.sub("", s).rstrip("。."))
    if not m or not _SETTING_SUBJECT.search(m.group(1)):
        return None
    value = m.group(2)
    return (m.group(1), _NUMBER.findall(value),
            _NUMBER.sub("#", value))


def setting_number_difference(a: str, b: str) -> bool:
    """正規化済みの2文が、数字だけ違う設定形かどうか。

    主語と単位の並びが同じで、値の数字だけが違う場合に限る
    （主語側の数字が違う対は、対象が違うものとして咎めない）。
    """
    fa, fb = _setting_form(a), _setting_form(b)
    return bool(fa and fb and fa[0] == fb[0] and fa[2] == fb[2]
                and fa[1] != fb[1])


_WHITESPACE = re.compile(r"\s+")


@lru_cache(maxsize=8192)
def norm(line: str) -> str:
    # 同じ文が重複・矛盾・ファイル間重複の各照合で繰り返し正規化されるため
    return _WHITESPACE.sub("", line.strip().lower())


# 出典・記録の定型文（例:「これは〜の報告によるもので、同日に記録された」
# 「現在の要約は〜を参照。」）。記録ごとに繰り返されるのが正常な文なので、
# 定型文同士の近い重複と、ファイル間の完全一致（各ファイルに置く参照の
# 定型句）は咎めない。ただし命令形を含む文は指示文として扱い、出典の語が
# あっても除外しない。同じファイル内の完全一致も従来通り指摘する
# （1ファイルの中で同じ出典文が繰り返されるのは冗長なため）。
_CITATION = re.compile(
    r"(によるもので|同日に記録された|(?:出典|参照元|情報源|引用元)\s*[:：は]|"
    r"を参照[。．.]?$|(?:の報告|の記録|の通知|のまとめ)により)")
_IMPERATIVE = re.compile(
    r"(ください|してほしい|すること|すべき|なさい|せよ|禁止|必須|"
    r"してはならない)")


def citation_like(sentence: str) -> bool:
    """出典・記録の定型文らしいか。命令形を含む文は指示文として除く。"""
    return bool(_CITATION.search(sentence)) \
        and not _IMPERATIVE.search(sentence)


# 重複判定から外す行。似ていて当然のもの（テンプレート見出し、ID・
# ハッシュ、フロントマター風の key: 値、URL単独行、表の区切り、コード行）
# を咎めないため。指示文そのものの重複は従来通り検出する。
_SECRET_KEY = re.compile(r"(api[_-]?key|token|secret|passw(?:or)?d)", re.I)
_LONG_TOKEN = re.compile(r"[A-Za-z0-9_-]{20,}")
_JAPANESE = re.compile(r"[ぁ-んァ-ヶ一-龯]")


def sentences(line: str) -> list[str]:
    """行を「。！？」で文に区切る。かぎ括弧や丸括弧の中では区切らない。"""
    parts, start, depth = [], 0, 0
    for i, c in enumerate(line):
        if c in "「『（(":
            depth += 1
        elif c in "」』）)":
            depth = max(depth - 1, 0)
        elif c in "。！？" and depth == 0:
            parts.append(line[start:i + 1])
            start = i + 1
    parts.append(line[start:])
    return [x.strip() for x in parts if x.strip()]


@lru_cache(maxsize=8192)
def duplicate_exempt(line: str, *, near: bool = True,
                     cross: bool = False) -> bool:
    """重複判定から外すか。near=False は完全一致、cross=True はファイル間。"""
    s = line.strip()
    # 秘密キーの代入行は、値が長い英数字列でも除外しない
    # （重複自体が問題になり得る。表示時は伏せ字になる）。
    if re.match(r"[\"']?[A-Za-z_][\w.-]*", s) and _SECRET_KEY.search(
            s.split("=")[0].split(":")[0]):
        return False
    if re.match(r"#{1,6}(\s|$)", s):                    # 見出し
        return True
    if re.fullmatch(r"[\|\-: ]+", s) and "|" in s:      # 表の区切り行
        return True
    if re.fullmatch(r"(-{3,}|\*{3,}|_{3,})", s):        # 水平線・区切り
        return True
    if re.fullmatch(r"https?://\S+", s):                # URL単独行
        return True
    if re.fullmatch(r"\[[^\]]*\]\(https?://[^)]+\)", s):  # リンク単独行
        return True
    # フロントマター風 key: 値（値は空白なしの英数字列）。
    # ただし秘密キーの代入行は、重複自体が問題になり得るので外さない。
    m = re.fullmatch(
        r"([A-Za-z_][\w.-]*)\s*[:=]\s*[\"']?[A-Za-z0-9_./:@+-]+[\"']?", s)
    if m and not _SECRET_KEY.search(m.group(1)):
        # ファイルごとの定型欄はあり得るが、同じファイル内の重複は指摘する
        return near or cross
    # ID・ハッシュらしい長い英数字列（数字と英字の両方を含む20文字以上）
    # 完全一致なら、日本語の指示文はIDを含んでいても重複として扱う
    if (near or not _JAPANESE.search(s)) and any(
            any(c.isdigit() for c in t) and any(c.isalpha() for c in t)
            for t in _LONG_TOKEN.findall(s)):
        return True
    # コードらしい行（日本語を含まず、コードの書き出しや行末記号がある）
    if not _JAPANESE.search(s) and (
            re.match(r"(import|from|def|class|return|const|let|var|"
                     r"function)\b", s)
            or s.endswith(("{", "}", ";"))):
        return True
    return False


def collect_files(paths) -> list[Path]:
    files = []
    for p in paths:
        path = Path(p).expanduser()
        if path.is_dir():
            files += sorted(f for f in path.rglob("*")
                            if f.is_file() and f.suffix.lower() in TEXT_SUFFIXES)
        elif path.is_file():
            files.append(path)
        else:
            print(f"見つかりません: {path}", file=sys.stderr)
    return files


def parse_dates(line: str):
    out = []
    for pat in DATE_PATTERNS:
        for m in pat.finditer(line):
            try:
                out.append(date(int(m.group(1)), int(m.group(2)), int(m.group(3))))
            except ValueError:
                pass
    return out


def check_file(path: Path, text: str, today: date) -> list[dict]:
    findings = []
    lines = text.splitlines()

    allow_flags = [bool(ALLOW_MARK.search(line)) for line in lines]

    def allowed(i):
        return allow_flags[i - 1] or (i > 1 and allow_flags[i - 2])

    # 重複行（ファイル内）
    seen = defaultdict(list)
    units = [(i, x) for i, l in enumerate(lines, 1) for x in sentences(l)]
    for i, x in units:
        n = norm(x)
        if len(n) >= 12 and not duplicate_exempt(x, near=False):
            seen[n].append((i, x))
    for n, idxs in seen.items():
        if len(idxs) > 1:
            findings.append({
                "type": "重複行", "file": str(path), "lines": [i for i, _ in idxs],
                "detail": show(idxs[0][1], 80),
                "savable_chars": len(n) * (len(idxs) - 1),
            })

    # 近い重複（言い換えただけ）
    uniq = [(i, n, x, Counter(n)) for i, x in units
            if len(n := norm(x)) >= 20 and not duplicate_exempt(x)]
    # （数値の食い違いは矛盾として別に扱い、日付・数字だけ違う定型文と
    #   出典・記録の定型文同士は近い重複としては咎めない）
    for idx, (i, a, raw_a, count_a) in enumerate(uniq):
        for j, b, raw_b, count_b in uniq[idx + 1:]:
            if a == b:
                continue
            # 類似度の上限（長さと文字構成から決まる）で先にふるい、
            # 重い SequenceMatcher は上限が0.82以上ある対だけに使う。
            # 上限が0.82未満なら類似度も0.82未満なので、結果は変わらない。
            total_len = len(a) + len(b)
            if 200 * min(len(a), len(b)) < 82 * total_len:
                continue
            small, large = ((count_a, count_b) if len(count_a) <= len(count_b)
                            else (count_b, count_a))
            common = sum(min(n, large.get(ch, 0))
                         for ch, n in small.items())
            if 200 * common < 82 * total_len:
                continue
            if number_conflict(a, b) \
                    or numbers_only_difference(a, b) \
                    or (citation_like(raw_a) and citation_like(raw_b)):
                continue
            ratio = difflib.SequenceMatcher(None, a, b).ratio()
            if ratio >= 0.82:
                findings.append({
                    "type": "近い重複", "file": str(path), "lines": [i, j],
                    "detail": f"類似度{ratio:.0%}。片方に寄せられないか確認",
                    "contrast": [f"{i}: {show(raw_a)}",
                                 f"{j}: {show(raw_b)}"],
                    "savable_chars": min(len(a), len(b)),
                })

    # 期限切れらしい記述・旧版参照
    for i, line in enumerate(lines, 1):
        if allowed(i):
            continue
        for m in DEADLINE_DATE.finditer(line):
            found = parse_dates(m.group(1) or m.group(2))
            if found and found[0] < today:
                findings.append({
                    "type": "期限切れの可能性", "file": str(path), "lines": [i],
                    "detail": f"{found[0].isoformat()} は過去。{show(line)}",
                })
                break
        if YEARLESS_DEADLINE.search(line):
            findings.append({
                "type": "年のない期限", "file": str(path), "lines": [i],
                "confidence": "低", "detail": show(line, 80),
            })
        if OLD_REF.search(line):
            findings.append({
                "type": "旧版・古い参照", "file": str(path), "lines": [i],
                "confidence": "低", "detail": show(line, 80),
            })
    return findings


def find_conflicts(file_texts) -> list[dict]:
    """矛盾する指示を、ファイル内とファイル間の両方で探す。"""
    rows = []  # (ファイル, 行番号, 行, 条件付きか)
    for path, text in file_texts:
        prev_allowed = False
        for i, line in enumerate(text.splitlines(), 1):
            allowed = bool(ALLOW_MARK.search(line))
            if not (allowed or prev_allowed):
                # 条件の語は、同じ文の中だけで見る
                rows += [(str(path), i, x, bool(CONTEXT_EXCEPTION.search(x)))
                         for x in sentences(line)]
            prev_allowed = allowed

    def finding(x, y, detail, conditional):
        same = x[0] == y[0]
        return {
            "type": "条件付き・要確認" if conditional else "矛盾の可能性",
            "confidence": "低" if conditional else "高" if same else "中",
            "file": x[0],
            "lines": sorted({x[1], y[1]}) if same else [x[1]],
            "detail": detail + ("" if same else "（別々のファイル）"),
            "contrast": [(f"{r[1]}" if same else f"{r[0]}:{r[1]}")
                         + f": {show(r[2])}" for r in (x, y)],
        }

    # 対の語ごとに、含む行を一度だけ集める（対ごとに全行を走査しない）
    term_rows = {term: [r for r in rows if term in r[2]]
                 for pair in CONFLICT_PAIRS for term in pair}
    term_ids = {term: {id(r) for r in rs} for term, rs in term_rows.items()}

    findings = []
    for a, b in CONFLICT_PAIRS:
        la = [r for r in term_rows[a] if id(r) not in term_ids[b]]
        lb = [r for r in term_rows[b] if id(r) not in term_ids[a]]
        # 1行に両語ある行（例:「敬語で話すとき以外はタメ口」）は、
        # 条件の明示として単独では咎めない。ただし片方だけの行と
        # 衝突する可能性があるため、条件付き・確度低で出す。
        lab = [r for r in term_rows[a] if id(r) in term_ids[b]]

        def candidates(la, lb, lab):
            # (行x, 行y, 両語同居行を含むか)
            yield from ((x, y, False) for x in la for y in lb)
            yield from ((x, y, True) for x in lab for y in la + lb)

        # 条件なしの単独行同士を優先し、次に同じファイル内を優先する。
        # 両語同居行との対は常に条件付きとして最後に回す。
        # 候補を全部並べ替えず、最小のものを順に探す（同点は先に出た方）。
        best, best_key = None, None
        for x, y, both_in_one in candidates(la, lb, lab):
            key = (both_in_one or x[3] or y[3], both_in_one, x[0] != y[0])
            if best_key is None or key < best_key:
                best, best_key = (x, y, both_in_one), key
                if key == (False, False, False):
                    break
        if best:
            x, y, both_in_one = best
            detail = (f"「{a}」と「{b}」が1文に同居する指示と、"
                      "片方だけの指示がある。使い分けの範囲が合っているか確認"
                      if both_in_one else
                      f"「{a}」と「{b}」が両方ある。どちらが現行か確認")
            findings.append(finding(
                x, y, detail, both_in_one or x[3] or y[3]))

    shapes = defaultdict(list)
    for r in rows:
        n = norm(r[2]).rstrip("。.")
        shapes[_NUMBER.sub("#", _LIST_MARK.sub("", n))].append((n, r))
    for group in shapes.values():
        first_n, first = group[0]
        for n, r in group[1:]:
            limit = number_conflict(first_n, n)
            if limit or instruction_number_difference(first_n, n) \
                    or setting_number_difference(first_n, n):
                conditional = first[3] or r[3]
                f = finding(first, r,
                            "数値だけが違う指示がある。どちらが現行か確認",
                            conditional)
                # 上限などの語がない場合は、使い分けもあり得るので中どまり
                if not limit and not conditional:
                    f["confidence"] = "中"
                findings.append(f)
                break
    return findings


def cross_file_duplicates(file_texts) -> list[dict]:
    """ファイル間で同じ行が繰り返されていないか。"""
    seen = defaultdict(list)
    for path, text in file_texts:
        for i, line in enumerate(text.splitlines(), 1):
            for x in sentences(line):
                n = norm(x)
                # 出典・参照の定型句は、各ファイルに置くのが正常なため
                # ファイル間の完全一致では咎めない（同じファイル内の
                # 繰り返しは check_file 側で従来通り指摘する）。
                if len(n) >= 16 and not citation_like(x) \
                        and not duplicate_exempt(x, near=False, cross=True):
                    seen[n].append((str(path), i, x))
    findings = []
    for n, locs in seen.items():
        files = {loc[0] for loc in locs}
        if len(files) > 1:
            findings.append({
                "type": "ファイル間の重複", "file": locs[0][0],
                "lines": [loc[1] for loc in locs],
                "detail": " / ".join(f"{f}:{i}" for f, i, _ in locs)
                          + f"  {show(locs[0][2], 60)}",
                "savable_chars": len(n) * (len(locs) - 1),
            })
    return findings


# 健康診断書の項目。検出の種類を、初心者向けの項目名にまとめる。
# (キー, 項目名, 対応する検出の種類, 何が問題か, どうすればいいか)
ITEM_DEFS = [
    ("conflicts", "指示の食い違い",
     ("矛盾の可能性", "条件付き・要確認"),
     "反対の指示が両方残っていると、AIはどちらに従うか迷い、返事の長さや"
     "口調が安定しなくなります。",
     "どちらが今の希望か決めて、古い方を消すか、「ただし〜の場合は」と"
     "使い分けを書き添えてください。自動では消しません。確認してから"
     "直してください。"),
    ("duplicates", "同じ指示の繰り返し",
     ("重複行", "近い重複", "ファイル間の重複"),
     "同じ指示が何度も書かれていると、片方だけ直したときに食い違いが"
     "生まれやすく、読み込む量も無駄に増えます。",
     "内容を確認して、1か所に寄せられないか検討してください。意味が違う"
     "ものはそのままで構いません。自動では消しません。"),
    ("deadlines", "古い期限の残り",
     ("期限切れの可能性", "年のない期限"),
     "過ぎた期限や予定が残っていると、AIが終わった話を今のことのように"
     "扱うことがあります。",
     "済んだ予定なら消し、続いているなら日付を更新してください。年のない"
     "期限は、今年のことか来年のことか分かる形にすると確実です。"),
    ("old_refs", "古い版への言及",
     ("旧版・古い参照",),
     "「旧版」「以前の」といった言及が残っていると、AIが古い情報を"
     "参照してしまうことがあります。",
     "今も必要な言及か確認し、不要なら消すか、今の版への参照に"
     "書き換えてください。"),
    ("stale", "長く触っていないファイル",
     (),
     f"{STALE_DAYS}日以上更新のないファイルは、今の希望と合わなくなって"
     "いる可能性があります（更新日時はコピー等で変わるため参考値です）。",
     "一度読み直して、まだ有効な指示か確認してください。有効ならそのままで"
     "構いません。"),
    ("size", "大きさ・読みにくさ",
     (),
     "大きなファイルや、1行がとても長いファイルは、直したい場所を"
     "見つけにくく、矛盾や重複も埋もれやすくなります。",
     "話題ごとに分割するか、要約して短くできないか検討してください。"
     "急ぐ必要はありません。"),
]

JUDGMENT_OK = "○ 問題なし"
JUDGMENT_CHECK = "△ 要確認"
JUDGMENT_ACTION = "× 要対応"
OVERALL_NOTE = ("この判定は、ファイルに残った指示・メモリの点検結果です。"
                "検出なしは健康の保証ではありません。")


def summarize(findings, inventory) -> tuple[dict, list[dict]]:
    """総合判定と項目ごとの判定を決める。

    項目の判定: 確度「高」の検出があれば ×要対応、確度「中・低」の検出や
    放置・大きさの目印があれば △要確認、なければ ○問題なし。
    総合判定: ×の項目があれば「要対応」、△の項目があれば「要観察」、
    すべて○なら「健康」。
    """
    items = []
    for key, name, types, problem, action in ITEM_DEFS:
        matched = [f for f in findings if f["type"] in types]
        if key == "stale":
            flagged = [x for x in inventory if x["stale"]]
        elif key == "size":
            flagged = [x for x in inventory if x["large"] or x.get("dense")]
        else:
            flagged = []
        if any(f["confidence"] == "高" for f in matched):
            judgment = JUDGMENT_ACTION
        elif matched or flagged:
            judgment = JUDGMENT_CHECK
        else:
            judgment = JUDGMENT_OK
        items.append({
            "key": key, "name": name, "judgment": judgment,
            "problem": problem if judgment != JUDGMENT_OK else
                       "この項目では、問題は見つかりませんでした。",
            "action": action if judgment != JUDGMENT_OK else
                      "何もしなくて大丈夫です。",
            "finding_count": len(matched),
            "flagged_files": [x["file"] for x in flagged],
        })
    high = sum(1 for f in findings if f["confidence"] == "高")
    if any(i["judgment"] == JUDGMENT_ACTION for i in items):
        level = "要対応"
        reason = (f"確度「高」の検出が{high}件あります。ほぼ確実に直す価値の"
                  "あるものなので、先に確認するとよいです。")
    elif any(i["judgment"] == JUDGMENT_CHECK for i in items):
        level = "要観察"
        reason = ("急いで直すものはありませんが、確認しておくと安心な項目が"
                  "あります。")
    else:
        level = "健康"
        reason = "点検した範囲では、目立つ問題は見つかりませんでした。"
    overall = {"level": level, "reason": reason, "note": OVERALL_NOTE}
    return overall, items


def build_report(paths, today: date, files=None) -> dict:
    if files is None:
        files = collect_files(paths)
    inventory, findings, file_texts = [], [], []
    total_bytes = 0
    for path in files:
        stat = path.stat()
        text = path.read_text(encoding="utf-8", errors="replace")
        file_texts.append((path, text))
        mtime = datetime.fromtimestamp(stat.st_mtime).date()
        age = (today - mtime).days
        total_bytes += stat.st_size
        split = text.splitlines()
        nonempty = [l for l in split if l.strip()]
        inventory.append({
            "file": str(path), "bytes": stat.st_size,
            "lines": len(split),
            "max_line_chars": max((len(l) for l in split), default=0),
            "modified": mtime.isoformat(), "age_days": age,
            "stale": age >= STALE_DAYS, "large": stat.st_size >= LARGE_BYTES,
            # 長行が詰まったファイル（圧縮候補の提案のみ。検出にはしない）
            "dense": (stat.st_size >= DENSE_BYTES and bool(nonempty)
                      and stat.st_size / len(nonempty)
                      >= DENSE_BYTES_PER_LINE),
        })
        findings += check_file(path, text, today)
    findings += cross_file_duplicates(file_texts)
    findings += find_conflicts(file_texts)
    for f in findings:
        f.setdefault("confidence", "高" if f["type"] == "重複行" else "中")
    order = {"高": 0, "中": 1, "低": 2}
    findings.sort(key=lambda f: order[f["confidence"]])

    savable = sum(f.get("savable_chars", 0) for f in findings)
    # 処方は優先順位順: 食い違い → 期限 → 重複 → 古い言及 → 放置 → 大きさ
    suggestions = []
    by_type = Counter(f["type"] for f in findings)
    if by_type.get("矛盾の可能性"):
        suggestions.append("指示の食い違いを先に確認してください。どちらが現行か"
                           "決めて古い方を消すか、「ただし〜の場合は」と例外条件を"
                           "書き添えてください。返事の長さや口調が安定しない"
                           "原因になりやすいです。")
    if by_type.get("条件付き・要確認"):
        suggestions.append("条件付きの指示は、使い分けの範囲が今の希望と合って"
                           "いるか確認してください。合っていればそのままで"
                           "構いません。")
    if by_type.get("期限切れの可能性"):
        suggestions.append("古い期限の残りは、済んだ予定なら消し、"
                           "続いているなら日付を更新してください。")
    if by_type.get("年のない期限"):
        suggestions.append("年のない期限は、今年のことか来年のことか分かる形に"
                           "書き直すと、AIが取り違えにくくなります。")
    if by_type.get("重複行") or by_type.get("近い重複") or by_type.get("ファイル間の重複"):
        suggestions.append(f"同じ指示の繰り返しを寄せると概算で約{savable}文字分の"
                           "削減が見込めます（正確な削減量は寄せ方次第です）。")
    if by_type.get("旧版・古い参照"):
        suggestions.append("古い版への言及は、今も必要か確認し、不要なら消すか"
                           "今の版への参照に書き換えてください。")
    stale = [x for x in inventory if x["stale"]]
    if stale:
        suggestions.append(f"{STALE_DAYS}日以上更新のないファイルが{len(stale)}件あります。"
                           "まだ有効な指示か、一度読み直してください。")
    large = [x for x in inventory if x["large"]]
    if large:
        suggestions.append(f"{LARGE_BYTES // 1000}KB以上のファイルが{len(large)}件あります。"
                           "話題ごとに分割するか、要約して圧縮できないか検討してください。")
    dense = [x for x in inventory if x["dense"] and not x["large"]]
    if dense:
        suggestions.append(f"行数の割に1行が長いファイルが{len(dense)}件あります。"
                           "話題ごとに分割するか、要約して圧縮できないか"
                           "検討してください。")
    if not findings and not stale and not large and not dense:
        suggestions.append("目立つ問題は見つかりませんでした。ただし検出なしは"
                           "健康の保証ではありません。")

    overall, items = summarize(findings, inventory)
    return {
        "today": today.isoformat(),
        "overall": overall,
        "items": items,
        "inventory": inventory,
        "total_bytes": total_bytes,
        "findings": findings,
        "savable_chars_estimate": savable,
        "suggestions": suggestions,
        "unmeasurable": [
            "モデルの正確なバージョンは、AIの自己申告では信頼できません。"
            "提供元の公式表示で確認してください。",
            "内部メモリの使用量や「頭の中のゴミ」は外から測れません。"
            "この道具が測るのは、指示・メモリ・設定ファイルという蓄積物だけです。",
        ],
    }


def render_text(report: dict) -> str:
    overall = report.get("overall")
    items = report.get("items")
    if overall is None or items is None:
        overall, items = summarize(report["findings"], report["inventory"])
    findings_by_type = {}
    for f in report["findings"]:
        findings_by_type.setdefault(f["type"], []).append(f)
    inventory_by_file = {x["file"]: x for x in report["inventory"]}

    out = ["# OHAYOチェック 健康診断書", f"基準日: {report['today']}", "",
           f"## 総合判定: {overall['level']}",
           f"- {overall['reason']}",
           f"- ※{overall['note']}",
           "", "## 項目ごとの結果"]
    for num, (item, (_, _, types, _, _)) in enumerate(
            zip(items, ITEM_DEFS), 1):
        count = item["finding_count"] + len(item["flagged_files"])
        suffix = f"（{count}件）" if count else ""
        out.append(f"### {num}. {item['name']} — {item['judgment']}{suffix}")
        out.append(f"- 何が問題か: {item['problem']}")
        out.append(f"- どうすればいいか: {item['action']}")
        details = [f for t in types for f in findings_by_type.get(t, [])]
        if details or item["flagged_files"]:
            out.append("- 詳細:")
            for f in details:
                loc = f["file"] + (f":{','.join(map(str, f['lines']))}"
                                    if f["lines"] else "")
                out.append(f"  - [{f['type']}・確度{f['confidence']}] "
                           f"{loc}  {f['detail']}")
                for c in f.get("contrast", []):
                    out.append(f"      | {c}")
            for name in item["flagged_files"]:
                x = inventory_by_file[name]
                if item["key"] == "stale":
                    out.append(f"  - {name}  {x['age_days']}日更新なし"
                               f"（更新 {x['modified']}）")
                else:
                    marks = []
                    if x["large"]:
                        marks.append(f"{x['bytes']}バイト")
                    if x.get("dense"):
                        marks.append(f"長行が多い（最長{x['max_line_chars']}文字）")
                    out.append(f"  - {name}  {'、'.join(marks)}")
        out.append("")
    out += ["## 処方（優先順位順。自動実行はしません。"
            "確認・承認してから直してください）"]
    out += [f"{i}. {s}" for i, s in enumerate(report["suggestions"], 1)]
    out += ["", "## ファイル一覧"]
    for x in report["inventory"]:
        marks = []
        if x["stale"]:
            marks.append(f"放置の可能性（{x['age_days']}日更新なし）")
        if x["large"]:
            marks.append("大きい")
        if x.get("dense"):
            marks.append(f"長行が多い（最長{x['max_line_chars']}文字）")
        out.append(f"- {x['file']}  {x['bytes']}バイト / {x['lines']}行 / "
                   f"更新 {x['modified']}" + (f"  [{', '.join(marks)}]" if marks else ""))
    out.append(f"合計: {len(report['inventory'])}ファイル、{report['total_bytes']}バイト")
    out += ["", "## この診断で分からないこと"]
    out += [f"- {s}" for s in report["unmeasurable"]]
    return "\n".join(out)


EXIT_OK = 0        # 健康
EXIT_FINDINGS = 1  # 要観察または要対応（要修正）
EXIT_ERROR = 2     # 実行エラー（パス不在・対象0件・不正な引数等）
EXIT_INTERRUPTED = 130  # Ctrl+C（SIGINT）で中断（128+2、シェルの慣例）


def exit_code_for(report: dict) -> int:
    """総合判定を終了コードに対応付ける。

    要観察も1にする。CIや他スキルから組み込むとき、確認すべき項目が
    ある状態を「成功」として素通りさせないため。要観察を許容したい
    場合は --json の overall.level を見て判断する。
    """
    return EXIT_OK if report["overall"]["level"] == "健康" else EXIT_FINDINGS


def _parse_today(value: str) -> date:
    try:
        return date.fromisoformat(value)
    except ValueError:
        raise argparse.ArgumentTypeError(
            f"基準日の形式が正しくありません: {value!r}"
            "（YYYY-MM-DD で指定してください）")


def main() -> int:
    try:
        return _main()
    except KeyboardInterrupt:
        # トレースバックは出さない。レポートは完成してから一度に出すため、
        # 点検中の中断では中途半端なレポートは出ない。書き込みは一切しない。
        print("\n中断しました（点検は完了していません）", file=sys.stderr)
        return EXIT_INTERRUPTED


def _main() -> int:
    parser = argparse.ArgumentParser(description="AIの身の回りの健康診断")
    parser.add_argument("paths", nargs="+", help="ファイルまたはフォルダ")
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--today", type=_parse_today,
                        help="基準日 YYYY-MM-DD（省略時は今日）")
    args = parser.parse_args()
    # 存在しないパスは実行エラー。一部だけ点検して「健康」と誤認させない。
    missing = [p for p in args.paths if not Path(p).expanduser().exists()]
    if missing:
        for p in missing:
            print(f"エラー: 見つかりません: {p}", file=sys.stderr)
        return EXIT_ERROR
    files = collect_files(args.paths)
    if not files:
        # 対象0件も実行エラー。何も点検していないのに健康とは言えない。
        print("エラー: 点検対象のファイルがありません"
              "（フォルダ内にテキスト系ファイルがない等）", file=sys.stderr)
        return EXIT_ERROR
    today = args.today or date.today()
    try:
        report = build_report(args.paths, today, files=files)
    except OSError as e:
        print(f"エラー: ファイルを読めませんでした: {e}", file=sys.stderr)
        return EXIT_ERROR
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print(render_text(report))
    return exit_code_for(report)


if __name__ == "__main__":
    # 出力先が閉じられたら（| head 等）BrokenPipeError のトレースバックを
    # 出さず、通常のUnixコマンドと同じくSIGPIPEで静かに終わる。
    try:
        import signal
        signal.signal(signal.SIGPIPE, signal.SIG_DFL)
    except (ImportError, AttributeError, ValueError, OSError):
        pass
    raise SystemExit(main())
