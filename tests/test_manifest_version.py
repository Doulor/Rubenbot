"""插件 min_core_version 比较：预发布版核心不该被自己的插件拒掉。"""

from rubenbot.plugins.manifest import version_key, version_less


def test_prerelease_core_satisfies_release_minimum() -> None:
    # 0.1.0b1 曾被算成 (0, 1) < (0, 1, 0)，要求 >= 0.1.0 的插件全被拒
    assert version_key("0.1.0b1") == (0, 1, 0)
    assert not version_less("0.1.0b1", "0.1.0")
    assert not version_less("0.1.0-beta.1", "0.1.0")


def test_plain_ordering_still_works() -> None:
    assert version_less("0.1.0", "0.1.1")
    assert version_less("0.9.9", "1.0.0")
    assert not version_less("1.0.0", "0.9.9")
    assert not version_less("0.1.0", "0.1.0")
