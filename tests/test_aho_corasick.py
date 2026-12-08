from __future__ import annotations

import unittest

from app.core.aho_corasick import AhoCorasickMatcher


class TestAhoCorasick(unittest.TestCase):
    def test_overlapping_english_and_chinese_patterns(self) -> None:
        matcher: AhoCorasickMatcher[str] = AhoCorasickMatcher(use_c_extension=False)
        for word in ("he", "she", "his", "hers", "微", "微信", "加微信"):
            matcher.add(word, word)
        matcher.build()

        self.assertEqual(set(matcher.search("ushers")), {"she", "he", "hers"})
        self.assertEqual(set(matcher.search("私聊加微信联系")), {"微", "微信", "加微信"})
        self.assertEqual(matcher.search("完全无关的文本"), [])

    def test_large_dictionary_accuracy(self) -> None:
        matcher: AhoCorasickMatcher[int] = AhoCorasickMatcher(use_c_extension=False)
        for i in range(10_000):
            matcher.add(f"ruleword_{i:05d}", i)
        matcher.build()

        hits = matcher.search("前导文本 ruleword_00042 中间文本 ruleword_09999 结尾")
        self.assertEqual(hits, [42, 9999])


if __name__ == "__main__":
    unittest.main()
