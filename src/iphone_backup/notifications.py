"""Email and iPhone push delivery with independent channel outcomes."""
from __future__ import annotations

import subprocess
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from email.message import EmailMessage
from typing import Callable


class NotificationError(RuntimeError):
    """A notification channel failed to deliver."""


@dataclass(frozen=True)
class Notification:
    title: str
    body: str
    priority: int = 3

    def __post_init__(self) -> None:
        if not self.title.strip() or not self.body.strip():
            raise ValueError("notification title and body are required")
        if self.priority < 1 or self.priority > 5:
            raise ValueError("notification priority must be between 1 and 5")


@dataclass(frozen=True)
class ChannelResult:
    channel: str
    delivered: bool
    error: str | None = None


class EmailNotifier:
    """Deliver through a local sendmail-compatible command such as msmtp."""

    def __init__(self, executable: str, sender: str, recipient: str, timeout_seconds: int = 30):
        self.executable = executable
        self.sender = sender
        self.recipient = recipient
        self.timeout_seconds = timeout_seconds

    def send(self, notification: Notification) -> None:
        message = EmailMessage()
        message["From"] = self.sender
        message["To"] = self.recipient
        message["Subject"] = notification.title
        message.set_content(notification.body)
        try:
            subprocess.run(
                [self.executable, "-t", "-oi"],
                input=message.as_string(),
                text=True,
                check=True,
                capture_output=True,
                timeout=self.timeout_seconds,
            )
        except subprocess.TimeoutExpired as exc:
            raise NotificationError("email delivery timed out") from exc
        except subprocess.CalledProcessError as exc:
            raise NotificationError(f"email delivery failed with exit status {exc.returncode}") from exc
        except OSError as exc:
            raise NotificationError(f"cannot start email delivery command: {exc}") from exc


class SecretToolTokenProvider:
    """Fetch a notification token from GNOME Secret Service on demand."""

    def __init__(self, service: str, key: str, secret_tool: str = "secret-tool"):
        self.service = service
        self.key = key
        self.secret_tool = secret_tool

    def __call__(self) -> str:
        try:
            result = subprocess.run(
                [self.secret_tool, "lookup", "service", self.service, "key", self.key],
                check=True,
                text=True,
                capture_output=True,
                timeout=15,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            raise NotificationError("notification token lookup failed") from exc
        token = result.stdout.rstrip("\r\n")
        if not token or "\r" in token or "\n" in token:
            raise NotificationError("notification token is empty or contains invalid line breaks")
        return token


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Never forward an authenticated notification request to a redirect target."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class NtfyNotifier:
    """Deliver an iPhone push notification through an authenticated ntfy topic."""

    def __init__(
        self,
        server_url: str,
        topic: str,
        token_provider: Callable[[], str],
        timeout_seconds: int = 15,
    ):
        parsed = urllib.parse.urlparse(server_url)
        if parsed.scheme != "https" or not parsed.netloc:
            raise ValueError("ntfy server URL must use HTTPS")
        if not topic or "/" in topic:
            raise ValueError("ntfy topic must be a single path component")
        self.url = server_url.rstrip("/") + "/" + urllib.parse.quote(topic, safe="")
        self.token_provider = token_provider
        self.timeout_seconds = timeout_seconds

    def send(self, notification: Notification) -> None:
        token = self.token_provider()
        request = urllib.request.Request(
            self.url,
            data=notification.body.encode("utf-8"),
            headers={
                "Authorization": f"Bearer {token}",
                "Title": notification.title,
                "Priority": str(notification.priority),
                "Content-Type": "text/plain; charset=utf-8",
            },
            method="POST",
        )
        try:
            opener = urllib.request.build_opener(_NoRedirect())
            with opener.open(request, timeout=self.timeout_seconds) as response:
                if response.status < 200 or response.status >= 300:
                    raise NotificationError(f"ntfy returned HTTP {response.status}")
        except urllib.error.HTTPError as exc:
            raise NotificationError(f"ntfy returned HTTP {exc.code}") from exc
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise NotificationError("ntfy delivery failed") from exc


class NotificationDispatcher:
    """Attempt each configured channel once and report outcomes independently."""

    def __init__(self, *, email: EmailNotifier | None, iphone: NtfyNotifier | None):
        self.email = email
        self.iphone = iphone

    def send(self, notification: Notification, *, channels: set[str] | None = None) -> list[ChannelResult]:
        results: list[ChannelResult] = []
        for name, channel in (("email", self.email), ("iphone", self.iphone)):
            if channels is not None and name not in channels:
                continue
            if channel is None:
                results.append(ChannelResult(name, False, "channel is not configured"))
                continue
            try:
                channel.send(notification)
                results.append(ChannelResult(name, True))
            except Exception as exc:
                results.append(ChannelResult(name, False, str(exc)))
        return results
