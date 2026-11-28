"""Error model: one exception type carries HTTP status, S3 code, hint and exit code."""

from __future__ import annotations

# Exit codes are part of the CLI contract; scripts branch on them.
EXIT_OK = 0
EXIT_ERROR = 1
EXIT_USAGE = 2
EXIT_NOT_FOUND = 3
EXIT_AUTH = 4
EXIT_PRECONDITION = 5
EXIT_NETWORK = 6
EXIT_PARTIAL = 7


AUTH_CODES = {
    "InvalidAccessKeyId", "SignatureDoesNotMatch", "AccessDenied",
    "RequestTimeTooSkewed", "InvalidToken", "ExpiredToken", "TokenRefreshRequired",
}
NOT_FOUND_CODES = {
    "NoSuchKey", "NoSuchBucket", "NoSuchUpload", "NoSuchCORSConfiguration",
    "NoSuchLifecycleConfiguration", "NotFound", "NoSuchTagSet",
}
PRECONDITION_CODES = {"PreconditionFailed", "InvalidRange", "ConditionalRequestConflict"}

HINTS = {
    "InvalidAccessKeyId": "Access Key 不存在或已删除：到 Dashboard → R2 → Manage R2 API Tokens 重建。",
    "SignatureDoesNotMatch": (
        "签名与实发请求不一致：检查 canonical URI/query 编码、签名头集合，"
        "以及 Secret Key 是否有多余空白。"
    ),
    "AccessDenied": "令牌没有该桶/该操作的权限：给令牌加 Object Read & Write 或换令牌。",
    "RequestTimeTooSkewed": "本机时钟偏差过大（>15 分钟）：校准系统时间后重试。",
    "MissingSecurityHeader": "缺少 x-amz-content-sha256：请求构造有 bug。",
    "InvalidRequest": (
        "请求不合规（常见：缺 x-amz-content-sha256、HEAD/GET/DELETE 带了 Content-Length）。"
    ),
    "NoSuchBucket": "桶不存在，或桶名写错（桶名只能小写字母/数字/连字符）。",
    "NoSuchKey": "对象不存在。",
    "NoSuchUpload": "分片上传会话不存在或已过期：用 `r2-cli mpu list` 查，或从头重传。",
    "NoSuchCORSConfiguration": "该桶没有 CORS 规则（正常状态，不是错误）。",
    "NoSuchLifecycleConfiguration": "该桶没有生命周期规则（正常状态，不是错误）。",
    "BucketNotEmpty": "桶非空：先清空对象，并 `r2-cli mpu abort --all` 清掉未完成的分片上传。",
    "PreconditionFailed": "条件请求不满足（If-None-Match/If-Match）：对象已存在或已被改写。",
    "InvalidRange": "Range 越界：用 `r2-cli stat` 看实际大小。",
    "MalformedXML": "XML body 格式错误：检查 cors/lifecycle/complete 的 XML。",
    "NotImplemented": "R2 的 S3 面未实现该操作：改用 Dashboard 或 Cloudflare REST API。",
    "EntityTooLarge": "对象超过 5 GiB：必须走分片上传。",
    "InvalidPart": "分片列表与服端不一致：用 ListParts 对账后重传缺失片。",
    "InvalidPartOrder": "分片序号必须严格递增。",
}


class AppError(Exception):
    """Base class for errors that map to an exit code."""

    exit_code = EXIT_ERROR

    def __init__(self, message: str, hint: str | None = None):
        super().__init__(message)
        self.message = message
        self.hint = hint

    def __str__(self) -> str:
        return self.message


class UsageError(AppError):
    exit_code = EXIT_USAGE


class ConfigError(AppError):
    exit_code = EXIT_USAGE


class VerificationError(AppError):
    exit_code = EXIT_PRECONDITION


class R2Error(AppError):
    """An error returned by the S3-compatible API (or a network failure)."""

    def __init__(
        self,
        message: str,
        *,
        status: int | None = None,
        code: str | None = None,
        request_id: str | None = None,
        hint: str | None = None,
        retryable: bool = False,
    ):
        super().__init__(message, hint)
        self.status = status
        self.code = code or ""
        self.request_id = request_id
        self.retryable = retryable

    @property
    def exit_code(self) -> int:
        if self.code in AUTH_CODES or self.status == 403:
            return EXIT_AUTH
        if self.code in NOT_FOUND_CODES or self.status == 404:
            return EXIT_NOT_FOUND
        if self.code in PRECONDITION_CODES or self.status == 412:
            return EXIT_PRECONDITION
        if self.status is None:
            return EXIT_NETWORK
        return EXIT_ERROR

    def hint_text(self) -> str | None:
        if self.hint:
            return self.hint
        if self.code in HINTS:
            return HINTS[self.code]
        # HEAD responses carry no error body, so an auth failure arrives as a bare
        # 403 with an empty code. Still give the user something actionable.
        if self.status == 403:
            return ("鉴权失败：检查 Access Key / Secret Key、令牌权限，以及本机时钟偏差"
                    "（>15 分钟会报 RequestTimeTooSkewed）。")
        if self.status == 404:
            return "对象或桶不存在。"
        if self.status == 412:
            return "条件请求不满足：目标已存在或已被改写。"
        if self.status and self.status >= 500:
            return "服务端错误：稍后重试；若持续失败可加 -v 查看请求细节。"
        return None

    def to_dict(self) -> dict:
        return {
            "code": self.code or None,
            "message": self.message,
            "http_status": self.status,
            "request_id": self.request_id,
            "hint": self.hint_text(),
        }

    def __str__(self) -> str:
        prefix = f"[{self.status} {self.code}] " if self.code else (
            f"[{self.status}] " if self.status else ""
        )
        return prefix + self.message


class PartialFailure(AppError):
    exit_code = EXIT_PARTIAL

    def __init__(self, message: str, failures: list):
        super().__init__(message)
        self.failures = failures
