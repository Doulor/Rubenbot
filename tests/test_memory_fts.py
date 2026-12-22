"""FTS 全文索引召回：只优化召回，不改存储与保留策略（2026-12-22 定口径）。"""

import asyncio
import logging
from functools import partial

from rubenbot.adapters.base import MessageEvent
from rubenbot.memory import fts
from rubenbot.memory.timeline import search_timeline
from rubenbot.privacy import PrivacyGate

NOW = 1_800_000_000


def add_raw(store, text, **overrides):
    fields = dict(platform='console', sender_id='u1', sender_name='同名', chat_id='42',
                  chat_type='group', text=text, ts=NOW - 3600)
    return store.add_raw_message(**(fields | overrides))


def search(store, query, *, mode='on', exclude_chat=None, allow=None, limit=8, raw_only=False):
    store.fts_mode = mode
    if mode == 'on':
        store.fts_backfill_step()
    rows = asyncio.run(search_timeline(
        store, query, exclude_chat=exclude_chat, raw_only=raw_only,
        limit=limit, allow=allow, now=NOW))
    return [r.excerpt() for r in rows]


def candidates(store, query):
    store.fts_drain()
    expr = fts.match_expr(query)
    return fts.candidates(store._conn, expr) if expr else []


def test_bigram_index_two_char_and_english_prefix(store):
    add_raw(store, '昨天学委说离散数学上机报告交了')
    add_raw(store, 'magnolia 这首歌真的好听')
    assert candidates(store, '学委')
    assert candidates(store, '离散数学')
    assert candidates(store, '报告')
    assert candidates(store, 'magno')  # 英文前缀
    assert fts.match_expr('歌') is None  # 单字不走 FTS，兜底旧路径


def test_update_and_delete_sync(store):
    rid = add_raw(store, '今晚吃鸭腿饭')
    assert candidates(store, '鸭腿')
    with store._lock:
        store._conn.execute("UPDATE raw_messages SET text='今晚吃牛肉面' WHERE id=?", (rid,))
        store._conn.commit()
    assert not candidates(store, '鸭腿')
    assert candidates(store, '牛肉')
    with store._lock:
        store._conn.execute("DELETE FROM raw_messages WHERE id=?", (rid,))
        store._conn.commit()
    assert not candidates(store, '牛肉')


def test_ghost_after_source_delete_without_drain(store):
    rid = add_raw(store, '天文望远镜到了')
    store.fts_backfill_step()
    with store._lock:
        # 绕过排空直接删源行：索引残留也不能把幽灵结果带出来
        store._conn.execute("DELETE FROM raw_messages WHERE id=?", (rid,))
        store._conn.execute("DELETE FROM memory_fts_dirty")
        store._conn.commit()
    assert search(store, '天文望远镜') == []


def test_purge_clears_index_synchronously(store):
    add_raw(store, '我的秘密花园地址')
    store.add_event('console:u1', '秘密花园聚会', ts=NOW - 60,
                    source_chat='console:42', audience='group:42')
    store.add_memory('console:u1', '喜欢秘密花园', now=NOW)
    assert candidates(store, '秘密花园')
    store.purge_person('console:u1')
    # 不排空脏队列也立刻搜不到：清空在同一事务里清了索引
    expr = fts.match_expr('秘密花园')
    assert fts.candidates(store._conn, expr) == []


def test_sealed_and_blocked_not_indexed(store):
    store.add_event('console:u1', '封存的体检结果', ts=NOW - 60, sensitivity='sealed',
                    source_chat='console:42', audience='group:42')
    store.add_memory('console:u1', '封存的体检结论', sensitivity='sealed', now=NOW)
    rid = add_raw(store, '被封的体检原话')
    with store._lock:
        store._conn.execute("UPDATE raw_messages SET entity_blocked=1 WHERE id=?", (rid,))
        store._conn.commit()
    assert candidates(store, '体检') == []
    # 封存项不进索引；带隐私审查时旧路径兜底也不会把它们放出来
    store.privacy_enabled = True
    allow = partial(PrivacyGate(store, None).review_timeline, speaker='console:u2',
                    audience_now='group:42', owner_person_ids=set(), now=NOW,
                    target_platform='console', target_chat_id='42')
    assert search(store, '体检', allow=allow) == []


def test_trim_and_prune_no_ghost(store):
    for i in range(5):
        add_raw(store, f'第{i}条旧消息讲园艺', ts=NOW - 10000 + i, processed=True)
    add_raw(store, '最新一条讲园艺', ts=NOW - 60, processed=True)
    store.fts_backfill_step()
    store.trim_raw(keep_per_chat=1)
    hits = search(store, '园艺')
    assert hits == ['最新一条讲园艺']
    store.add_event('console:u1', '很久以前的园艺聚会', ts=NOW - 100 * 86400,
                    salience=0.1, source_chat='console:42', audience='group:42')
    store.fts_drain()
    store.prune_events(NOW - 90 * 86400, keep_salience=0.7)
    assert '很久以前的园艺聚会' not in search(store, '园艺聚会')


def test_single_char_fallback(store):
    add_raw(store, '这首歌循环一整天了')
    assert search(store, '歌') == ['这首歌循环一整天了']


def test_privacy_private_not_leaked_to_group(store):
    store.privacy_enabled = True
    add_raw(store, '我私下跟你说离职的事先别传', chat_type='private', chat_id='u1')
    target = MessageEvent(platform='console', sender_id='u2', sender_name='别人',
                          chat_id='42', chat_type='group', text='他离职了吗')
    allow = partial(PrivacyGate(store, None).review_timeline, speaker='console:u2',
                    audience_now='group:42', owner_person_ids=set(), now=NOW,
                    target_platform='console', target_chat_id='42')
    assert search(store, '离职', exclude_chat=target, allow=allow) == []


def test_replay_duck_leg_cross_session(store):
    add_raw(store, '我今晚吃的是鸭腿你知道吗', ts=NOW - 86400)
    target = MessageEvent(platform='console', sender_id='u1', sender_name='同名',
                          chat_id='u1', chat_type='private', text='我今晚吃的啥你知道吗')
    hits = search(store, target.text, exclude_chat=target, raw_only=True)
    assert hits and '鸭腿' in hits[0]


def test_replay_promise_ranks_before_chatter(store):
    add_raw(store, '我最喜欢你了这话只跟你说', chat_type='private', chat_id='u1',
            ts=NOW - 8 * 3600)
    for i in range(6):
        add_raw(store, f'凌晨碎嘴第{i}条喜欢刷屏', ts=NOW - 3600 + i)
    hits = search(store, '你最喜欢谁', limit=3)
    assert hits and '只跟你说' in hits[0]


def test_replay_song_referent(store):
    add_raw(store, '给你推荐 magnolia 这首歌听听', ts=NOW - 1800)
    add_raw(store, '今天食堂的菜有点咸', ts=NOW - 900)
    hits = search(store, '刚刚推荐了什么歌')
    assert hits and 'magnolia' in hits[0]


def test_shadow_logs_and_keeps_legacy_result(store, caplog):
    add_raw(store, '学委说离散数学报告交了')
    legacy = search(store, '离散数学', mode='off')
    with caplog.at_level(logging.INFO, logger='rubenbot.memory.timeline'):
        shadow = search(store, '离散数学', mode='shadow')
    assert shadow == legacy
    assert any('fts shadow:' in r.message for r in caplog.records)


def test_backfill_stock_rows(store):
    add_raw(store, '存量消息讲天文观测')
    store.add_memory('console:u1', '喜欢天文观测', now=NOW)
    with store._lock:
        # 模拟升级前的存量库：索引全空、回填标记未置
        store._conn.execute("DELETE FROM memory_fts")
        store._conn.execute("DELETE FROM memory_fts_map")
        store._conn.execute("DELETE FROM memory_fts_dirty")
        store._conn.execute("DELETE FROM meta WHERE key LIKE 'fts:%'")
        store._conn.commit()
    assert not store.fts_ready
    # 回填未完成时正式模式回退旧路径，照样找得到
    store.fts_mode = 'on'
    rows = asyncio.run(search_timeline(store, '天文观测', now=NOW))
    assert rows
    assert store.fts_backfill_step() is True
    assert store.fts_ready
    kinds = {kind for kind, _, _ in candidates(store, '天文观测')}
    assert kinds == {'raw', 'memory'}


def test_memories_indexed_for_later(store):
    store.add_memory('console:u1', '养了一只叫年糕的猫', now=NOW)
    assert [k for k, _, _ in candidates(store, '年糕')] == ['memory']


def test_recall_result_log_line(store, caplog):
    from rubenbot.config import MemoryConfig
    from rubenbot.memory.retrieve import MemoryReader

    add_raw(store, '学委说离散数学报告交了')
    store.fts_mode = 'shadow'
    reader = MemoryReader(store, None, MemoryConfig(), now_fn=lambda: NOW)
    with caplog.at_level(logging.INFO):
        text = asyncio.run(reader.recall(topic='离散数学', now=NOW))
    assert '离散数学' in text
    lines = [r.message for r in caplog.records if r.message.startswith('recall ')]
    assert lines and 'result=ok' in lines[-1] and 'reason=shadow' in lines[-1]
    assert 'hits=' in lines[-1] and 'ms=' in lines[-1] and 'topic_chars=4' in lines[-1]
    # 日志不带查询正文
    assert '离散数学' not in lines[-1]
