"""Custom exception types for task control and user intervention."""

from __future__ import annotations


class TaskCancelledError(Exception):
    """Raised when the user stops the running automation task."""


class InterventionRequiredError(Exception):
    """Base error indicating the task must pause and wait for user action."""

    def __init__(self, reason: str, message: str) -> None:
        super().__init__(message)
        self.reason = reason
        self.message = message


class LoginRequiredError(InterventionRequiredError):
    """Raised when the browser session is not logged into Microsoft/Bing."""

    def __init__(self, message: str = "检测到必应/微软账号未登录或登录已失效，请在打开的 Edge 窗口完成登录后点击继续。") -> None:
        super().__init__("login_required", message)


class HumanVerificationRequiredError(InterventionRequiredError):
    """Raised when Bing/Microsoft presents a CAPTCHA or unusual-activity challenge."""

    def __init__(self, message: str = "检测到人机验证或账号安全提示，请在浏览器中手动处理完成后再点击继续。") -> None:
        super().__init__("human_verification", message)


class OAuthRequiredError(InterventionRequiredError):
    """Raised when Mobile Rewards OAuth token is missing or expired."""

    def __init__(self, message: str = "移动端签到/阅读尚未授权或授权已过期，请点击“授权移动端 OAuth”完成登录。") -> None:
        super().__init__("oauth_required", message)


class ProxyConnectionError(RuntimeError):
    """Raised when an account's dedicated proxy is invalid, unreachable, or fails auth (fail-closed)."""

