"""
PII Leak — Log Sanitizer 測試
驗證 PIISanitizer 正確過濾敏感欄位，防止 log 洩漏會議內容
"""

import logging
import re
import pytest


# ── PIISanitizer（從 core 模組複製過來的測試用版本）─────────
class PIISanitizer(logging.Filter):
    SENSITIVE_PATTERNS = [
        (r'"(text|content|question|answer|passphrase|password|transcript)"\s*:\s*"[^"]*"',
         lambda m: f'"{m.group(1)}": "[REDACTED]"'),
        (r'Bearer\s+[A-Za-z0-9\-._~+/]+=*',
         lambda m: 'Bearer [REDACTED]'),
        (r'PRAGMA key\s*=\s*[\'"][^\'"]*[\'"]',
         lambda m: 'PRAGMA key = [REDACTED]'),
    ]

    def filter(self, record):
        msg = str(record.msg)
        for pattern, replacement in self.SENSITIVE_PATTERNS:
            msg = re.sub(pattern, replacement, msg)
        record.msg = msg
        return True


@pytest.fixture
def sanitized_logger():
    """建立帶 PIISanitizer 的 logger"""
    logger = logging.getLogger("test_pii")
    logger.handlers.clear()
    logger.setLevel(logging.DEBUG)

    # 用 StringHandler 捕捉 log 輸出
    handler = logging.StreamHandler()
    handler.addFilter(PIISanitizer())
    logger.addHandler(handler)

    # 用 list 收集實際輸出
    captured = []
    original_emit = handler.emit

    def capture_emit(record):
        captured.append(handler.format(record))
        original_emit(record)

    handler.emit = capture_emit
    logger.captured = captured
    return logger


class TestPIISanitizer:
    """PIISanitizer 過濾測試"""

    def test_redacts_transcript_content(self, sanitized_logger):
        """轉錄文字不應出現在 log 中"""
        sanitized_logger.info(
            '{"text": "這是機密會議內容不應洩漏", "meeting_id": "abc123"}'
        )
        output = sanitized_logger.captured[-1]
        assert "機密會議內容" not in output
        assert "[REDACTED]" in output
        assert "abc123" in output  # 非敏感欄位應保留

    def test_redacts_question_content(self, sanitized_logger):
        """RAG 問題不應出現在 log 中"""
        sanitized_logger.info(
            '{"question": "誰提到了預算分配？", "session_id": "sess_001"}'
        )
        output = sanitized_logger.captured[-1]
        assert "預算分配" not in output
        assert "[REDACTED]" in output

    def test_redacts_answer_content(self, sanitized_logger):
        """RAG 回答不應出現在 log 中"""
        sanitized_logger.info(
            '{"answer": "王大明在14:23提到預算200萬", "sources": []}'
        )
        output = sanitized_logger.captured[-1]
        assert "王大明" not in output
        assert "200萬" not in output

    def test_redacts_passphrase(self, sanitized_logger):
        """密碼不應出現在 log 中"""
        sanitized_logger.warning(
            '{"passphrase": "super_secret_key_123"}'
        )
        output = sanitized_logger.captured[-1]
        assert "super_secret_key_123" not in output

    def test_redacts_bearer_token(self, sanitized_logger):
        """Bearer token 不應出現在 log 中"""
        sanitized_logger.info(
            'Authorization: Bearer eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.abc.def'
        )
        output = sanitized_logger.captured[-1]
        assert "eyJhbGciOiJIUzI1Ni" not in output
        assert "Bearer [REDACTED]" in output

    def test_redacts_pragma_key(self, sanitized_logger):
        """PRAGMA key 不應出現在 log 中"""
        sanitized_logger.info("Executing: PRAGMA key = 'my_database_password'")
        output = sanitized_logger.captured[-1]
        assert "my_database_password" not in output
        assert "PRAGMA key = [REDACTED]" in output

    def test_preserves_non_sensitive_fields(self, sanitized_logger):
        """非敏感欄位應完整保留"""
        sanitized_logger.info(
            '{"meeting_id": "abc123", "status": "recording", "duration": 300}'
        )
        output = sanitized_logger.captured[-1]
        assert "abc123" in output
        assert "recording" in output
        assert "300" in output

    def test_handles_multiline_content(self, sanitized_logger):
        """多行內容中的敏感欄位也要過濾"""
        sanitized_logger.info(
            'Request body: {"content": "第一行\\n第二行\\n第三行", "user": "admin"}'
        )
        output = sanitized_logger.captured[-1]
        assert "第一行" not in output
        assert "admin" in output

    def test_password_field(self, sanitized_logger):
        """password 欄位過濾"""
        sanitized_logger.info(
            'Login attempt: {"password": "hunter2", "username": "user1"}'  # pragma: allowlist secret（測試用假密碼）
        )
        output = sanitized_logger.captured[-1]
        assert "hunter2" not in output
        assert "user1" in output


class TestRequestSanitizer:
    """Request body sanitizer 測試"""

    SENSITIVE_FIELDS = {"text", "content", "question", "answer", "passphrase"}

    @staticmethod
    def sanitize_for_log(body: dict) -> dict:
        sanitized = {}
        for key, value in body.items():
            if key in TestRequestSanitizer.SENSITIVE_FIELDS:
                sanitized[key] = f"[REDACTED, {len(str(value))} chars]"
            else:
                sanitized[key] = value
        return sanitized

    def test_sanitizes_request_body(self):
        """Request body 中的敏感欄位應被遮蔽"""
        body = {
            "question": "誰提到了預算？",
            "session_id": "sess_001",
            "scope": "current_meeting"
        }
        safe = self.sanitize_for_log(body)
        assert "誰提到了預算" not in str(safe)
        assert "REDACTED" in safe["question"]
        assert safe["session_id"] == "sess_001"
        assert safe["scope"] == "current_meeting"

    def test_preserves_non_sensitive_completely(self):
        """不含敏感欄位的 body 應原樣返回"""
        body = {"meeting_id": "abc", "status": "recording"}
        safe = self.sanitize_for_log(body)
        assert safe == body

    def test_shows_length_hint(self):
        """遮蔽後應顯示原始長度（debug 有用但不洩漏內容）"""
        body = {"content": "這是一段50個字元的測試內容"}
        safe = self.sanitize_for_log(body)
        assert "chars" in safe["content"]
