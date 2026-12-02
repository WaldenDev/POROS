RESPONSE_ISSUES = {
    "envelope_json": "接口响应主体不是有效 JSON",
    "envelope_shape": "接口响应缺少有效的消息结构",
    "empty_content": "模型返回的消息内容为空",
    "content_type": "模型返回了不支持的消息内容类型",
    "content_json": "模型消息不是有效 JSON",
    "result_shape": "模型 JSON 结果不是对象",
}


class LLMProviderError(RuntimeError):
    """A completion could not be obtained or decoded."""

    def __init__(self, message, *, code="configuration", status=None, retryable=False, retry_after=None,
                 response_issue=None):
        super().__init__(message)
        self.code = code
        self.status = status
        self.retryable = retryable
        self.retry_after = retry_after
        self.attempts = 1
        self.response_issue = response_issue if response_issue in RESPONSE_ISSUES else None

    def diagnostic(self):
        return {"code": self.code, "http_status": self.status,
                "retryable": self.retryable, "attempts": self.attempts,
                **({"response_issue": self.response_issue} if self.response_issue else {})}

    def user_message(self):
        reasons = {
            "configuration": "模型配置不完整或不正确", "authentication": "模型 API 认证失败，请检查密钥",
            "permission": "模型访问被拒绝，请检查权限", "not_found": "模型地址或模型名称不存在",
            "bad_request": "模型不接受当前请求，请检查模型与 JSON 模式配置",
            "rate_limit": "模型服务限流或额度受限", "upstream": "模型服务暂时异常",
            "timeout": "模型响应超时", "network": "模型连接中断或网络不可用",
            "tls": "模型连接的证书校验失败，请检查接口地址和证书",
            "invalid_response": "模型返回了无法解析的响应", "incomplete_response": "模型输出被截断",
            "blocked": "模型拒绝返回本次内容", "cancelled": "模型请求已停止",
        }
        reason = reasons.get(self.code, "模型调用失败")
        if self.code == "invalid_response" and self.response_issue:
            reason = RESPONSE_ISSUES[self.response_issue]
        attempts = f"（已尝试 {self.attempts} 次）" if self.attempts > 1 else ""
        return f"{reason}{attempts}；已有图谱和材料已保留。"
