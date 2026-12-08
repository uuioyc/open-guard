from __future__ import annotations

from collections import deque
from typing import Generic, TypeVar

T = TypeVar("T")


class _TrieNode(Generic[T]):
    __slots__ = ("children", "fail", "outputs")

    def __init__(self) -> None:
        self.children: dict[str, _TrieNode[T]] = {}
        self.fail: _TrieNode[T] | None = None
        self.outputs: list[T] = []


class AhoCorasickMatcher(Generic[T]):
    """
    Aho-Corasick（AC 自动机）多模式字符串匹配引擎：
    - 核心原理：Trie 前缀树 + KMP 思想的 fail 失配指针（通过 BFS 构建）
    - 复杂度：扫描文本只需单趟 O(文本长度 + 命中数)，几乎与词库规模（1万/10万词）无关！
    - 兼顾体验：若系统安装了 C 扩展 `pyahocorasick`，自动走 C 加速；否则无缝使用内置纯 Python AC 自动机，
      确保 Windows 零 C++ 编译器也能开箱即用。
    """

    def __init__(self, use_c_extension: bool = True) -> None:
        self._root: _TrieNode[T] = _TrieNode()
        self._c_automaton = None
        self._use_c = use_c_extension
        self._pattern_count = 0
        self._built = False

        if self._use_c:
            try:
                import ahocorasick  # type: ignore[import-not-found]

                self._c_automaton = ahocorasick.Automaton()
            except ImportError:
                self._c_automaton = None

    @property
    def backend(self) -> str:
        return "pyahocorasick(C)" if self._c_automaton is not None else "python_ac"

    def add(self, keyword: str, payload: T) -> None:
        if not keyword:
            return
        self._pattern_count += 1
        self._built = False

        if self._c_automaton is not None:
            existing = self._c_automaton.get(keyword, None)
            if existing is None:
                self._c_automaton.add_word(keyword, [payload])
            else:
                existing.append(payload)
            return

        node = self._root
        for ch in keyword:
            nxt = node.children.get(ch)
            if nxt is None:
                nxt = _TrieNode()
                node.children[ch] = nxt
            node = nxt
        node.outputs.append(payload)

    def build(self) -> None:
        """编译自动机（通过 BFS 广度优先搜索构建 fail 失配指针）。"""
        if self._built:
            return
        self._built = True

        if self._c_automaton is not None:
            if self._pattern_count > 0:
                self._c_automaton.make_automaton()
            return

        queue: deque[_TrieNode[T]] = deque()
        for child in self._root.children.values():
            child.fail = self._root
            queue.append(child)

        while queue:
            curr = queue.popleft()
            for ch, nxt in curr.children.items():
                queue.append(nxt)
                fail_node = curr.fail
                while fail_node is not None and ch not in fail_node.children:
                    fail_node = fail_node.fail
                nxt.fail = fail_node.children[ch] if fail_node is not None else self._root
                if nxt.fail.outputs:
                    nxt.outputs.extend(nxt.fail.outputs)

    def search(self, text: str) -> list[T]:
        """单趟 O(L) 扫描文本，返回命中的所有规则载荷（按出现顺序去重）。"""
        if self._pattern_count == 0 or not text:
            return []
        if not self._built:
            self.build()

        hits: list[T] = []
        seen_ids: set[int] = set()

        if self._c_automaton is not None:
            for _end_idx, payloads in self._c_automaton.iter(text):
                for item in payloads:
                    obj_id = id(item)
                    if obj_id not in seen_ids:
                        seen_ids.add(obj_id)
                        hits.append(item)
            return hits

        node = self._root
        for ch in text:
            while node is not self._root and ch not in node.children:
                node = node.fail or self._root
            if ch in node.children:
                node = node.children[ch]
            if node.outputs:
                for item in node.outputs:
                    obj_id = id(item)
                    if obj_id not in seen_ids:
                        seen_ids.add(obj_id)
                        hits.append(item)
        return hits
