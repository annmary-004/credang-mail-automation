import os
from email.message import Message

import aiosmtplib


def smtp_enabled() -> bool:
    username = os.getenv("SMTP_USER", "")
    password = os.getenv("SMTP_PASSWORD", "")
    mock = os.getenv("MOCK_SMTP", "false").lower() in ("true", "1", "yes")
    return bool(
        not mock and username and password
        and username not in {"your@gmail.com", "your_email@gmail.com"}
        and "your_email" not in username and "mock" not in password
        and not password.startswith("your-app-password")
    )


async def send_smtp(message: Message):
    await aiosmtplib.send(
        message,
        hostname=os.getenv("SMTP_HOST", "smtp.gmail.com"),
        port=int(os.getenv("SMTP_PORT", "587")),
        username=os.getenv("SMTP_USER", ""),
        password=os.getenv("SMTP_PASSWORD", ""),
        start_tls=True,
        timeout=10,
    )
