"""WebUI 配置项 ⓘ 说明覆盖校验。

每个带 label 的 settingsField 都必须在 field_tips.js 里有一条具体说明，
新增配置项忘了写说明时这里会红，避免又出现「看不懂的选项」。
"""

from __future__ import annotations

import json
import re
from pathlib import Path

STATIC = Path(__file__).resolve().parent.parent / "rubenbot" / "web" / "static"


def _field_paths() -> list[str]:
    app = (STATIC / "app.js").read_text(encoding="utf-8")
    return re.findall(r'path:\s*"([^"]+)",\s*label:\s*"[^"]+"', app)


def _tips() -> dict[str, str]:
    text = (STATIC / "field_tips.js").read_text(encoding="utf-8")
    body = text[text.index("{") : text.rindex("}") + 1]
    # field_tips.js 是 JSON 兼容的对象字面量（键值都是双引号字符串）
    return json.loads(re.sub(r",\s*}", "}", body))


def test_every_settings_field_has_a_tip() -> None:
    paths = _field_paths()
    tips = _tips()
    assert paths, "app.js 里没提取到配置字段，提取规则可能失效了"
    assert len(paths) == len(set(paths)), "app.js 里有重复的配置字段 path"
    missing = [p for p in paths if p not in tips]
    extra = [p for p in tips if p not in set(paths)]
    assert not missing, f"这些配置项没有 ⓘ 说明：{missing}"
    assert not extra, f"field_tips.js 里有已不存在的配置项：{extra}"


def test_tips_are_specific_enough() -> None:
    for path, tip in _tips().items():
        assert len(tip) >= 30, f"{path} 的说明太短，看不出具体作用：{tip!r}"


def test_index_loads_tips_before_app() -> None:
    index = (STATIC / "index.html").read_text(encoding="utf-8")
    assert index.index('src="/static/field_tips.js') < index.index('src="/static/app.js')
