"""记忆文本归一与分词：事实 IDF 检索与 FTS 索引共用同一套切法。

英文/数字按整词，中文按字符 bigram（单字串退化为 unigram）。
FTS5 自带分词器切不了中文（unicode61 把整段中文当一个 token，
trigram 查不了两字词），所以入索引前先用这里切好再喂。
"""

from __future__ import annotations

import re
import unicodedata

_WORD_RE = re.compile(r"[a-zA-Z0-9_]+")
_CJK_RE = re.compile(r"[㐀-䶿一-鿿]+")
# 常见虚词/语气词，作为中文 unigram 时不提供信息量
_STOP_CHARS = set("的了是我你他她它们这那有在和也都就还吗呢吧啊呀哦嗯哈么什怎")
# 英文停用词
_STOP_WORDS = {
    "a", "an", "the", "is", "are", "was", "were", "be", "to", "of", "in", "on",
    "and", "or", "it", "this", "that", "i", "you", "he", "she", "we", "they",
}


def normalize(text: str) -> str:
    """全角转半角、转小写、压空白。"""
    text = unicodedata.normalize("NFKC", text or "").lower()
    return re.sub(r"\s+", " ", text).strip()


def tokenize(text: str) -> list[str]:
    """字母/数字整词 + 中文 bigram（单字串退化为 unigram）。"""
    text = normalize(text)
    tokens: list[str] = []
    for word in _WORD_RE.findall(text):
        if word not in _STOP_WORDS:
            tokens.append(word)
    for segment in _CJK_RE.findall(text):
        if len(segment) == 1:
            if segment not in _STOP_CHARS:
                tokens.append(segment)
            continue
        for i in range(len(segment) - 1):
            bigram = segment[i : i + 2]
            if bigram[0] in _STOP_CHARS and bigram[1] in _STOP_CHARS:
                continue
            tokens.append(bigram)
    return tokens


def jaccard(a: str, b: str) -> float:
    """两个句子的 token 集合 Jaccard 相似度。"""
    ta, tb = set(tokenize(a)), set(tokenize(b))
    if not ta and not tb:
        return 1.0
    if not ta or not tb:
        return 0.0
    return len(ta & tb) / len(ta | tb)
