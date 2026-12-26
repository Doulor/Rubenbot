"""跨会话时间线：统一读取流水与事件，生成最近背景，检索相关原话。

压缩作业另按远近保留原样、周梗概或高显著度事件。

规则（见 SPEC「时间线层」）：
- ``compress_after_days``（默认 7 天）前、还没压缩过的事件，按人按自然周
  合并成一条 digest 事件；digest 的 salience 取子事件最大值，子事件标
  ``compressed=1``（只改标志，不删数据，需要时仍可回查原文）。
- ``prune_after_days``（默认 90 天）前只保留 salience ≥ 阈值的普通事件与
  digest，其余标记 compressed。

digest 的梗概由代码拼接子事件摘要得到——不让模型二次概括，避免编造，
也保证任务不依赖 LLM（失败面最小）。
"""

from __future__ import annotations

import json
import logging
import math
import re
import time
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass, field, fields
from datetime import datetime

from ..adapters.base import MessageEvent
from ..privacy.gate import OWNER_AUDIENCE, has_high_sensitivity_hint
from ..privacy.sealing import requests_secrecy
from . import fts as _fts
from .owner_statement import is_owner_self_statement
from .store import BOT_SENDER_ID, SELF_PERSON_ID, Event, MemoryStore, make_person_id

logger = logging.getLogger(__name__)

MAX_SNIPPETS = 6
MAX_SNIPPET_CHARS = 160
# 自我动作段单独成块、单独给预算：交付物（发文件）不能被「别处近况」挤掉。
# 预算按「真人跨会话记性」给：刚在别处说过的话（私聊承诺也算）要进得来，
# 不能只剩一两条蒸馏事件。隐私开启时仍由 reviewer(allow) 过滤，见各函数。
SELF_ACTION_MAX_CHARS = 1000
SELF_ACTION_MAX_LINES = 10
# 自我动作候选池：先攒一批再按与本轮消息的相关性排序。只按新旧取
# 前 10 条时，群里一晚闲聊就能把私聊里许的诺挤出段外（2026-12-17
# 上午复测实测：承诺原话排在第 21 位，模型只看到群聊碎嘴）。
SELF_ACTION_POOL = 256
# 别处近况的默认预算（core_context 对配置值取下限，0 仍表示关）。
RECENT_TIMELINE_MAX_CHARS = 2600
# 别处近况每个会话可占的行数：多条才看得出一段对话的来龙去脉，
# 但一个热闹群不能把预算吃光、把其他会话挤没。
RECENT_RAW_PER_PLACE = 4
RECENT_LINES_PER_PLACE = 6
# 历史渲染的时间断层门槛：短于这个间隔的连续对话不打断。
HISTORY_GAP_SECONDS = 30 * 60
_PAGE = 128
_FILLER = re.compile(r'你(?:还)?(?:知道|记得)(?:吗|么)?|你能告诉我|请问')
# 摘录卫生（2026-12-24 影子盲判：60% 样本新旧两路都烂）：占位符原话与
# 灌水查询是垃圾摘录的两个源头。占位符只在候选层过滤，不动索引写入；
# 查询清洗保守判定，短话题词/人名/歌名不能误杀。
_PLACEHOLDER = re.compile(
    r'\[(?:图片|视频|表情|动画表情|语音|文件|音乐|转发消息|聊天记录|位置|红包|链接|小程序'
    r'|sticker|image|video|record|file|music|face)[^\]]*\]|\[CQ:[^\]]*\]', re.IGNORECASE)
_VISUAL_SEGMENT = re.compile(r'〔[^〕]*〕')
# 语气/虚词：整段只剩这些字就没有可查的话题。
_FILLER_CHARS = set('的了是我你他她它们这那有在和也都就还吗呢吧啊呀哦嗯哈么什怎'
                    '嘿呵嘻噢哇欸诶呃唔哎唉嘛啦咯哒滴嘞呗哟喔耶嗨')
_FILLER_WORDS = {'ok', 'okay', 'hi', 'hello', 'hey', 'yeah', 'yes', 'no', 'em', 'emm', 'hmm'}
# 整句就是应答/招呼的灌水短语（精确匹配才算，带具体内容的不误杀）。
_FILLER_PHRASES = {
    '好的', '好吧', '行吧', '是的', '对的', '对啊', '确实', '真的', '假的', '笑死',
    '绝了', '无语', '可以', '没问题', '没事', '随便', '都行', '知道了', '明白',
    '收到', '晚安', '早安', '谢谢', '拜拜', '再见', '你好', '在吗', '在不在',
}


def _substantive(text: str) -> bool:
    """文本里有没有可查的实质词：一个实义汉字或英文词就算，保守不误杀。"""
    compact = ''.join(c for c in text if c.isalnum())
    if not compact or compact in _FILLER_PHRASES:
        return False
    words = re.findall(r'[a-zA-Z0-9]+', text)
    if any(w.lower() not in _FILLER_WORDS for w in words):
        return True
    return any('一' <= c <= '鿿' and c not in _FILLER_CHARS for c in text)


def _clean_query(query: str) -> str:
    """拼查询前剥视觉描述段与媒体占位符；被 @ 者走 mentioned 参数，不受影响。"""
    return _PLACEHOLDER.sub(' ', _VISUAL_SEGMENT.sub(' ', query)).strip()


def _placeholder_only(text: str) -> bool:
    """只有占位符（或占位符加灌水）的原话：摘录递给模型零信息量。

    带画面描述的事件摘要（〔画面：…〕[视频]）有实质内容，不算占位符；
    纯文本灌水不归这里管，避免误杀真人短句。
    """
    if not _PLACEHOLDER.search(text):
        return False
    return not _substantive(_PLACEHOLDER.sub(' ', text))


def _clip(text: str, length: int) -> str:
    return text if len(text) <= length else text[:max(0, length - 1)] + '…'


def _one_line(text: str) -> str:
    return ' '.join(text.split())


def _inbound_summary(text: str, visual: str) -> str:
    """保留字面出处；区分用户正文、画面描述，避免长配文挤掉图里内容。"""
    if visual:
        return f'〔画面：{_clip(_one_line(visual), 500)}〕 {_clip(_one_line(text), 160)}'.strip()
    return _clip(_one_line(text), 500)


def _sensitivity(text: str, visual: str) -> str:
    full = text + '\n' + visual
    return 'sealed' if requests_secrecy(full) else 'high' if has_high_sensitivity_hint(full) else 'normal'


def bind_inbound_timeline(store: MemoryStore) -> None:
    """在同一写事务里跟随感知回填和追封，不轮询、不重新插入已清空的行。

    临时触发器只服务当前连接，不给独立 WebUI 或旧版程序留下依赖 Python 函数的触发器。
    """
    with store._lock, store._conn:
        db = store._conn
        db.create_function('inbound_summary', 2, _inbound_summary)
        db.create_function('inbound_sensitivity', 2, _sensitivity)
        db.execute('CREATE INDEX IF NOT EXISTS idx_events_raw_id ON events(source_raw_id) WHERE source_raw_id IS NOT NULL')
        db.execute('''CREATE TEMP TRIGGER IF NOT EXISTS sync_inbound_media AFTER UPDATE OF text,visual_text
            ON raw_messages WHEN NEW.text<>OLD.text OR NEW.visual_text<>OLD.visual_text BEGIN
              UPDATE events SET summary=inbound_summary(NEW.text,NEW.visual_text), sensitivity=CASE
                WHEN sensitivity='sealed' OR inbound_sensitivity(NEW.text,NEW.visual_text)='sealed' THEN 'sealed'
                WHEN sensitivity='high' THEN 'high' ELSE inbound_sensitivity(NEW.text,NEW.visual_text) END
              WHERE source_raw_id=NEW.id AND kind='inbound'; END''')
        # 封存在独立连接也生效，不依赖 Python 函数；周梗概不得绕过迟到的追封。
        db.execute('''CREATE TRIGGER IF NOT EXISTS seal_inbound AFTER INSERT ON sealed_sources BEGIN
            UPDATE events SET sensitivity='sealed' WHERE kind='inbound' AND source_raw_id=NEW.raw_id;
            UPDATE events SET sensitivity='sealed' WHERE kind='digest' AND person_id=NEW.person_id
              AND source_chat=NEW.origin AND ts BETWEEN NEW.ts AND NEW.ts+604800 AND EXISTS
              (SELECT 1 FROM events c WHERE c.kind='inbound' AND c.source_raw_id=NEW.raw_id AND c.compressed=1
               AND c.source_chat_type=events.source_chat_type AND c.audience=events.audience);
            END''')


def record_inbound(store: MemoryStore, event: MessageEvent, raw_id: int, visual: str, *, owner: bool, now: float) -> None:
    from .retrieve import audience_for_chat

    has_media = any(s.type in ('image', 'sticker', 'record') for s in event.segments)
    audience = (OWNER_AUDIENCE if owner and not has_media and is_owner_self_statement(event.text)
                else audience_for_chat(event.chat_type, event.chat_id))
    store.add_event(make_person_id(event.platform, event.sender_id), _inbound_summary(event.text, visual),
                    kind='inbound', ts=now, now=now, salience=0.1, source_raw_id=raw_id,
                    source_chat=f'{event.platform}:{event.chat_id}', source_chat_type=event.chat_type,
                    sensitivity=_sensitivity(event.text, visual), audience=audience)


def finish_voice(store: MemoryStore, event: MessageEvent, *, owner: bool) -> bool:
    """转写到达时唤醒抽取；期间被清空就不重建事件。"""
    with store._lock, store._conn:
        db = store._conn
        updated = db.execute('UPDATE raw_messages SET text=?, processed=extraction_blocked WHERE id=?',
                             (event.text, event.raw_message_id))
        if not updated.rowcount:
            return False
        if (owner and not any(s.type in ('image', 'sticker') for s in event.segments)
                and is_owner_self_statement(event.text.removeprefix('[语音]').strip())):
            db.execute("UPDATE events SET audience=? WHERE source_raw_id=? AND kind='inbound'",
                       (OWNER_AUDIENCE, event.raw_message_id))
        return True


def describe_gap(seconds: float) -> str:
    """把一段已经过去的时间说成人话：刚刚 / 18 分钟前 / 9 小时前 / 昨天。"""
    seconds = max(0.0, float(seconds))
    if seconds < 90:
        return '刚刚'
    minutes = int(seconds // 60)
    if minutes < 60:
        return f'{minutes} 分钟前'
    hours = minutes // 60
    if hours < 24:
        return f'{hours} 小时前'
    days = hours // 24
    if days == 1:
        return '昨天'
    return f'{days} 天前'


def describe_span(seconds: float) -> str:
    """把一段时间长度说成人话（不带「前／后」）：18 分钟 / 9 小时 / 2 天。"""
    seconds = max(0.0, float(seconds))
    if seconds < 90:
        return '一会儿'
    minutes = int(seconds // 60)
    if minutes < 60:
        return f'{minutes} 分钟'
    hours = minutes // 60
    if hours < 24:
        return f'{hours} 小时'
    return f'{hours // 24} 天'


@dataclass(frozen=True)
class TimelineEntry:
    """一次在场见闻；受众和封存是元数据，不在时间线存取层判定。"""

    kind: str
    id: int
    platform: str
    chat_type: str
    chat_id: str
    chat_name: str
    person_id: str
    speaker: str
    text: str
    ts: float
    audience: str
    sensitivity: str
    source_raw_id: int | None
    entity_blocked: bool

    def excerpt(self, max_chars: int = MAX_SNIPPET_CHARS) -> str:
        return _clip(self.text, max_chars)

    def label(self, *, now: float | None = None) -> str:
        try:
            when = datetime.fromtimestamp(self.ts).strftime('%Y-%m-%d %H:%M')
        except (ValueError, OverflowError, OSError):
            when = '时间不详'
        if now is not None:
            # 绝对时间之外再给一个人话间隔：模型才不会把昨晚的话当成「刚刚」。
            when = f'{when}，{describe_gap(now - self.ts)}'
        kind = {'group': '群聊', 'private': '私聊'}.get(self.chat_type, '场合')
        ref = f'{self.platform}:{self.chat_id}' if self.platform and self.chat_id else self.audience or '出处不详'
        place = f'{self.chat_name}（{ref}）' if self.chat_name else ref
        return f'[{when}｜{kind} {_clip(_one_line(place), 80)}｜{_clip(_one_line(self.speaker), 40)}]'

    def line(self, max_chars: int = MAX_SNIPPET_CHARS, *, now: float | None = None) -> str:
        return f'{self.label(now=now)} {self.excerpt(max_chars)}'


AllowBatch = Callable[[list[TimelineEntry]], Awaitable[list[TimelineEntry]]]
_ENTRY_FIELDS = tuple(f.name for f in fields(TimelineEntry))


def read_timeline(store: MemoryStore, *, since: float | None = None, now: float | None = None,
                  person_id: str | None = None, exclude_chat: MessageEvent | None = None,
                  raw_only: bool = False, include_self: bool = False, limit: int = 256, offset: int = 0,
                  prefer_events: bool = False, latest_raw: bool = False,
                  terms: tuple[tuple[str, int], ...] = (), mentioned: Iterable[str] = ()) -> list[TimelineEntry]:
    """读取统一时间线的一页；默认最新在先，有检索词时先比相关性再比时间。"""
    if limit <= 0 or (exclude_chat and (exclude_chat.chat_type not in ('private', 'group') or not exclude_chat.chat_id)):
        return []
    place = (exclude_chat.platform, exclude_chat.chat_type, str(exclude_chat.chat_id)) if exclude_chat else None
    rows = store.timeline_rows(since=since, until=time.time() if now is None else now,
                               person_id=person_id, exclude_chat=place, raw_only=raw_only,
                               include_self=include_self, prefer_events=prefer_events,
                               latest_raw=latest_raw, terms=terms, mentioned=tuple(mentioned),
                               limit=limit, offset=offset)
    return [TimelineEntry(**{key: row[key] for key in _ENTRY_FIELDS}) for row in rows]


async def recent_timeline(store: MemoryStore, event: MessageEvent, *, hours: float = 24,
                          char_limit: int = RECENT_TIMELINE_MAX_CHARS, allow: AllowBatch | None = None,
                          now: float | None = None, include_self: bool | None = None) -> list[str]:
    """别处近况：记忆按时间不按会话，别处（私聊+群聊）刚发生的事都可达。

    每个会话可占多条（raw 与事件分别封顶），预算内按新到旧取。
    这里不设会话墙：隐私开启时由 ``allow``（reviewer）按受众过滤，
    隐私关闭时不该再有写死的私聊/群聊之分。当前会话本身由
    ``exclude_chat`` 排除，不与本会话历史重复注入。
    """
    if hours <= 0 or char_limit <= 0:
        return []
    now = time.time() if now is None else now
    lines: list[str] = []
    place_lines: dict[tuple[str, str, str], int] = {}
    place_raw: dict[tuple[str, str, str], int] = {}
    seen_texts: set[tuple[str, str, str, str]] = set()
    offset = 0
    while True:
        # latest_raw 不再开启：它在 SQL 层就把每个会话压成一条 raw，
        # 一段对话的来龙去脉（谁先问、bot 怎么答）全丢了。
        page = read_timeline(store, since=now - hours * 3600, now=now, exclude_chat=event,
                             include_self=event.is_private if include_self is None else include_self,
                             prefer_events=True, latest_raw=False, limit=_PAGE, offset=offset)
        if not page:
            return lines

        def capped(row: TimelineEntry) -> bool:
            place = row.platform, row.chat_type, row.chat_id
            if place_lines.get(place, 0) >= RECENT_LINES_PER_PLACE:
                return True
            return row.kind == 'raw' and place_raw.get(place, 0) >= RECENT_RAW_PER_PLACE

        candidates = [r for r in page if not capped(r)]
        for row in (await allow(candidates) if allow and candidates else candidates):
            place = row.platform, row.chat_type, row.chat_id
            if capped(row):
                continue
            # 同一句话的 raw 与蒸馏事件、或重复投递，只留一条。
            key = (*place, _one_line(row.text))
            if key in seen_texts:
                continue
            seen_texts.add(key)
            prefix = row.label(now=now) + ' '
            line = prefix + _clip(_one_line(row.text), 100 if row.kind == 'raw' else MAX_SNIPPET_CHARS)
            remaining = char_limit - bool(lines)
            if len(line) > remaining:
                # 即便预算很小也不孤零零地截出半个来源标签。
                if remaining > len(prefix) + 1:
                    lines.append(line[:remaining - 1] + '…')
                return lines
            lines.append(line)
            place_lines[place] = place_lines.get(place, 0) + 1
            if row.kind == 'raw':
                place_raw[place] = place_raw.get(place, 0) + 1
            char_limit = remaining - len(line)
        if len(page) < _PAGE or not char_limit:
            return lines
        # 整页都撞上单会话封顶：再往旧翻只会是同一批热闹会话的更旧消息，
        # 不为凑多样性无界扫描。隐私裁定整页扣下时不走这条（candidates
        # 非空只是被 allow 扣下），继续翻页找能放行的。
        if lines and not candidates:
            return lines
        offset += len(page)


async def recent_related_events(store: MemoryStore, event: MessageEvent, *, hours: float = 24,
                                allow: AllowBatch | None = None, now: float | None = None) -> list[str]:
    """私聊独立的 600 字预算：本人在群里的发言，以及群里明确 @ / 回复本人的事件。"""
    if not event.is_private or not event.sender_id or hours <= 0:
        return []
    now = time.time() if now is None else now
    # 最近的一张图通常靠时间就能找回；明确问一个话题时让相关旧事件排在闲聊之前。
    from .normalize import expand_query

    terms = _query_terms(expand_query(event.text))
    weights = '+'.join(f'(instr(lower(e.summary),:q{i})>0)*{w}' for i, (_, w) in enumerate(terms)) or '0.0'
    params = {f'q{i}': term for i, (term, _) in enumerate(terms)}
    person = make_person_id(event.platform, event.sender_id)
    lines: list[str] = []
    remaining = SELF_ACTION_MAX_CHARS
    offset = 0
    while True:
        # 在分页前按真实账号筛选，不让热闹的无关群耗光预算。老蒸馏事件可能已没有流水。
        # weights 只含内部整数权重与命名参数；所有查询词通过 params 绑定。
        with store._lock:
            rows = store._conn.execute(f'''SELECT e.*, substr(e.source_chat,instr(e.source_chat, ':')+1) chat_id,
                COALESCE(NULLIF(r.sender_name,''), NULLIF(p.display_name,''), e.person_id) speaker,
                COALESCE(i.name,'') chat_name, COALESCE(r.entity_blocked,0) blocked
                FROM events e LEFT JOIN raw_messages r ON r.id=e.source_raw_id AND r.platform=:platform
                  AND r.platform||':'||r.chat_id=e.source_chat AND r.chat_type='group'
                LEFT JOIN people p ON p.person_id=e.person_id
                LEFT JOIN identity_cache i ON i.platform=:platform AND i.kind='group' AND i.group_id=''
                  AND :platform||':'||i.object_id=e.source_chat
                WHERE e.ts BETWEEN :since AND :now AND e.compressed=0 AND e.person_id<>'self'
                  AND substr(e.source_chat,1,instr(e.source_chat,':')-1)=:platform
                  AND (e.source_chat_type='group' OR (e.source_chat_type='' AND e.audience LIKE 'group:%'))
                  AND (e.person_id=:person OR r.reply_sender_id=:uid OR EXISTS
                      (SELECT 1 FROM json_each(r.mentions) WHERE key=:uid))
                ORDER BY ({weights}) DESC,e.ts DESC,e.id DESC LIMIT :limit OFFSET :offset''',
                dict(**params, platform=event.platform, uid=event.sender_id, person=person, since=now-hours*3600,
                     now=now, limit=_PAGE, offset=offset)).fetchall()
        entries = [TimelineEntry('event', r['id'], event.platform, 'group', r['chat_id'], r['chat_name'],
                                 r['person_id'], r['speaker'], r['summary'], r['ts'], r['audience'], r['sensitivity'],
                                 r['source_raw_id'], bool(r['blocked'])) for r in rows]
        for row in (await allow(entries) if allow and entries else entries):
            prefix = row.label(now=now) + ' '
            if remaining <= len(prefix) + 1:
                return lines
            line = prefix + _clip(_one_line(row.text), min(500, remaining - len(prefix)))
            lines.append(line)
            remaining -= len(line) + 1
            if len(lines) >= SELF_ACTION_MAX_LINES:
                return lines
        if len(rows) < _PAGE:
            return lines
        offset += len(rows)


async def recent_self_actions(store: MemoryStore, event: MessageEvent, *, hours: float = 24,
                              char_limit: int = SELF_ACTION_MAX_CHARS, allow: AllowBatch | None = None,
                              limit: int = SELF_ACTION_MAX_LINES,
                              now: float | None = None) -> list[str]:
    """回看 bot 自己近期在其他会话的动作（说过的话、发过的文件）。

    「别处近况」只讲别人做了什么，回答不了「你刚刚给我发过什么」/「你刚
    跟她承诺了什么」：那问的是 bot 自己的动作。这里单独取自我时间线
    （``person_id='self'``）并单独占一段预算，交付物不会被别处近况挤掉。

    来源不设墙：私聊里说过的话和群聊里的一样，都是「我刚说过的话」，
    真人不会换个会话就忘掉自己刚许的诺。当前会话是私聊还是群聊也不
    设墙。隐私开启时由 ``allow``（reviewer）按受众过滤——私聊来源的
    自我动作在那条路上会被扣下；隐私关闭时不该再有写死的会话墙。

    自我事件之外再并上流水里 bot 的原话（``__bot__``）：有些发言只有
    raw 流水、没有自我事件（或事件摘要被截断），只取事件会漏掉刚说
    的原话。两边同处同文只留一条。

    取舍先按与本轮消息的相关性、再按新旧：被问「你最喜欢谁」时，
    昨晚私聊里许的诺比凌晨群里随口的碎嘴更该进段。相关性为零时
    退化为纯新旧序，「刚刚给我发过什么」照旧看最近的交付。
    """
    if hours <= 0 or char_limit <= 0 or limit <= 0:
        return []
    now = time.time() if now is None else now
    since = now - hours * 3600
    seen: list[tuple[tuple[str, str, str], str]] = []
    pool: list[TimelineEntry] = []
    event_offset = 0
    raw_offset = 0
    while len(pool) < SELF_ACTION_POOL:
        page = read_timeline(store, since=since, now=now, person_id=SELF_PERSON_ID,
                             exclude_chat=event, include_self=True, limit=_PAGE, offset=event_offset)
        raw_page = _self_raw_entries(store, event, since=since, now=now,
                                     limit=_PAGE, offset=raw_offset)
        if not page and not raw_page:
            break
        merged = sorted([*page, *raw_page], key=lambda r: (r.ts, r.id), reverse=True)
        rows = []
        for row in merged:
            place = row.platform, row.chat_type, row.chat_id
            text = _one_line(row.text)
            # 同处同文（事件摘要是原话的截断也算）只留先到的那条。
            if any(place == seen_place and (text == seen_text or (
                    min(len(text), len(seen_text)) >= 20
                    and (text in seen_text or seen_text in text)))
                   for seen_place, seen_text in seen):
                continue
            seen.append((place, text))
            rows.append(row)
        # 先过审查再排序：被扣下的不参与相关性竞争，也不占候选池。
        pool.extend((await allow(rows) if allow else rows) if rows else [])
        if len(page) < _PAGE and len(raw_page) < _PAGE:
            break
        event_offset += len(page)
        raw_offset += len(raw_page)
    terms = _query_terms(event.text)

    def relevance(row: TimelineEntry) -> int:
        text = row.text.lower()
        return sum(weight for term, weight in terms if term in text)

    pool.sort(key=lambda r: (relevance(r), r.ts, r.id), reverse=True)
    lines: list[str] = []
    for row in pool:
        prefix = row.label(now=now) + ' '
        line = prefix + _clip(_one_line(row.text), MAX_SNIPPET_CHARS)
        remaining = char_limit - bool(lines)
        if len(line) > remaining:
            if remaining > len(prefix) + 1:
                lines.append(line[:remaining - 1] + '…')
            break
        lines.append(line)
        char_limit = remaining - len(line)
        if len(lines) >= limit or not char_limit:
            break
    return lines


def _self_raw_entries(store: MemoryStore, event: MessageEvent, *, since: float, now: float,
                      limit: int, offset: int) -> list[TimelineEntry]:
    """流水里 bot 自己在别处说过的原话。

    ``timeline_rows`` 把 ``__bot__`` 流水排除在通用时间线外（防自己的话
    被当旁证），自我动作段要原话只能在这里直查流水表，与
    ``recent_related_events`` 直查 events 的做法一致。
    """
    with store._lock:
        rows = store._conn.execute(
            '''SELECT r.id, r.platform, r.chat_type, r.chat_id, r.text, r.ts,
                      r.entity_blocked, COALESCE(i.name, '') chat_name
               FROM raw_messages r
               LEFT JOIN identity_cache i ON i.platform=r.platform AND i.object_id=r.chat_id
                 AND i.group_id='' AND i.kind=CASE r.chat_type
                     WHEN 'group' THEN 'group' WHEN 'private' THEN 'user' ELSE '' END
               WHERE r.sender_id=? AND r.text<>'' AND r.chat_type IN ('private', 'group')
                 AND r.ts BETWEEN ? AND ?
                 AND NOT (r.platform=? AND r.chat_id=? AND r.chat_type=?)
               ORDER BY r.ts DESC, r.id DESC LIMIT ? OFFSET ?''',
            (BOT_SENDER_ID, since, now, event.platform, str(event.chat_id), event.chat_type,
             limit, offset),
        ).fetchall()
    return [TimelineEntry(
        kind='raw', id=r['id'], platform=r['platform'], chat_type=r['chat_type'],
        chat_id=r['chat_id'], chat_name=r['chat_name'], person_id=SELF_PERSON_ID,
        speaker='我', text=r['text'], ts=r['ts'],
        audience='private' if r['chat_type'] == 'private' else f"group:{r['chat_id']}",
        sensitivity='normal', source_raw_id=r['id'], entity_blocked=bool(r['entity_blocked']),
    ) for r in rows]


def _query_terms(query: str) -> tuple[tuple[str, int], ...]:
    from .retrieve import normalize, tokenize

    query = _FILLER.sub(' ', normalize(query)).strip()
    # bigram 给较高权重；「吃啥」对「吃的」等说法仍可通过实义单字找到。
    terms = dict.fromkeys(tokenize(query), 4)
    for c in query:
        if '一' <= c <= '鿿' and c not in '的了是我你他她它们这那有在和也都就还吗呢吧啊呀哦嗯哈么什怎得说今啥':
            terms.setdefault(c, 1)
    if len(query) > 1 and terms:
        terms.pop(query, None)
        terms = {query: 8, **terms}
    # 很长的粘贴文本不能展开成上千个 SQL 运算符或绑定参数。
    return tuple(terms.items())[:32]


def _text_key(text: str) -> str:
    from .retrieve import normalize

    return ''.join(c for c in normalize(text) if c.isalnum())


async def _filter_hits(candidates, *, omitted, visible_ids, allow, limit):
    """候选过排除/去重/隐私审查后取前 limit 条；新旧两路共用。"""
    result: list[TimelineEntry] = []
    seen = set()
    pool = [e for e in candidates
            if not (e.kind == 'raw' and e.id in visible_ids)
            and _text_key(e.text) not in omitted
            and not _placeholder_only(e.text)]
    for e in (await allow(pool) if allow and pool else pool):
        # 同一句被不同人说过，不能把甲的证词归给乙。
        key = (e.person_id, _text_key(e.excerpt()))
        if key not in seen:
            result.append(e)
            seen.add(key)
        if len(result) == limit:
            break
    return result


async def _search_legacy(store, query, *, exclude_chat, omitted, visible_ids,
                         raw_only, mentioned, person_id, since, limit, allow, now):
    terms = _query_terms(query)
    result: list[TimelineEntry] = []
    seen = set()
    offset = 0
    while True:
        page = read_timeline(store, since=since, now=now, person_id=person_id, exclude_chat=exclude_chat,
                             raw_only=raw_only, terms=terms, mentioned=mentioned, limit=_PAGE, offset=offset)
        if not page:
            return result
        candidates = [e for e in page if not (e.kind == 'raw' and e.id in visible_ids)
                      and _text_key(e.text) not in omitted
                      and not _placeholder_only(e.text)]
        for e in (await allow(candidates) if allow and candidates else candidates):
            key = (e.person_id, _text_key(e.excerpt()))
            if key not in seen:
                result.append(e)
                seen.add(key)
            if len(result) == limit:
                return result
        if len(page) < _PAGE:
            return result
        offset += len(page)


def _fts_entries(store, query, *, exclude_chat, raw_only, mentioned, person_id, since, now):
    """FTS 候选回源表取正文并重排；无可用查询词/无候选返回空列表。"""
    from .normalize import expand_query
    from .text import normalize

    expr = _fts.match_expr(expand_query(query))
    if expr is None or not store.fts_available:
        return []
    # 检索前顺手排空一小批脏队列，刚说的话不用等维护循环（5 分钟）才可查
    store.fts_drain(limit=200)
    with store._lock:
        cand = _fts.candidates(store._conn, expr, limit=256)
    if not cand:
        return []
    bm25 = {(kind, ref_id): score for kind, ref_id, score in cand}
    raw_ids = [ref_id for kind, ref_id, _ in cand if kind == 'raw']
    event_ids = [] if raw_only else [ref_id for kind, ref_id, _ in cand if kind == 'event']
    entries: dict[tuple[str, int], tuple[TimelineEntry, float]] = {}
    with store._lock:
        if raw_ids:
            rows = store._conn.execute(
                """SELECT r.*, COALESCE(NULLIF(r.sender_name,''), NULLIF(p.display_name,''), r.sender_id) speaker,
                          COALESCE(i.name,'') chat_name
                   FROM raw_messages r
                   LEFT JOIN people p ON p.person_id=r.platform||':'||r.sender_id
                   LEFT JOIN identity_cache i ON i.platform=r.platform AND i.object_id=r.chat_id
                        AND i.group_id='' AND i.kind=CASE r.chat_type WHEN 'group' THEN 'group'
                        WHEN 'private' THEN 'user' ELSE '' END
                   WHERE r.id IN (SELECT value FROM json_each(?))""",
                (json.dumps(raw_ids),),
            ).fetchall()
            for r in rows:
                if (r['chat_type'] not in ('private', 'group') or not r['sender_id']
                        or r['sender_id'].startswith('__') or not r['text']):
                    continue
                entry = TimelineEntry(
                    'raw', r['id'], r['platform'], r['chat_type'], r['chat_id'], r['chat_name'],
                    f"{r['platform']}:{r['sender_id']}", r['speaker'], r['text'], r['ts'],
                    'private' if r['chat_type'] == 'private' else f"group:{r['chat_id']}",
                    'normal', r['id'], bool(r['entity_blocked']))
                entries[('raw', r['id'])] = (entry, 0.1)
        if event_ids:
            rows = store._conn.execute(
                """SELECT e.*, COALESCE(NULLIF(r.sender_name,''), NULLIF(p.display_name,''), e.person_id) speaker,
                          COALESCE(i.name,'') chat_name, COALESCE(r.entity_blocked,0) blocked,
                          r.chat_type raw_chat_type
                   FROM events e
                   LEFT JOIN people p ON p.person_id=e.person_id
                   LEFT JOIN raw_messages r ON r.id=e.source_raw_id
                        AND r.platform||':'||r.chat_id=e.source_chat
                   LEFT JOIN identity_cache i
                        ON i.platform=substr(e.source_chat,1,instr(e.source_chat,':')-1)
                        AND i.object_id=substr(e.source_chat,instr(e.source_chat,':')+1)
                        AND i.group_id='' AND i.kind=CASE COALESCE(NULLIF(e.source_chat_type,''),
                            r.chat_type, CASE WHEN e.audience LIKE 'group:%' THEN 'group'
                            WHEN e.audience='private' THEN 'private' ELSE 'unknown' END)
                            WHEN 'group' THEN 'group' WHEN 'private' THEN 'user' ELSE '' END
                   WHERE e.id IN (SELECT value FROM json_each(?)) AND e.compressed=0
                         AND e.person_id<>'self' AND e.summary<>''""",
                (json.dumps(event_ids),),
            ).fetchall()
            for r in rows:
                platform = r['source_chat'].partition(':')[0] if ':' in r['source_chat'] else ''
                chat_type = (r['source_chat_type'] or r['raw_chat_type']
                             or ('group' if r['audience'].startswith('group:')
                                 else 'private' if r['audience'] == 'private' else 'unknown'))
                entry = TimelineEntry(
                    'event', r['id'], platform, chat_type,
                    r['source_chat'].partition(':')[2], r['chat_name'],
                    r['person_id'], r['speaker'], r['summary'], r['ts'], r['audience'],
                    r['sensitivity'], r['source_raw_id'], bool(r['blocked']))
                entries[('event', r['id'])] = (entry, float(r['salience']))
    phrase = normalize(_FILLER.sub(' ', query)).strip()
    mentioned_set = set(mentioned)
    # 词覆盖率：命中查询 token 数 / 查询 token 总数。bm25 有长度惩罚，
    # 真相关的长文（广告/公告里词多）会被短灌水压下去；覆盖分按「查询
    # 话题被这条覆盖了多少」救长文，与长度无关。
    # 覆盖分与 MATCH 用同一套查询 token（含停用 bigram 过滤），
    # 否则停用词会稀释覆盖率、让碎片命中也算「覆盖」。
    query_tokens = _fts.query_tokens(expand_query(query))
    scored = []
    for (kind, ref_id), (entry, salience) in entries.items():
        if entry.ts > now or (since is not None and entry.ts < since):
            continue
        if person_id and entry.person_id != person_id:
            continue
        if exclude_chat and entry.platform == exclude_chat.platform \
                and entry.chat_id == str(exclude_chat.chat_id) \
                and entry.chat_type in (exclude_chat.chat_type, 'unknown'):
            continue
        if _placeholder_only(entry.text):
            continue
        age_days = max(0.0, (now - entry.ts) / 86400)
        # bm25 对数压缩代替旧的 5 分封顶：封顶让强相关之间没区分度，
        # 对数在旧封顶处仍约 5 分、更强继续涨但涨幅递减。
        score = 5.0 * math.log1p(max(0.0, -bm25[(kind, ref_id)] * 10)) / math.log1p(5.0)
        if query_tokens:
            body = normalize(entry.text)
            covered = sum(1 for token in query_tokens if token in body)
            score += 4.0 * covered / len(query_tokens)
        score += 1.5 * math.exp(-age_days / 14) + salience
        if entry.person_id in mentioned_set:
            score += 8
        if len(phrase) >= 2 and phrase in normalize(entry.text):
            score += 3
        scored.append((score, entry.ts, entry.id, entry))
    scored.sort(key=lambda item: (item[0], item[1], item[2]), reverse=True)
    return [entry for _, _, _, entry in scored]


async def search_timeline(store: MemoryStore, query: str, *, exclude_chat: MessageEvent | None = None,
                          exclude_texts: Iterable[str] = (), exclude_raw_ids: Iterable[int | None] = (),
                          raw_only: bool = False, mentioned: Iterable[str] = (),
                          person_id: str | None = None, since: float | None = None,
                          limit: int = 8, allow: AllowBatch | None = None,
                          now: float | None = None) -> list[TimelineEntry]:
    """跨全时间线查人名和话题。不给话题的主动 recall 按时间列出，不截为近 24h。

    FTS 模式（store.fts_mode）：off 走旧 instr 路径；shadow 旧路径出结果、
    FTS 只跑候选记对比日志；on 走 FTS 候选（回填未完成/无候选/单字查询
    回退旧路径）。隐私审查、去重、预算三路一致。
    """
    mentioned = tuple(mentioned)
    mode = getattr(store, 'fts_mode', 'off')
    # 查询清洗：剥视觉描述段与占位符后没有实质词（纯灌水/表情轮次），
    # 整段不查、不硬凑摘录。被 @/回复的人走 mentioned 独立加权，
    # 灌水加 @人仍按人查；无话题主动 recall（query 为空）口径不变。
    cleaned = _clean_query(query)
    if query.strip() and not _substantive(cleaned) and not mentioned and not person_id:
        if mode == 'shadow':
            logger.info("fts shadow skipped: reason=no_substantive_query")
        return []
    omitted = {_text_key(text) for text in exclude_texts}
    visible_ids = set(exclude_raw_ids)
    if exclude_chat:
        omitted.update(_text_key(t) for t in (exclude_chat.text, *query.splitlines()))
    query = cleaned
    terms = _query_terms(query)
    if limit <= 0 or (not terms and not mentioned and (raw_only or query.strip())):
        return []
    now = time.time() if now is None else now
    if mode == 'on' and store.fts_ready:
        started = time.perf_counter()
        fallback_reason = 'empty'
        try:
            pool = _fts_entries(store, query, exclude_chat=exclude_chat, raw_only=raw_only,
                                mentioned=mentioned, person_id=person_id, since=since, now=now)
        except Exception as exc:  # noqa: BLE001 - 索引异常不能带死召回
            logger.warning("FTS 召回异常，回退旧路径：%s", exc)
            pool = []
            fallback_reason = 'error'
        if pool:
            hits = await _filter_hits(pool, omitted=omitted, visible_ids=visible_ids,
                                      allow=allow, limit=limit)
            if hits:
                store.last_search_path = 'fts'
                logger.debug("fts recall hits=%d pool=%d ms=%.1f",
                             len(hits), len(pool), (time.perf_counter() - started) * 1000)
                return hits
            fallback_reason = 'filtered'
        # 空命中/全被过滤/异常都回退旧路（2026-12-26 第二轮：FTS 空命中
        # 10.2%，纯替换会让一成轮次零摘录）；记一行可统计回退率。
        logger.info("fts recall fallback=legacy reason=%s", fallback_reason)
    started = time.perf_counter()
    store.last_search_path = 'shadow' if mode == 'shadow' else 'legacy'
    result = await _search_legacy(
        store, query, exclude_chat=exclude_chat, omitted=omitted, visible_ids=visible_ids,
        raw_only=raw_only, mentioned=mentioned, person_id=person_id, since=since,
        limit=limit, allow=allow, now=now)
    if mode == 'shadow' and store.fts_available and query.strip():
        # 影子对比只比候选 id，不重复跑隐私审查（审查有记裁定等副作用）
        try:
            fts_started = time.perf_counter()
            pool = _fts_entries(store, query, exclude_chat=exclude_chat, raw_only=raw_only,
                                mentioned=mentioned, person_id=person_id, since=since, now=now)
            fts_ids = [f'{e.kind}:{e.id}' for e in pool
                       if not (e.kind == 'raw' and e.id in visible_ids)
                       and _text_key(e.text) not in omitted][:limit]
            legacy_ids = [f'{e.kind}:{e.id}' for e in result]
            # fallback=1 表示正式开启时这轮会因 FTS 空命中回退旧路，
            # 影子期就能统计回退率；追加字段不破坏旧解析口径。
            logger.info(
                "fts shadow: legacy=%s fts=%s overlap=%d legacy_ms=%.1f fts_ms=%.1f ready=%s fallback=%d",
                legacy_ids, fts_ids, len(set(legacy_ids) & set(fts_ids)),
                (fts_started - started) * 1000,
                (time.perf_counter() - fts_started) * 1000, store.fts_ready,
                1 if not fts_ids and legacy_ids else 0)
        except Exception as exc:  # noqa: BLE001 - 影子对比不能影响回复
            logger.warning("FTS 影子对比异常：%s", exc)
    return result


# 敏感度比较：sealed 最高
_SENSITIVITY_RANK = {"normal": 0, "high": 1, "sealed": 2}


@dataclass
class CompressResult:
    digests: int = 0
    compressed_children: int = 0
    pruned: int = 0
    digest_ids: list[int] = field(default_factory=list)
    error: str | None = None


class TimelineCompressor:
    """时间线压缩作业。``run`` 异常只记录，绝不抛出。"""

    def __init__(self, store: MemoryStore, config):
        self.store = store
        self.config = config

    def run(self, now: float | None = None) -> CompressResult:
        now = time.time() if now is None else now
        result = CompressResult()
        try:
            result.digests, result.compressed_children, result.digest_ids = self._compress_weeks(now)
        except Exception as exc:  # noqa: BLE001 - 压缩失败不影响其他工作
            logger.warning("时间线周压缩失败：%s", exc)
            result.error = str(exc)
        try:
            cutoff = now - float(getattr(self.config, "timeline_prune_after_days", 90.0)) * 86400
            result.pruned = self.store.prune_events(
                cutoff, keep_salience=float(getattr(self.config, "timeline_prune_keep_salience", 0.7))
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("时间线老事件裁剪失败：%s", exc)
            result.error = result.error or str(exc)
        return result

    # ------------------------------------------------------------------

    def _compress_weeks(self, now: float) -> tuple[int, int, list[int]]:
        cutoff = now - float(getattr(self.config, "timeline_compress_after_days", 7.0)) * 86400
        candidates = [
            event
            for event in self.store.list_events(until=cutoff, include_compressed=False, newest_first=False)
            # 机主事件保留原 id 和逐条来源，不能用 digest 的新键绕过 deny 或事后封存。
            if event.kind in ('event', 'inbound') and event.audience != OWNER_AUDIENCE
        ]
        groups: dict[tuple[str, tuple[int, int], str, str, str], list[Event]] = {}
        for event in candidates:
            # 不同来源不能压成空受众的梗概，否则会把私聊或机主专属事实洗白。
            key = (event.person_id, week_key(event.ts), event.audience, event.source_chat, event.source_chat_type)
            groups.setdefault(key, []).append(event)

        digests = 0
        children = 0
        digest_ids: list[int] = []
        for (person_id, _week, _audience, _source, _type), events in sorted(groups.items(), key=lambda item: (item[0][0], min(e.ts for e in item[1]))):
            if not events:
                continue
            child_ids = [int(event.id) for event in events if event.id is not None]
            digest = self._make_digest(person_id, events, now)
            if digest.id is not None:
                digest_ids.append(digest.id)
                digests += 1
            children += self.store.mark_events_compressed(child_ids)
        return digests, children, digest_ids

    def _make_digest(self, person_id: str, events: list[Event], now: float) -> Event:
        first, last = min(e.ts for e in events), max(e.ts for e in events)
        period = f"{day_label(first)}~{day_label(last)}" if day_label(first) != day_label(last) else day_label(first)
        body = "；".join(event.summary for event in events)
        summary = f"{period}：{body}"
        if len(summary) > 500:
            summary = summary[:499] + "…"
        chats = {event.source_chat for event in events}
        audiences = {event.audience for event in events}
        sensitivity = max(
            (event.sensitivity for event in events),
            key=lambda value: _SENSITIVITY_RANK.get(value, 0),
        )
        return self.store.add_event(
            person_id,
            summary,
            ts=last,
            source_chat=chats.pop() if len(chats) == 1 else "",
            source_chat_type=events[0].source_chat_type,
            audience=audiences.pop() if len(audiences) == 1 else "",
            sensitivity=sensitivity,
            salience=max(event.salience for event in events),
            kind="digest",
            now=now,
        )


def week_key(ts: float) -> tuple[int, int]:
    """自然周键（ISO 年, ISO 周）；失败时退化为按 7 天分桶。"""
    try:
        iso = datetime.fromtimestamp(ts).isocalendar()
        return int(iso[0]), int(iso[1])
    except (OverflowError, OSError, ValueError):
        return 0, int(ts // (7 * 86400))


def day_label(ts: float) -> str:
    try:
        return datetime.fromtimestamp(ts).strftime("%m-%d")
    except (OverflowError, OSError, ValueError):
        return "?"
