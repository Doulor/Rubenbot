"""摘录卫生三修（2026-12-24 影子盲判后）：占位符过滤、查询清洗、覆盖分。

盲判结论：零重合样本 60% 新旧两路都烂，主因是占位符原话进摘录、
灌水轮次硬凑 6 条。修完继续影子，不开 fts_enabled。
"""

import asyncio
import logging

from rubenbot.memory.timeline import _placeholder_only, _substantive, search_timeline

NOW = 1_800_000_000


def add_raw(store, text, **overrides):
    fields = dict(platform='console', sender_id='u1', sender_name='同名', chat_id='42',
                  chat_type='group', text=text, ts=NOW - 3600)
    return store.add_raw_message(**(fields | overrides))


def search(store, query, *, mode='off', mentioned=(), limit=8):
    store.fts_mode = mode
    if mode == 'on':
        store.fts_backfill_step()
    rows = asyncio.run(search_timeline(
        store, query, mentioned=mentioned, raw_only=True, limit=limit, now=NOW))
    return [r.excerpt() for r in rows]


def test_placeholder_only_judgement():
    assert _placeholder_only('[视频]')
    assert _placeholder_only('[图片][表情]')
    assert _placeholder_only('[视频] 哈哈哈')
    assert not _placeholder_only('[视频] 这段剪辑绝了')
    assert not _placeholder_only('〔画面：一只橘猫趴在键盘上〕 [视频]')
    assert not _placeholder_only('哈哈哈')  # 纯文本灌水不归占位符过滤管
    assert not _placeholder_only('明天交离散数学报告')


def test_substantive_conservative():
    assert _substantive('猫')          # 单字话题不误杀
    assert _substantive('年糕')        # 两字人名/歌名不误杀
    assert _substantive('kfc')
    assert _substantive('谢谢你昨天帮我搬书')
    assert not _substantive('哈哈哈哈')
    assert not _substantive('嗯嗯哦哦')
    assert not _substantive('好的')
    assert not _substantive('😂😂😂')
    assert not _substantive('')


def test_placeholder_excluded_both_paths(store):
    # 占位符原话带 visual_text 时 FTS 能匹配上，但摘录只剩「[视频]」
    add_raw(store, '[视频]', visual_text='橘猫趴在键盘上睡觉的视频')
    add_raw(store, '我家橘猫昨天趴键盘上睡了一下午')
    for mode in ('off', 'on', 'shadow'):
        hits = search(store, '橘猫趴键盘', mode=mode)
        assert '[视频]' not in hits, mode
        assert any('橘猫' in hit for hit in hits), mode


def test_filler_query_skips_search(store, caplog):
    add_raw(store, '哈哈哈这个视频笑死我了')
    add_raw(store, '离散数学报告明天交')
    assert search(store, '哈哈哈哈') == []
    assert search(store, '[表情]') == []
    assert search(store, '〔图片视觉描述·非发言：一只橘猫〕') == []
    assert search(store, '好的') == []
    # 影子模式下跳过要可统计，且不冒充 fts shadow: 对比行
    with caplog.at_level(logging.INFO, logger='rubenbot.memory.timeline'):
        assert search(store, '哈哈哈哈', mode='shadow') == []
    assert any('fts shadow skipped: reason=no_substantive_query' in r.message
               for r in caplog.records)
    assert not any(r.message.startswith('fts shadow:') for r in caplog.records)


def test_short_query_not_killed(store):
    add_raw(store, '年糕是我养的猫')
    add_raw(store, '昨晚去吃 kfc 了')
    assert any('年糕' in hit for hit in search(store, '年糕'))
    assert any('kfc' in hit for hit in search(store, 'kfc'))
    assert any('年糕' in hit for hit in search(store, '猫'))


def test_filler_with_mentioned_still_searches_person(store):
    add_raw(store, '我期末复习到凌晨三点', sender_id='u9', sender_name='学委')
    add_raw(store, '别人聊期末复习计划', sender_id='u2')
    hits = search(store, '哈哈哈', mentioned={'console:u9'})
    assert hits and '凌晨三点' in hits[0]


def test_coverage_rescues_long_relevant(store):
    # 长文覆盖查询多个话题词，短灌水只撞一个词；bm25 长度惩罚下
    # 覆盖分应把长文顶到前面。
    add_raw(store, '免费积分模型额度活动说明：新用户注册送免费积分，'
                   '模型调用额度翻倍，活动期间充值再送积分，详情看公告原文说明。',
            ts=NOW - 7200)
    for i in range(6):
        add_raw(store, f'积分{i}', ts=NOW - 600 - i)
    hits = search(store, '免费积分模型额度活动', mode='on', limit=3)
    assert hits and '活动说明' in hits[0]
