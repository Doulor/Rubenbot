"""表情包是语气不是图片：框架提示词常驻说明 + 附注标签区分。"""
from rubenbot.persona import STICKER_TONE_GUIDANCE, Persona


def test_guidance_in_every_stage():
    persona = Persona(name="Ruben", text="我是 Ruben。")
    for stage in ("planner", "generator", "single"):
        assert STICKER_TONE_GUIDANCE in persona.system_prompt(stage=stage)


def test_guidance_keeps_content_but_centers_emotion():
    assert "情绪" in STICKER_TONE_GUIDANCE
    assert "画面说明" in STICKER_TONE_GUIDANCE  # 内容保留，只是作语气参考
