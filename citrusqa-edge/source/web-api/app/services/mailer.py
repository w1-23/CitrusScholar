"""Verification-code delivery through SMTP.

The product can run without mail (registration mode ``open`` or ``invite``).
When registration mode is ``email`` this module is the only sender and a missing
SMTP configuration fails loudly instead of silently letting accounts through.
"""

from __future__ import annotations

import smtplib
import ssl
from email.message import EmailMessage

from ..config import Settings
from ..errors import ApiError


def send_code(settings: Settings, email: str, code: str) -> None:
    smtp = settings.smtp
    if not smtp.configured:
        raise ApiError(
            "email_unconfigured",
            "邮箱验证服务尚未配置，请联系管理员",
            503,
            {"hint": "请配置 CITRUSWEB_SMTP_* 或改用邀请码/开放注册"},
        )
    message = EmailMessage()
    message["Subject"] = f"{settings.app_name} 验证码"
    message["From"] = smtp.sender
    message["To"] = email
    message.set_content(
        "\n".join(
            [
                f"你的 {settings.app_name} 验证码是：{code}",
                "",
                "10 分钟内有效，请勿转发给他人。",
                "如果这不是你本人的操作，忽略本邮件即可。",
            ]
        )
    )
    timeout = 15
    try:
        if smtp.use_tls and smtp.port == 465:
            with smtplib.SMTP_SSL(smtp.host, smtp.port, timeout=timeout, context=ssl.create_default_context()) as client:
                if smtp.username:
                    client.login(smtp.username, smtp.password)
                client.send_message(message)
        else:
            with smtplib.SMTP(smtp.host, smtp.port, timeout=timeout) as client:
                client.ehlo()
                if smtp.use_tls:
                    client.starttls(context=ssl.create_default_context())
                    client.ehlo()
                if smtp.username:
                    client.login(smtp.username, smtp.password)
                client.send_message(message)
    except (smtplib.SMTPException, OSError) as exc:
        raise ApiError("email_failed", "验证码发送失败，请稍后再试", 502, {"reason": str(exc)[:120]})
