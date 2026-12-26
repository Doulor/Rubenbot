"""召回再调一轮（2026-12-26 第二轮影子复盘后）。

第二轮：零重合 49.6%→24.4%，但 FTS 空命中涨到 10.2%，盲判残差
难例都烂 72%，病灶 legacy 反复捞同几条长文、FTS 捞短词面碎片。
三调：FTS 空命中回退 legacy（可观测）、legacy 长文降权、
FTS 查询侧停用 bigram 过滤。继续影子，不开 fts_enabled。
"""

import asyncio
import logging

from rubenbot.memory import fts
from rubenbot.memory.timeline import search_timeline

NOW = 1_800_000_000


def add_raw(store, text, **overrides):
    fields = dict(platform='console', sender_id='u1', sender_name='同名', chat_id='42',
                  chat_type='group', text=text, ts=NOW - 3600)
    return store.add_raw_message(**(fields | overrides))


def search(store, query, *, mode='off', limit=8):
    store.fts_mode = mode
    if mode in ('on', 'shadow'):
        store.fts_backfill_step()
    rows = asyncio.run(search_timeline(store, query, raw_only=True, limit=limit, now=NOW))
    return [r.excerpt() for r in rows]


def test_stop_bigrams_filtered_from_query_tokens():
    tokens = fts.query_tokens('我们今天去吃年糕怎么样')
    assert '年糕' in tokens
    for stop in ('我们', '今天', '怎么'):
        assert stop not in tokens
    # 人名/歌名/两字话题不误杀
    assert fts.query_tokens('年糕') == ['年糕']
    assert 'kfc' in fts.query_tokens('去吃kfc')
    # 全是停用词：无可用 token，match_expr 返回 None 走回退
    assert fts.query_tokens('我们今天怎么样') == []
    assert fts.match_expr('我们今天怎么样') is None


def test_fts_empty_falls_back_to_legacy(store, caplog):
    # 单字查询 FTS 无 token、或停用词查询，都应回退旧路拿到结果
    add_raw(store, '年糕是我养的猫')
    with caplog.at_level(logging.INFO, logger='rubenbot.memory.timeline'):
        hits = search(store, '猫', mode='on')
    assert any('年糕' in hit for hit in hits)
    assert store.last_search_path == 'legacy'
    assert any('fts recall fallback=legacy' in r.message for r in caplog.records)


def test_shadow_log_marks_fallback(store, caplog):
    add_raw(store, '年糕是我养的猫')
    with caplog.at_level(logging.INFO, logger='rubenbot.memory.timeline'):
        search(store, '猫', mode='shadow')
    shadow = [r.message for r in caplog.records if r.message.startswith('fts shadow:')]
    assert shadow and 'fallback=1' in shadow[0]


def test_legacy_long_text_demoted(store):
    # 长文靠长度撞中多个查询词，短而准的真相关应排前面
    long_text = '离散数学' + '闲聊灌水凑字数' * 200 + '报告'
    add_raw(store, long_text, ts=NOW - 600)
    add_raw(store, '离散数学报告明天交', ts=NOW - 7200)
    hits = search(store, '离散数学报告', mode='off', limit=2)
    assert hits and '明天交' in hits[0]


def test_legacy_relevant_long_text_still_found(store):
    # 真相关长文（整句命中）降权后仍进得来，不被误杀
    add_raw(store, '公告：免费积分模型额度活动说明' + '详情条款' * 150,
            ts=NOW - 7200)
    hits = search(store, '免费积分模型额度活动', mode='off', limit=3)
    assert any('活动说明' in hit for hit in hits)
