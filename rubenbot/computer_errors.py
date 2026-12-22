"""电脑工具失败的结构化类别：可恢复的喂回模型换路，不可恢复的立即终止。

分类在抛出点就定死，不靠错误字符串猜：
- ``recoverable``：抓取超时/HTTP 错误、文件不存在、命令退出码非零、参数写错
  这类换个来源、换个方法、改个参数就可能走通的失败。工具循环把错误回给
  模型继续，不整轮终止。
- ``fatal``：权限/安全拒绝（访客越界、SSRF 拦截、非机主读日志）、功能
  关闭、平台不支持附件、身份无效。重试只会重复撞墙或绕过护栏，立即终止。
"""

from __future__ import annotations

RECOVERABLE = "recoverable"
FATAL = "fatal"


class ToolFailure(ValueError):
    """带失败类别的工具错误；默认可恢复，护栏类拒绝显式标 fatal。"""

    def __init__(self, message: str, *, kind: str = RECOVERABLE):
        super().__init__(message)
        self.kind = kind if kind in (RECOVERABLE, FATAL) else RECOVERABLE


def fatal(message: str) -> ToolFailure:
    return ToolFailure(message, kind=FATAL)
