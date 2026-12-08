"""確認画面の試験（PLAN Task 9）。node --test の件数を数えて unittest の件数に入れ、page.js の書き方を検査する。"""
import re
import shutil
import subprocess
import unittest
from pathlib import Path

R = Path(__file__).resolve().parents[1]
STATIC = R / "src/x_curator/static"
NODE_TESTS = 25  # tests/js/page.test.mjs の test の数（段階 3 で 5 本、採用済みのスワイプで 2 本、URL の追加で 1 本、今すぐ投稿で 1 本、12-03 12:31 の直しで 2 本、メニューで 1 本、投稿の数字で 1 本、手元の切り出しで 1 本、棒の単位とフォロワーで 1 本足した。引いて更新で 1 本足した）


class TestPage(unittest.TestCase):
    def test_node_pure_functions(self):
        node = shutil.which("node") or "/opt/homebrew/bin/node"
        self.assertTrue(Path(node).exists(), "node が無い")
        p = subprocess.run([node, "--test", "--test-reporter=tap", str(R / "tests/js/page.test.mjs")], capture_output=True, text=True, timeout=60)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertEqual(int(re.search(r"# pass (\d+)", p.stdout).group(1)), NODE_TESTS, p.stdout)
        self.assertEqual(int(re.search(r"# fail (\d+)", p.stdout).group(1)), 0)

    def test_no_dangerous_sinks(self):
        js = (STATIC / "page.js").read_text(encoding="utf-8")
        for sink in ["innerHTML", "outerHTML", "insertAdjacentHTML", "document.write", "eval(", "new Function"]:
            with self.subTest(sink=sink):
                self.assertNotIn(sink, js)
        self.assertNotIn("<script>", (STATIC / "page.html").read_text(encoding="utf-8"))
        self.assertIn("safeHref(", js)
        self.assertNotRegex(js, r"\.href\s*=(?!\s*safeHref\()")

    def test_wording_table(self):
        js = (STATIC / "page.js").read_text(encoding="utf-8") + (STATIC / "page.html").read_text(encoding="utf-8")
        words = ["候補", "採用", "採用済み", "投稿済み", "予約済み", "却下", "下書きを編集", "予約", "元に戻す", "予約を取り消す", "編集", "保存", "キャンセル",
                 "数字の誤りを直した", "本文に無い数字", "換算した数字",
                 "保存していない変更があります。破棄しますか？",
                 "ほかの画面で編集されました。再読み込みしてください。", "保存できませんでした",
                 "投稿の時間帯", "開始（時）", "終了（時）", "間隔（時間）", "まとめて予約", "本を予約", "すべて",
                 "空いている枠が足りません", "2本に同じ日時を選択しています", "開始・終了・間隔を見直してください"]
        for w in words:
            with self.subTest(word=w):
                self.assertIn(w, js)

    def test_stage3_words_are_not_in_page(self):
        """段階 3 の文言は messages.py の 1 か所に置き、page.js には書かない（PLAN J6。校正で直すのを 1 か所に閉じる）。"""
        import sys
        sys.path.insert(0, str(R / "src"))
        from x_curator import messages as M
        raw = (STATIC / "page.js").read_text(encoding="utf-8") + (STATIC / "page.html").read_text(encoding="utf-8")
        js = re.sub(r"/\*.*?\*/|(?<![:\\])//[^\n]*|<!--.*?-->", "", raw, flags=re.S)  # 説明のコメントは数えない（画面に出る文字だけを見る）
        self.assertIn("send.texts", js)
        words = [M.TAG_HANDED, M.TAG_SENDING, M.TAG_WAITING, M.TAG_DRY_RUN, M.ST_CHECK, M.ST_EXPIRED, M.ST_DRY_RUN, M.BTN_PAUSE,
                 M.BTN_RESUME, M.BTN_PAUSE_OK, M.Q_PAUSE, M.PAUSE_NOTE, M.TIMEOUT, M.HEAD_RELATED, M.HEAD_FOREIGN, M.LINK_X,
                 *M.CHOICES.values()]
        self.assertEqual(len(words), 19)
        self.assertEqual([w for w in words if w in js], [])
        self.assertIn("send.texts", js)  # サーバーの返す文言を使う

    def test_bulk_is_hidden_on_phone(self):
        """スマートフォンの幅ではまとめて予約を出さない（2026-12-02 清水さん「ボタンごと消して（PCでは残す）」）。"""
        css = (STATIC / "page.css").read_text(encoding="utf-8")
        m = re.search(r"@media \(max-width:760px\)\{[^}]*#bulk[^}]*\}", css)
        self.assertIsNotNone(m)
        self.assertIn("display:none", m.group(0))
        self.assertIn(".li-pick-hit", m.group(0))

    def test_pull_to_refresh_does_not_block_scroll(self):
        """引いて更新（2026-12-04 清水さん）は touch を passive で聞くだけでスクロールを止めず、印は PC の幅で出さない。"""
        js = (STATIC / "page.js").read_text(encoding="utf-8")
        css = (STATIC / "page.css").read_text(encoding="utf-8")
        for ev in ["touchstart", "touchmove", "touchend", "touchcancel"]:
            with self.subTest(ev=ev):
                i = js.index(f'document.addEventListener("{ev}"')
                nxt = js.find("addEventListener(", i + len("document.addEventListener("))
                self.assertIn("{ passive: true });", js[i:nxt if nxt > 0 else len(js)])
        self.assertNotIn("preventDefault", js[js.index("引いて更新（2026-12-04 17:21 清水さん）。スマートフォン"):])
        self.assertRegex(css, r"@media \(min-width:761px\)\{\.pull-mark\{display:none\}\}")

    def test_static_files_exist(self):
        for n in ["page.html", "page.js", "page.css", "ds-work.css", "fc-tokens.css", "fc-theme.css", "avatar.jpg"]:
            self.assertTrue((STATIC / n).exists(), n)


if __name__ == "__main__":
    unittest.main()
