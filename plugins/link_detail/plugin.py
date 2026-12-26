"""群内作品详情：确定性读取与回复，不调用模型；视频单独发，验 Referer 的直链由插件带头下载。"""

import asyncio
import base64
import logging
import shutil
import tempfile
import time
from pathlib import Path
from collections import OrderedDict
from functools import partial

import yaml

from rubenbot.adapters.base import Segment
from rubenbot.decision import BOT_SENDER_ID, is_reply_to_bot
from rubenbot.linkparse.fetch import FetchError
from rubenbot.plugins.config_schema import effective_values, normalize_schema, validate_values

from .douyin import DouyinSession, cookie_path_for
from .routing import NAMES, allowed, extractor, identify, links

logger = logging.getLogger(__name__)


class LinkDetail:
    def __init__(self, ctx):
        self.ctx = ctx
        self.schema = normalize_schema(ctx.plugin.manifest.config_schema)
        self.recent = OrderedDict()
        self.pending = {}
        self.slots = asyncio.Semaphore(6)
        self._transcode_slot = asyncio.Semaphore(1)
        try:
            self._douyin = DouyinSession(self.ctx.fetch, cookie_path_for(self.ctx.config))
        except Exception:
            self._douyin = None
        self.load()

    def configure(self, raw):
        values, errors = validate_values(self.schema, raw if isinstance(raw, dict) else {})
        if errors:
            logger.warning("链接详情忽略不合规配置项：%s", [e['field'] for e in errors])
        self.options = effective_values(self.schema, values)
        self.enabled = [k for k in NAMES if self.options[f"enable_{k}"]]
        self.recent.clear()

    def load(self):
        path = self.ctx.plugin.path / "config.yaml"
        self.configure(yaml.safe_load(path.read_text(encoding="utf-8")) if path.is_file() else {})

    async def _parse(self, key, link):
        """提取详情并取回封面字节；失败时返回回执文本与空详情。"""
        read = partial(self.ctx.fetch_public_page, allow_url=partial(allowed, key))
        if key == 'douyin' and self._douyin is not None:
            read = self._douyin.wrap_read(read)
        try:
            # X 依次试镜像、oEmbed、网页三路（镜像单次预算就是 10 秒），
            # 总时限要容得下逐级后备，否则前面的超时会把整次提取掐断。
            async with asyncio.timeout(30 if key == 'x' else 14):
                found = await extractor(key).extract(key, link.normalized, read)
            if found is not None:
                found.url = link.url
                text = found.render(NAMES[key])
                if text:
                    cover = None
                    if found.cover:
                        try:
                            image = await self.ctx.fetch_public_cover(found.cover)
                            cover = "base64://" + base64.b64encode(image).decode("ascii")
                        except FetchError:
                            text += "\n（封面抓不到）"
                    return text, cover, found
        except (FetchError, TimeoutError):
            pass
        except Exception as exc:
            # 不把网页内容、带签名的地址或外部异常正文贴进群或日志。
            logger.warning("%s 详情提取失败：%s", key, type(exc).__name__)
        return f"【{NAMES[key]}】抓不到这条链接的公开详情。\n{link.url}", None, None

    def _video_url(self, detail):
        """send_video 开着、且时长在上限内时才返回视频直链；否则不发视频。"""
        if not self.options.get('send_video'):
            return ''
        url = (detail.video or '').strip()
        if not url:
            return ''
        limit = int(self.options.get('send_video_max_minutes') or 0)
        if limit > 0:
            seconds = int(detail.duration_seconds or 0)
            if seconds <= 0 or seconds > limit * 60:
                return ''
        return url

    async def _send_forward(self, adapter, event, key, text, cover):
        """文字与封面包成一条合并转发；发不出返回 False。

        视频不进合并转发：QQ 会静默吞掉转发里的远程视频节点，接口还回成功，
        用户只看到文字和封面。视频改由 _send_video 单独发一条消息。
        """
        try:
            target = int(event.chat_id)
        except (TypeError, ValueError):
            return False
        call = getattr(adapter, 'call_action', None)
        if not callable(call):
            return False
        name = NAMES[key]
        uin = str(getattr(adapter, 'self_id', '') or '10000')
        nodes = [{'type': 'node', 'data': {'name': name, 'uin': uin, 'content': text}}]
        if cover:
            nodes.append({'type': 'node', 'data': {'name': name, 'uin': uin,
                          'content': [{'type': 'image', 'data': {'file': cover}}]}})
        try:
            await call('send_group_forward_msg', {'group_id': target, 'messages': nodes})
        except Exception as exc:
            logger.warning('%s 合并转发未送达：%s', key, type(exc).__name__)
            return False
        return True

    async def _send_video(self, adapter, event, key, detail):
        """视频单独发一条群消息；失败只记日志，不影响卡片已送达的判定。

        普通直链交给协议端下载；验 Referer 的直链（B 站 CDN 裸下载 403）
        协议端带不了头，改由插件带头下载后 base64 内联，超限走转码。
        """
        video = self._video_url(detail)
        if not video:
            return False
        try:
            target = int(event.chat_id)
        except (TypeError, ValueError):
            return False
        call = getattr(adapter, 'call_action', None)
        if not callable(call):
            return False
        limit_mb = int(self.options.get('send_video_max_mb') or 0)
        referer = (getattr(detail, 'video_referer', '') or '').strip()
        payload = video
        size = int(getattr(detail, 'video_size', 0) or 0)
        if limit_mb > 0 or referer:
            if not size:
                size = await self._video_size(video, referer)
            # 内联 base64 体积膨胀 4/3，SnowLuma body 上限约 100MB，
            # 与转码产物同一口径封顶 64MB，超了转码压下来再发。
            inline_cap_mb = min(limit_mb, 64) if limit_mb > 0 else 64
            if size and size > (inline_cap_mb if referer else limit_mb) * 1024 * 1024:
                payload = await self._transcode(video, detail, limit_mb or 64, key, size, referer)
                if not payload:
                    return False
            elif referer:
                payload = await self._download_video(video, referer, key, inline_cap_mb)
                if not payload:
                    return False
        try:
            await call('send_group_msg', {'group_id': target,
                                          'message': [{'type': 'video', 'data': {'file': payload}}]})
        except Exception as exc:
            logger.warning('%s 视频单独发送未送达：%s %s', key, type(exc).__name__, str(exc)[:200])
            return False
        return True

    async def _download_video(self, video, referer, key, cap_mb):
        """带 Referer 下载视频字节返回 base64 内联来源；失败返回空串只出卡片。"""
        try:
            resp = await self.ctx.fetch(
                video, headers={'Referer': referer, 'User-Agent': 'Mozilla/5.0'}, timeout=120)
        except Exception as exc:
            logger.warning('%s 视频下载失败：%s', key, type(exc).__name__)
            return ''
        body = resp.content or b''
        if resp.status_code != 200 or not body or len(body) > cap_mb * 1024 * 1024:
            logger.warning('%s 视频下载未送达：HTTP %s 体积 %.1fMB', key, resp.status_code,
                           len(body) / 1048576)
            return ''
        return 'base64://' + base64.b64encode(body).decode('ascii')

    @staticmethod
    def _transcode_bitrate_kbps(duration_seconds, limit_mb):
        """按时长算压到上限 92% 以内的视频码率（kbps），音频预留 128k。"""
        total = limit_mb * 1024 * 1024 * 0.92 * 8 / max(1, duration_seconds) / 1000
        return max(300, int(total) - 128)

    async def _transcode(self, video, detail, limit_mb, key, size=0, referer=''):
        """大视频下载转码压到上限以内，返回 base64:// 内联来源；失败返回空串。

        ffmpeg 直接读直链（走进程环境代理与 NO_PROXY），输出临时文件，
        读完即删。转码串行跑，避免几条大视频同时吃满 CPU。
        """
        if not self.options.get('transcode_large_video', True):
            logger.info('%s 视频超过上限 %dMB 且转码未开，只发卡片', key, limit_mb)
            return ''
        ffmpeg = shutil.which('ffmpeg')
        duration = int(detail.duration_seconds or 0)
        if not ffmpeg or duration <= 0 or not video.startswith(('http://', 'https://')):
            logger.info('%s 视频超过上限 %dMB 且无法转码（ffmpeg=%s 时长=%s），只发卡片',
                        key, limit_mb, bool(ffmpeg), duration)
            return ''
        # 转码产物走 base64:// 内联发送，体积膨胀 4/3，SnowLuma 的 HTTP
        # body 上限约 100MB，93MB 产物实测 413。目标封顶 64MB 留余量。
        kbps = self._transcode_bitrate_kbps(duration, min(limit_mb, 64))
        async with self._transcode_slot:
            started = time.monotonic()
            with tempfile.TemporaryDirectory(prefix='link-detail-') as tmp:
                out = Path(tmp) / 'video.mp4'
                # CDN 中途掐断时 ffmpeg 会把断流当正常 EOF、rc=0 产出残片，
                # 所以开 HTTP 重连，且转完必须验输出时长，残了重试一次。
                for attempt in (1, 2):
                    proc = await asyncio.create_subprocess_exec(
                        ffmpeg, '-nostdin', '-v', 'error', '-y',
                        '-reconnect', '1', '-reconnect_streamed', '1',
                        '-reconnect_delay_max', '5',
                        *(['-headers', f'Referer: {referer}\r\nUser-Agent: Mozilla/5.0\r\n']
                          if referer else []),
                        '-i', video,
                        '-vf', "scale='min(960,iw)':-2,fps=30",
                        '-c:v', 'libx264', '-preset', 'superfast',
                        '-b:v', f'{kbps}k', '-maxrate', f'{kbps}k', '-bufsize', f'{kbps * 2}k',
                        '-c:a', 'aac', '-b:a', '128k', '-movflags', '+faststart', str(out),
                        stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE)
                    try:
                        _, err = await asyncio.wait_for(proc.communicate(), timeout=900)
                    except TimeoutError:
                        proc.kill()
                        logger.warning('%s 视频转码超时，只发卡片', key)
                        return ''
                    if proc.returncode != 0 or not out.is_file() or out.stat().st_size == 0:
                        logger.warning('%s 视频转码失败 rc=%s：%s', key, proc.returncode,
                                       err.decode('utf-8', 'ignore')[-200:])
                        return ''
                    out_duration = await self._probe_duration(out)
                    if out_duration and out_duration < duration * 0.95:
                        logger.warning('%s 视频转码残片 输出%.0fs/原片%ds（第%d次）',
                                       key, out_duration, duration, attempt)
                        continue
                    out_size = out.stat().st_size
                    logger.info('%s 视频转码完成 %.0fMB→%.0fMB 码率 %dkbps 耗时 %.0fs',
                                key, size / 1048576, out_size / 1048576, kbps,
                                time.monotonic() - started)
                    return 'base64://' + base64.b64encode(out.read_bytes()).decode('ascii')
                logger.warning('%s 视频转码两次都是残片，只发卡片', key)
                return ''

    @staticmethod
    async def _probe_duration(path):
        """ffprobe 读输出时长（秒）；探不到返回 0（不拦截发送）。"""
        ffprobe = shutil.which('ffprobe')
        if not ffprobe:
            return 0
        try:
            proc = await asyncio.create_subprocess_exec(
                ffprobe, '-v', 'error', '-show_entries', 'format=duration',
                '-of', 'csv=p=0', str(path),
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
            out, _ = await asyncio.wait_for(proc.communicate(), timeout=30)
            return float(out.decode('ascii', 'ignore').strip() or 0)
        except Exception:
            return 0

    async def _video_size(self, video, referer=''):
        """HEAD 查直链体积；查不到返回 0（照常尝试发送）。"""
        headers = {'Referer': referer, 'User-Agent': 'Mozilla/5.0'} if referer else None
        try:
            resp = await self.ctx.fetch(video, method='HEAD', headers=headers, timeout=10)
            return int(resp.headers.get('content-length') or 0)
        except Exception:
            return 0

    async def deliver(self, adapter, event, key, link):
        token = (event.platform, event.chat_id, link.normalized)
        if self.recent.get(token, 0) > time.monotonic():
            return True
        if token in self.pending:
            return await asyncio.shield(self.pending[token])
        # 无排队容量时让通用层照常工作；不为不断涌入的新 URL 建无界等待队列。
        if len(self.pending) >= 32:
            return False
        done = self.pending[token] = asyncio.get_running_loop().create_future()
        sent = False
        detail = None
        forwarded = video_sent = False
        try:
            async with self.slots:
                text, cover, detail = await self._parse(key, link)
                if detail is not None and await self._send_forward(adapter, event, key, text, cover):
                    sent = forwarded = True
                else:
                    # 转发发不出（适配器不支持、群号非数字、调用失败）就退回引用回复，
                    # 别把已经解析到的详情丢了。
                    segments = []
                    if cover:
                        segments.append(Segment('image', {'file': cover}))
                    segments.append(Segment.text(text))
                    if event.platform_msg_id:
                        segments.insert(0, Segment.reply(event.platform_msg_id))
                    await adapter.send(event.chat_id, segments, chat_type=event.chat_type)
                    sent = True
                if detail is not None:
                    video_sent = await self._send_video(adapter, event, key, detail)
            if ttl := self.options['cooldown_seconds']:
                self.recent[token] = time.monotonic() + ttl
                self.recent.move_to_end(token)
                if len(self.recent) > 1024:
                    self.recent.popitem(last=False)
        except Exception as exc:
            logger.warning("%s 详情未送达：%s", key, type(exc).__name__)
        finally:
            # 一次解析一行结果日志：只记平台、标题前 30 字与各环节成败，
            # 不记带签名的完整 URL，也不记正文全文。
            title = " ".join(str(getattr(detail, 'title', '') or '').split())[:30]
            logger.info(
                "链接详情结果 平台=%s 详情=%s 标题=%s 视频=%s 时长秒=%s 转发送达=%s 视频发送=%s",
                key, detail is not None, title or '-', bool(getattr(detail, 'video', '')),
                int(getattr(detail, 'duration_seconds', 0) or 0), forwarded, video_sent)
            self.pending.pop(token)
            done.set_result(sent)
        return sent

    async def on_message(self, runtime, event):
        if not event.is_group or not all(self.ctx.allowed(p) for p in ('read_messages', 'send_messages', 'network')):
            return
        adapter = runtime.adapters.get(event.platform)
        if adapter is None or event.sender_id in (BOT_SENDER_ID, getattr(adapter, 'self_id', None)):
            return
        # 指向 bot 的消息（@ 或回复 bot）是在向 bot 提问，不是单纯分享作品：
        # 插件只做被动详情展开，不认领、不拦截，整条交给 core 的合批、裁定与
        # 链接理解。否则「@bot 总结这条链接」会被详情回执吞掉、进不了裁定。
        if event.mentions_bot or is_reply_to_bot(event):
            return
        seen = list(links(event.text))
        selected = {}
        for link in seen:
            if key := identify(link.normalized, self.enabled):
                selected.setdefault(link.normalized, (key, link))
                if len(selected) == self.options['max_links']:
                    break
        if not selected:
            return
        delivered = await asyncio.gather(*(self.deliver(adapter, event, k, link) for k, link in selected.values()))
        owned = {url for url, ok in zip(selected, delivered) if ok}
        if not owned:
            return
        if all(link.normalized in owned for link in seen):
            return False
        # 流水在分发插件前已按原文落库。混合消息仅遮掉本轮已回执链接，
        # 让其余网址按原顺序进入 core 的预取、合批和策划，不修改平台原始事件。
        parts, start = [], 0
        for link in seen:
            if link.normalized in owned:
                parts.extend((event.text[start:link.start], "〔已回复链接详情〕"))
                start = link.end
        event.text = "".join([*parts, event.text[start:]])


def register(ctx):
    plugin = LinkDetail(ctx)
    ctx.on_message(plugin.on_message)
    ctx.on_load(lambda context, manifest: plugin.load())
    ctx.on_config_change(lambda context, old, new: plugin.configure(new))
