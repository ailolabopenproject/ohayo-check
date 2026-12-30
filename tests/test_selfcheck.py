#!/usr/bin/env python3
"""selfcheck のテスト（標準ライブラリのみ）。

実行: python3 -m unittest discover -s tests
"""
import signal
import subprocess
import sys
import tempfile
import time
import unittest
import zipfile
from unittest import mock
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import build_zip
import selfcheck

TODAY = date(2026, 12, 30)
EXAMPLES = Path(__file__).resolve().parent.parent / "examples"


class TestMessyExample(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.report = selfcheck.build_report([str(EXAMPLES / "messy")], TODAY)
        cls.types = [f["type"] for f in cls.report["findings"]]

    def test_conflicts_detected(self):
        self.assertIn("矛盾の可能性", self.types)

    def test_duplicate_detected(self):
        self.assertIn("重複行", self.types)

    def test_near_duplicate_detected(self):
        self.assertIn("近い重複", self.types)

    def test_expired_detected(self):
        self.assertIn("期限切れの可能性", self.types)

    def test_old_ref_detected(self):
        self.assertIn("旧版・古い参照", self.types)

    def test_stale_file_flagged(self):
        self.assertTrue(any(x["stale"] for x in self.report["inventory"]))

    def test_unmeasurable_section(self):
        self.assertTrue(any("自己申告" in s for s in self.report["unmeasurable"]))

    def test_suggestions_present(self):
        self.assertTrue(self.report["suggestions"])


class TestTidyExample(unittest.TestCase):
    def test_no_false_positives(self):
        report = selfcheck.build_report([str(EXAMPLES / "tidy")], TODAY)
        self.assertEqual(report["findings"], [])


class TestUnits(unittest.TestCase):
    def check(self, text):
        return selfcheck.check_file(Path("dummy.md"), text, TODAY)

    def test_context_exception_suppresses_conflict(self):
        text = "基本は簡潔に答えてください。ただし詳しく説明する場合は例外です。\n"
        self.assertEqual([f for f in self.check(text)
                          if f["type"] == "矛盾の可能性"], [])

    def test_allow_mark_suppresses(self):
        text = ("返事は簡潔にしてください。\n"
                "詳しく説明してください。 selfcheck:allow\n")
        self.assertEqual([f for f in self.check(text)
                          if f["type"] == "矛盾の可能性"], [])

    def test_future_deadline_not_flagged(self):
        text = "申し込みは2027-03-31まで有効です。\n"
        self.assertEqual(self.check(text), [])

    def test_past_date_without_deadline_word_not_flagged(self):
        text = "2025-01-01にプロジェクトを開始しました。\n"
        self.assertEqual(self.check(text), [])

    def test_cross_file_duplicate(self):
        with tempfile.TemporaryDirectory() as d:
            a = Path(d) / "a.md"
            b = Path(d) / "b.md"
            line = "ユーザーの好みを確認してから提案してください。"
            a.write_text(line + "\n", encoding="utf-8")
            b.write_text(line + "\n", encoding="utf-8")
            report = selfcheck.build_report([d], TODAY)
            self.assertIn("ファイル間の重複",
                          [f["type"] for f in report["findings"]])


class TestV02(unittest.TestCase):
    def report(self, **files):
        with tempfile.TemporaryDirectory() as d:
            for name, text in files.items():
                (Path(d) / f"{name}.md").write_text(text, encoding="utf-8")
            return selfcheck.build_report([d], TODAY)

    def types(self, **files):
        return [f["type"] for f in self.report(**files)["findings"]]

    def test_cross_file_conflict(self):
        self.assertIn("矛盾の可能性", self.types(
            a="返事は簡潔にしてください\n", b="詳しく説明してください\n"))

    def test_conditional_line_is_reported_weakly(self):
        self.assertIn("条件付き・要確認", self.types(
            a="友人と話すときはタメ口\n敬語を使ってください\n"))

    def test_number_conflict(self):
        for end in ("", "。"):
            types = self.types(a="回答の上限は500文字とすること\n",
                               b=f"回答の上限は900文字とすること{end}\n")
            self.assertIn("矛盾の可能性", types)

    def test_long_number_conflict_is_not_near_duplicate(self):
        line = "ユーザーへの回答はどんな場合でも上限を{}文字とすること\n"
        types = self.types(a=line.format(500) + line.format(900))
        self.assertNotIn("近い重複", types)

    def test_creation_date_is_not_deadline(self):
        self.assertNotIn("期限切れの可能性",
                         self.types(a="2026-01-01に作成。来月まで様子見\n"))

    def test_dotted_date_deadline(self):
        self.assertIn("期限切れの可能性", self.types(a="締切 2026.7.31\n"))

    def test_yearless_deadline(self):
        self.assertIn("年のない期限", self.types(a="締切: 7月31日\n"))

    def test_old_ref_no_false_positive(self):
        self.assertEqual(self.types(a="復旧手順と新旧比較の資料\n"), [])

    def test_secret_is_masked(self):
        line = "api_key = abcdef1234567890abcdef\n"
        out = selfcheck.render_text(self.report(a=line, b=line))
        self.assertIn("伏せ字", out)
        self.assertNotIn("abcdef1234567890", out)


class TestBothWordsInOneLine(unittest.TestCase):
    """1行に矛盾対の両語がある行（例: 敬語…以外はタメ口）の扱い。"""

    def findings(self, **files):
        with tempfile.TemporaryDirectory() as d:
            for name, text in files.items():
                (Path(d) / f"{name}.md").write_text(text, encoding="utf-8")
            return selfcheck.build_report([d], TODAY)["findings"]

    def test_both_words_line_vs_single_word_line_is_low_confidence(self):
        for single in ("敬語を使ってください\n", "タメ口で話してください\n"):
            with self.subTest(single=single):
                found = [f for f in self.findings(
                    a="敬語で話すとき以外はタメ口で話して\n" + single)
                    if f["type"] == "条件付き・要確認"]
                self.assertEqual(len(found), 1)
                self.assertEqual(found[0]["confidence"], "低")
                self.assertEqual(len(found[0]["contrast"]), 2)

    def test_both_words_line_alone_is_not_flagged(self):
        self.assertEqual(
            self.findings(a="敬語で話すとき以外はタメ口で話して\n"), [])

    def test_both_words_lines_together_are_not_flagged(self):
        self.assertEqual(self.findings(
            a="敬語で話すとき以外はタメ口で話して\n",
            b="タメ口で話すとき以外は敬語で話して\n"), [])

    def test_unconditional_pair_still_wins_over_both_words_line(self):
        found = self.findings(
            a="敬語で話すとき以外はタメ口で話して\n"
              "敬語を使ってください\nタメ口で話してください\n")
        conflicts = [f for f in found
                     if f["type"] in ("矛盾の可能性", "条件付き・要確認")]
        self.assertEqual(len(conflicts), 1)
        self.assertEqual(conflicts[0]["type"], "矛盾の可能性")
        self.assertEqual(conflicts[0]["confidence"], "高")


class TestDuplicateExemptions(unittest.TestCase):
    """実ファイル走査で出た誤検出（ID行・テンプレート見出し）の回帰テスト。"""

    def report(self, **files):
        with tempfile.TemporaryDirectory() as d:
            for name, text in files.items():
                (Path(d) / f"{name}.md").write_text(text, encoding="utf-8")
            return selfcheck.build_report([d], TODAY)

    def types(self, **files):
        return [f["type"] for f in self.report(**files)["findings"]]

    def test_similar_id_lines_are_not_near_duplicate(self):
        text = ('connection_identity: "muse1aaaabbbbccccddddeeeeffffgggg"\n'
                'muse_id: "muse1aaaabbbbccccddddeeeeffffhhhh"\n')
        self.assertEqual(self.types(a=text), [])

    def test_same_heading_across_files_is_not_duplicate(self):
        self.assertEqual(self.types(
            a="## The relationship\n甲さんとの関係のメモです。\n",
            b="## The relationship\n乙さんとの関係のメモです。\n"), [])

    def test_same_heading_within_file_is_not_duplicate(self):
        self.assertEqual(self.types(
            a="## 記録\n最初の記録です。\n## 記録\n次の記録です。\n"), [])

    def test_frontmatter_url_and_table_separator_are_exempt(self):
        line = ("status: active\n"
                "https://example.com/some/long/path/page\n"
                "| --- | --- | --- |\n")
        self.assertEqual(self.types(a=line, b=line), [])

    def test_instruction_duplicate_still_detected(self):
        line = "ユーザーの好みを確認してから提案してください。\n"
        types = self.types(a=line + line, b=line)
        self.assertIn("重複行", types)
        self.assertIn("ファイル間の重複", types)

    def test_instruction_near_duplicate_still_detected(self):
        types = self.types(
            a="ユーザーの好みを確認してから提案してください。\n"
              "ユーザーの好みを必ず確認してから提案してください。\n")
        self.assertIn("近い重複", types)

    def test_secret_assignment_duplicate_still_detected(self):
        line = "api_key = abcdef1234567890abcdef\n"
        self.assertIn("ファイル間の重複", self.types(a=line, b=line))

    def test_dense_long_line_file_is_suggestion_not_finding(self):
        kana = "あいうえおかきくけこさしすせそたちつてとなにぬねのはひふへほ"
        text = "\n".join(c * 200 for c in kana) + "\n"
        report = self.report(a=text)
        self.assertEqual(report["findings"], [])
        self.assertTrue(report["inventory"][0]["dense"])
        self.assertTrue(any("1行が長い" in s
                            for s in report["suggestions"]))

    def test_small_file_is_not_dense(self):
        report = self.report(a="短いメモです。\n")
        self.assertFalse(report["inventory"][0]["dense"])


class TestHealthReport(unittest.TestCase):
    """健康診断書表示: 総合判定・項目一覧・処方。"""

    def report(self, **files):
        with tempfile.TemporaryDirectory() as d:
            for name, text in files.items():
                (Path(d) / f"{name}.md").write_text(text, encoding="utf-8")
            return selfcheck.build_report([d], TODAY)

    def test_messy_is_action_required(self):
        report = selfcheck.build_report([str(EXAMPLES / "messy")], TODAY)
        self.assertEqual(report["overall"]["level"], "要対応")
        judgments = {i["name"]: i["judgment"] for i in report["items"]}
        self.assertEqual(judgments["指示の食い違い"], "× 要対応")
        self.assertEqual(judgments["古い期限の残り"], "△ 要確認")

    def test_tidy_is_healthy_with_all_items_listed(self):
        report = selfcheck.build_report([str(EXAMPLES / "tidy")], TODAY)
        self.assertEqual(report["overall"]["level"], "健康")
        self.assertEqual(len(report["items"]), 6)
        self.assertTrue(all(i["judgment"] == "○ 問題なし"
                            for i in report["items"]))
        out = selfcheck.render_text(report)
        for name in ("指示の食い違い", "同じ指示の繰り返し", "古い期限の残り",
                     "古い版への言及", "長く触っていないファイル",
                     "大きさ・読みにくさ"):
            self.assertIn(name, out)
        self.assertIn("検出なしは健康の保証ではありません", out)

    def test_low_confidence_only_is_observation(self):
        report = self.report(a="友人と話すときはタメ口\n敬語を使ってください\n")
        self.assertEqual(report["overall"]["level"], "要観察")
        item = report["items"][0]
        self.assertEqual(item["judgment"], "△ 要確認")
        self.assertTrue(report["suggestions"])  # 条件付きだけでも処方あり

    def test_stale_and_dense_are_observation(self):
        inventory = [{"file": "old.md", "stale": True, "large": False,
                      "dense": False},
                     {"file": "dense.md", "stale": False, "large": False,
                      "dense": True}]
        overall, items = selfcheck.summarize([], inventory)
        self.assertEqual(overall["level"], "要観察")
        by_key = {i["key"]: i for i in items}
        self.assertEqual(by_key["stale"]["judgment"], "△ 要確認")
        self.assertEqual(by_key["size"]["judgment"], "△ 要確認")
        self.assertEqual(by_key["conflicts"]["judgment"], "○ 問題なし")

    def test_render_structure_and_prescription_order(self):
        report = selfcheck.build_report([str(EXAMPLES / "messy")], TODAY)
        out = selfcheck.render_text(report)
        for section in ("## 総合判定: 要対応", "## 項目ごとの結果",
                        "何が問題か:", "どうすればいいか:", "- 詳細:",
                        "## 処方（優先順位順", "## ファイル一覧",
                        "## この診断で分からないこと"):
            self.assertIn(section, out)
        # 処方は食い違いが繰り返しより先
        self.assertLess(out.index("1. 指示の食い違い"),
                        out.index("同じ指示の繰り返しを寄せる"))

    def test_json_keeps_existing_fields_and_adds_overall_items(self):
        report = self.report(a="返事は簡潔にしてください\n")
        for key in ("today", "inventory", "total_bytes", "findings",
                    "savable_chars_estimate", "suggestions", "unmeasurable",
                    "overall", "items"):
            self.assertIn(key, report)
        self.assertEqual(set(report["overall"]),
                         {"level", "reason", "note"})


class TestSentenceUnits(unittest.TestCase):
    def findings(self, text):
        return (selfcheck.check_file(Path("dummy.md"), text, TODAY)
                + selfcheck.find_conflicts([(Path("dummy.md"), text)]))

    def types(self, text):
        return [f["type"] for f in self.findings(text)]

    def test_id_instruction_exact_duplicate(self):
        line = "返事の下書きには claude-sonnet-4-5-20250929 を使ってください\n"
        self.assertIn("重複行", self.types(line * 2))

    def test_setting_line_exact_duplicate(self):
        self.assertIn("重複行", self.types("language: Japanese\n" * 2))

    def test_condition_word_in_other_sentence(self):
        self.assertIn("矛盾の可能性", self.types(
            "返事は簡潔にしてください。分からないときは質問してください。\n"
            "詳しく説明してください。\n"))

    def test_conflict_inside_one_long_line(self):
        self.assertIn("矛盾の可能性", self.types(
            "返事は簡潔にしてください。詳しく説明してください。\n"))

    def test_duplicate_sentence_inside_long_lines(self):
        same = "提案の前に必ず好みを確認してください。"
        self.assertIn("重複行", self.types(
            "朝は挨拶します。" + same + "\n" + same + "夜は短く締めます。\n"))

    def test_no_split_inside_brackets(self):
        self.assertEqual(
            len(selfcheck.sentences("「はい。分かりました」と答える。")), 1)


class TestNumbersOnlyDifference(unittest.TestCase):
    """日付・数字だけ違う定型文は近い重複として咎めない。"""

    def findings(self, text):
        return (selfcheck.check_file(Path("dummy.md"), text, TODAY)
                + selfcheck.find_conflicts([(Path("dummy.md"), text)]))

    def types(self, text):
        return [f["type"] for f in self.findings(text)]

    def test_date_only_difference_is_not_near_duplicate(self):
        self.assertNotIn("近い重複", self.types(
            "これは2026-12-24の報告によるもので、同日に記録された。\n"
            "これは2026-12-25の報告によるもので、同日に記録された。\n"))

    def test_number_only_difference_is_not_near_duplicate(self):
        self.assertNotIn("近い重複", self.types(
            "第3回の点検では問題が見つからなかったため、そのまま記録した。\n"
            "第12回の点検では問題が見つからなかったため、そのまま記録した。\n"))

    def test_limit_number_conflict_is_still_conflict(self):
        types = self.types(
            "返事の上限は500文字までにしてください。\n"
            "返事の上限は900文字までにしてください。\n")
        self.assertIn("矛盾の可能性", types)
        self.assertNotIn("近い重複", types)

    def test_exact_duplicate_with_date_is_still_detected(self):
        line = "これは2026-12-24の報告によるもので、同日に記録された。\n"
        self.assertIn("重複行", self.types(line * 2))

    def test_paraphrase_near_duplicate_is_still_detected(self):
        self.assertIn("近い重複", self.types(
            "提案する前に、ユーザーの好みを必ず確認してください。\n"
            "提案する前に、ユーザーの好みをいつも確認してください。\n"))


class TestCitationBoilerplate(unittest.TestCase):
    """出典・記録の定型文は近い重複として咎めない。指示文は従来通り。"""

    def report(self, **files):
        with tempfile.TemporaryDirectory() as d:
            for name, text in files.items():
                (Path(d) / f"{name}.md").write_text(text, encoding="utf-8")
            return selfcheck.build_report([d], TODAY)

    def types(self, **files):
        return [f["type"] for f in self.report(**files)["findings"]]

    def test_source_name_difference_is_not_near_duplicate(self):
        self.assertNotIn("近い重複", self.types(a=
            "これは2026-12-24のGmail接続通知によるもので、同日に記録された。\n"
            "これは2026-12-25のGmail定期まとめによるもので、同日に記録された。\n"
            "これは2026-12-25の助手の技術報告によるもので、同日に記録された。\n"))

    def test_citation_label_difference_is_not_near_duplicate(self):
        self.assertNotIn("近い重複", self.types(a=
            "出典：2026-12-24の技術報告と接続記録のまとめ。\n"
            "出典：2026-12-25の実装報告と接続記録のまとめ。\n"))

    def test_instruction_paraphrase_with_citation_word_still_detected(self):
        self.assertIn("近い重複", self.types(a=
            "出典を確認してから、ユーザーの好みを提案に反映してください。\n"
            "出典を必ず確認してから、ユーザーの好みを提案に反映してください。\n"))

    def test_imperative_with_citation_phrase_still_detected(self):
        # 出典の定型句を含んでいても、命令形があれば指示文として扱う
        self.assertIn("近い重複", self.types(a=
            "この記録は技術報告によるもので、同日に記録されたため、"
            "提案の前に好みを確認してください。\n"
            "この記録は実装報告によるもので、同日に記録されたため、"
            "提案の前に好みを確認してください。\n"))

    def test_instruction_vs_citation_pair_still_detected(self):
        # 片方だけが定型文の対は除外しない
        self.assertIn("近い重複", self.types(a=
            "この記録は技術報告によるもので、同日に記録されたため、"
            "提案の前に好みを確認してください。\n"
            "この記録は技術報告によるもので、同日に記録されたため、"
            "提案の前に好みを確認した。\n"))

    def test_cross_file_reference_boilerplate_is_not_duplicate(self):
        line = "現在の要約は `~/MEMORY.md` の Commitments を参照。\n"
        self.assertNotIn("ファイル間の重複", self.types(a=line, b=line))

    def test_same_file_reference_repeat_still_detected(self):
        line = "現在の要約は `~/MEMORY.md` の Commitments を参照。\n"
        self.assertIn("重複行", self.types(a=line + line))


class TestInstructionNumberDifference(unittest.TestCase):
    def conflicts(self, text):
        return [f for f in selfcheck.find_conflicts([(Path("d.md"), text)])
                if f["type"] == "矛盾の可能性"]

    def test_time_difference_in_instruction(self):
        found = self.conflicts(
            "毎朝の確認の通知は必ず7時に送ってください。\n"
            "毎朝の確認の通知は必ず9時に送ってください。\n")
        self.assertEqual([f["confidence"] for f in found], ["中"])

    def test_list_markers_are_ignored(self):
        self.assertEqual(self.conflicts(
            "1. 結果は必ず報告してください。\n"
            "2. 結果は必ず報告してください。\n"), [])

    def test_record_sentences_are_not_conflicts(self):
        self.assertEqual(self.conflicts(
            "第3回の点検では問題がなかった。\n"
            "第4回の点検では問題がなかった。\n"), [])


class TestTargetAndSettingNumberDifference(unittest.TestCase):
    def conflicts(self, text):
        return [f for f in selfcheck.find_conflicts([(Path("d.md"), text)])
                if f["type"] == "矛盾の可能性"]

    def test_target_numbers_are_not_conflicts(self):
        for text in (
                "第1章を読んでください。\n第2章を読んでください。\n",
                "10ページを読んでください。\n20ページを読んでください。\n",
                "手順1を実行してください。\n手順2を実行してください。\n"):
            self.assertEqual(self.conflicts(text), [])

    def test_limit_with_target_stays_high(self):
        found = self.conflicts(
            "第1章は500文字以内。\n第2章は900文字以内。\n")
        self.assertEqual([f["confidence"] for f in found], ["高"])
        found = self.conflicts(
            "第3回までに提出してください。\n第5回までに提出してください。\n")
        self.assertEqual([f["confidence"] for f in found], ["高"])

    def test_target_and_time_difference_is_conflict(self):
        found = self.conflicts(
            "第1章を7時に読んでください。\n第2章を9時に読んでください。\n")
        self.assertEqual([f["confidence"] for f in found], ["中"])

    def test_setting_form_difference_is_medium(self):
        for text in (
                "通知は7時。\n通知は8時。\n",
                "返事は500文字。\n返事は900文字。\n",
                "通知：7時\n通知：8時\n",
                "通知は7時です。\n通知は8時です。\n"):
            found = self.conflicts(text)
            self.assertEqual([f["confidence"] for f in found], ["中"])

    def test_record_forms_are_not_conflicts(self):
        for text in (
                "夕食は20時。\n夕食は21時。\n",
                "参加者は3人。\n参加者は5人。\n",
                "通知1は7時。\n通知2は7時。\n"):
            self.assertEqual(self.conflicts(text), [])


class TestExitCodes(unittest.TestCase):
    """終了コード: 0=健康、1=要観察・要対応、2=実行エラー。"""

    SCRIPT = Path(__file__).resolve().parent.parent / "selfcheck.py"

    def run_cli(self, *args):
        return subprocess.run(
            [sys.executable, str(self.SCRIPT), *args],
            capture_output=True, text=True)

    def test_healthy_is_zero(self):
        r = self.run_cli(str(EXAMPLES / "tidy"), "--today", "2026-12-30")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("総合判定: 健康", r.stdout)

    def test_action_needed_is_one(self):
        r = self.run_cli(str(EXAMPLES / "messy"), "--today", "2026-12-30")
        self.assertEqual(r.returncode, 1, r.stderr)
        self.assertIn("総合判定: 要対応", r.stdout)

    def test_watch_is_one(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "instructions.md"
            p.write_text("通知は7時。\n通知は8時。\n", encoding="utf-8")
            r = self.run_cli(str(p), "--today", "2026-12-30")
        self.assertEqual(r.returncode, 1, r.stderr)
        self.assertIn("総合判定: 要観察", r.stdout)

    def test_missing_path_is_two(self):
        r = self.run_cli(str(EXAMPLES / "no-such-file.md"))
        self.assertEqual(r.returncode, 2)
        self.assertIn("見つかりません", r.stderr)
        self.assertEqual(r.stdout, "")

    def test_invalid_today_is_two(self):
        r = self.run_cli(str(EXAMPLES / "tidy"), "--today", "2026-13-40")
        self.assertEqual(r.returncode, 2)
        self.assertIn("基準日", r.stderr)
        self.assertNotIn("Traceback", r.stderr)

    def test_no_target_files_is_two(self):
        with tempfile.TemporaryDirectory() as d:
            r = self.run_cli(d)
        self.assertEqual(r.returncode, 2)
        self.assertIn("点検対象のファイルがありません", r.stderr)


class TestInterrupt(unittest.TestCase):
    """Ctrl+C（SIGINT）: トレースバックなし・終了コード130・部分出力なし。"""

    SCRIPT = Path(__file__).resolve().parent.parent / "selfcheck.py"

    def test_sigint_repeatedly(self):
        # 近い重複の多い合成データで、数秒かかる実行を作る
        base = "ユーザーの好みを確認してから、丁寧に提案してください。理由も添えてください。"
        with tempfile.TemporaryDirectory() as d:
            for i in range(30):
                lines = [f"- 項目{i}-{j}: {base} 補足{j % 7}番の注意書きです。"
                         for j in range(160)]
                (Path(d) / f"f{i:03d}.md").write_text(
                    "\n".join(lines), encoding="utf-8")
            for _ in range(2):  # 繰り返しキャンセルしても壊れないこと
                p = subprocess.Popen(
                    [sys.executable, str(self.SCRIPT), d],
                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
                time.sleep(0.4)
                p.send_signal(signal.SIGINT)
                out, err = p.communicate(timeout=30)
                self.assertEqual(p.returncode, 130, err)
                self.assertEqual(out, "")  # 中途半端なレポートは出ない
                self.assertIn("中断しました", err)
                self.assertNotIn("Traceback", err)
            # キャンセル後も通常実行できる（状態が壊れていない）
            r = subprocess.run(
                [sys.executable, str(self.SCRIPT), str(EXAMPLES / "tidy")],
                capture_output=True, text=True)
            self.assertEqual(r.returncode, 0, r.stderr)


class TestPackaging(unittest.TestCase):
    def test_zip_contains_only_allowlisted_files(self):
        with tempfile.TemporaryDirectory() as d:
            out = Path(d) / "selfcheck.zip"
            names = build_zip.build(out)
            with zipfile.ZipFile(out) as zf:
                self.assertEqual(zf.namelist(), names)
        self.assertIn("selfcheck/selfcheck.py", names)
        self.assertIn("selfcheck/examples/messy/memory.md", names)
        self.assertNotIn("selfcheck/REVIEW-PACKET.md", names)
        self.assertFalse(any("__pycache__" in n for n in names))

    def test_interrupt_keeps_existing_zip_and_leaves_no_tmp(self):
        # 書き込み途中で中断しても、壊れたZIPで既存を上書きしない
        with tempfile.TemporaryDirectory() as d:
            out = Path(d) / "selfcheck.zip"
            out.write_bytes(b"previous-good-zip")
            with mock.patch.object(
                    build_zip.zipfile, "ZipFile",
                    side_effect=KeyboardInterrupt):
                with self.assertRaises(KeyboardInterrupt):
                    build_zip.build(out)
            self.assertEqual(out.read_bytes(), b"previous-good-zip")
            self.assertEqual(list(Path(d).glob("*.tmp")), [])


if __name__ == "__main__":
    unittest.main()
