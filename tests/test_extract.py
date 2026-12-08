"""本文の取り出し（SPEC S9・3.4.1、A5 の取り出しの部分）。docs/CONTRACT.md 4 節の署名に合わせる。"""
import unittest
from pathlib import Path

from x_curator.extract import body_status, extract, substantive_len

ARTICLES = Path(__file__).resolve().parent / "fixtures" / "articles"


def read(name):
    return (ARTICLES / name).read_text(encoding="utf-8", errors="replace")


def page(inner, head=""):
    return f"<!doctype html><html><head>{head}</head><body>{inner}</body></html>"


class ExtractRules(unittest.TestCase):
    def test_c1_body_has_the_numbers_the_post_quotes(self):
        text = extract(read("sample-c1.html"))
        self.assertGreaterEqual(len(text), 1500)
        self.assertIn("608", text)
        self.assertIn("865", text)

    def test_all_four_samples_are_long_enough_to_have_a_body(self):
        for n in (1, 2, 3, 4):
            html = read(f"sample-c{n}.html")
            text = extract(html)
            self.assertEqual(body_status(html, text, None, "x"), ("ok", None), f"sample-c{n}")

    def test_prefers_article_over_the_rest_of_the_page(self):
        body = "本文" * 800  # 1,600 字
        html = page(f"<div>SIDE-NOISE</div><article><p>{body}</p></article>")
        text = extract(html)
        self.assertEqual(text, body)
        self.assertNotIn("SIDE-NOISE", text)

    def test_prefers_main_when_there_is_no_article(self):
        body = "x" * 1600
        html = page(f"<div>SIDE-NOISE</div><main><p>{body}</p></main>")
        self.assertEqual(extract(html), body)

    def test_short_article_falls_back_to_the_whole_page(self):
        html = page("<article><p>short body</p></article><div>" + "y" * 1600 + "</div>")
        text = extract(html)
        self.assertIn("short body", text)
        self.assertIn("y" * 1600, text)

    def test_skips_navigation_scripts_and_other_non_body_tags(self):
        skipped = ("script", "style", "nav", "header", "footer", "aside", "form", "noscript", "svg", "button")
        inner = "".join(f"<{t}>SKIP-{t}</{t}>" for t in skipped)
        html = page(inner + "<article><p>" + "z" * 1600 + "</p></article>")
        text = extract(html)
        self.assertIn("z" * 1600, text)  # 前提: 本文は取れている
        for t in skipped:
            self.assertNotIn(f"SKIP-{t}", text)

    def test_whole_page_fallback_also_skips_those_tags(self):
        html = page("<nav>SKIP-nav</nav><p>" + "w" * 1600 + "</p><script>SKIP-script</script>")
        text = extract(html)
        self.assertNotIn("SKIP-nav", text)
        self.assertNotIn("SKIP-script", text)
        self.assertIn("w" * 1600, text)

    def test_includes_img_alt_and_figcaption(self):
        html = page(
            '<article><p>' + "a" * 1600 + '</p><img src="x.png" alt="ALT-865">'
            "<figure><figcaption>CAPTION-608</figcaption></figure></article>"
        )
        text = extract(html)
        self.assertIn("ALT-865", text)
        self.assertIn("CAPTION-608", text)

    def test_img_inside_a_skipped_tag_adds_nothing(self):
        html = page('<nav><img alt="NAV-ALT"></nav><article><p>' + "a" * 1600 + "</p></article>")
        self.assertNotIn("NAV-ALT", extract(html))

    def test_entities_are_decoded_and_blank_lines_collapse(self):
        text = extract(page("<p>a &amp; b</p>\n\n\n<p>c</p>"))
        self.assertEqual(text, "a & b\nc")

    def test_nbsp_runs_collapse_to_one_space(self):
        text = extract(page("<p>a   \tb</p>"))
        self.assertEqual(text, "a b")


class BodyStatusLength(unittest.TestCase):
    def status_for(self, n):
        html = page("<article><p>" + "x" * n + "</p></article>")
        text = extract(html)
        self.assertEqual(len(text), n)  # 前提: 取り出した字数が n ちょうど
        return body_status(html, text, None, "any")

    def test_1499_chars_is_short(self):
        self.assertEqual(self.status_for(1499), ("none", "短い"))

    def test_1500_chars_has_a_body(self):
        self.assertEqual(self.status_for(1500), ("ok", None))

    def test_empty_page_is_short(self):
        self.assertEqual(body_status("", extract(""), None, "any"), ("none", "短い"))

    def test_length_counts_code_points_not_bytes(self):
        html = page("<article><p>" + "あ" * 1500 + "</p></article>")
        self.assertEqual(body_status(html, extract(html), None, "any"), ("ok", None))
        html = page("<article><p>" + "あ" * 1499 + "</p></article>")
        self.assertEqual(body_status(html, extract(html), None, "any"), ("none", "短い"))


class BodyStatusPaid(unittest.TestCase):
    def test_paid_fixtures_are_paid(self):
        for name in ("lennys-paid.html", "pragmatic-paid.html"):
            html = read(name)
            # 前提（空振りの防止）: 実物に audience の印がある
            self.assertIn('"audience":"only_paid"', html.replace('\\"', '"'), name)
            self.assertEqual(body_status(html, extract(html), None, "lennys"), ("none", "有料"), name)

    def test_free_fixtures_have_a_body(self):
        for name in ("lennys-free.html", "pragmatic-free.html"):
            html = read(name)
            # 前提: 無料の記事にも別の欄（write_comment_permissions）に only_paid が出る。見るのは audience の欄だけ
            self.assertIn("only_paid", html, name)
            self.assertNotIn('"audience":"only_paid"', html.replace('\\"', '"'), name)
            self.assertEqual(body_status(html, extract(html), None, "lennys"), ("ok", None), name)

    def test_paid_even_when_the_visible_text_is_long(self):
        html = page('<script>{"audience":"only_paid"}</script><article><p>' + "x" * 5000 + "</p></article>")
        self.assertEqual(body_status(html, extract(html), None, "any"), ("none", "有料"))

    def test_paid_wins_over_short(self):
        html = page('<script>{"audience":"only_paid"}</script><p>tiny</p>')
        self.assertEqual(body_status(html, extract(html), None, "any"), ("none", "有料"))

    def test_marker_written_with_escaped_quotes_is_found(self):
        # Substack は JSON を JS の文字列に包むので、引用符が \" で書かれる
        html = page('<script>window._preloads = JSON.parse("{\\"audience\\":\\"only_paid\\"}")</script><p>tiny</p>')
        self.assertIn('\\"audience\\":\\"only_paid\\"', html)
        self.assertEqual(body_status(html, extract(html), None, "any"), ("none", "有料"))

    def test_marker_with_spaces_around_the_colon_is_found(self):
        html = page('<script>{"audience" : "only_paid"}</script><p>tiny</p>')
        self.assertEqual(body_status(html, extract(html), None, "any"), ("none", "有料"))

    def test_other_audience_is_not_paid(self):
        html = page('<script>{"audience":"everyone"}</script><article><p>' + "x" * 2000 + "</p></article>")
        self.assertEqual(body_status(html, extract(html), None, "any"), ("ok", None))

    def test_marker_only_in_the_visible_text_is_still_checked_on_the_raw_html(self):
        # 印は取り出す前の html で見る。取り出した text に印があるだけでは決めない
        html = page("<p>" + "x" * 2000 + "</p>")
        text = extract(html) + ' "audience":"only_paid"'
        self.assertEqual(body_status(html, text, None, "any"), ("ok", None))

    def test_content_len_and_source_id_do_not_change_the_result(self):
        html = read("lennys-free.html")
        text = extract(html)
        results = {body_status(html, text, cl, sid) for cl in (None, 0, 100, 99999) for sid in ("lennys", "hn", "")}
        self.assertEqual(results, {("ok", None)})


if __name__ == "__main__":
    unittest.main()


class RelatedCards(unittest.TestCase):
    """関連記事のカードが article を 1 枚ずつ持ち、本文が article の外にあるページ（2026-12-04 webdesignerdepot.com）。"""

    def test_real_page_gets_the_body_not_the_cards(self):
        html = read("webdesignerdepot-cards.html")
        text = extract(html)
        self.assertIn("Lorem ipsum and the copy queue", text)
        self.assertIn("Stock-photo hunting", text)
        self.assertEqual(body_status(html, text, None, "tldr-design"), ("ok", None))

    def test_longest_single_article_wins_over_all_of_them_joined(self):
        cards = "".join(f"<article><h3>Card {i}</h3><p>{'c' * 300}…</p></article>" for i in range(8))  # つなぐと 2,400 字超
        body = "本文" * 800
        text = extract(page(cards + f"<div class='article-single'><p>{body}</p></div>"))
        self.assertIn(body, text)  # どのカードも 1,500 字未満なのでページ全体に切り替わる

    def test_page_of_only_cards_is_short(self):
        cards = "".join(f"<article><h3>Title {i}</h3><p>Title {i}</p><p>{'e' * 400}…</p></article>" for i in range(8))
        html = page(cards)
        text = extract(html)
        self.assertGreaterEqual(len(text), 1500)  # 前提: 字数だけなら本文ありになる
        self.assertEqual(body_status(html, text, None, "x"), ("none", "短い"))

    def test_one_or_two_cut_lines_do_not_count_against_a_short_real_article(self):
        body = "\n".join(["Real paragraph number %d with words." % i for i in range(60)] + ["More from this writer…", "Next…"])
        self.assertGreaterEqual(len(body), 1500)
        self.assertEqual(substantive_len(body), len(body))
        self.assertEqual(body_status("", body, None, "x"), ("ok", None))
