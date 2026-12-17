from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from iphone_backup.notifications import (
    EmailNotifier,
    Notification,
    NotificationDispatcher,
    NtfyNotifier,
    SecretToolTokenProvider,
    NotificationError,
)


def test_email_notifier_uses_sendmail_input_not_password_arguments(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured = {}

    def fake_run(command, **kwargs):
        captured["command"] = command
        captured["input"] = kwargs["input"]
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr("iphone_backup.notifications.subprocess.run", fake_run)
    notifier = EmailNotifier("/usr/bin/msmtp", "backup@example.test", "owner@example.test")
    notifier.send(Notification("Storage warning", "SSD space is low", 5))
    assert captured["command"] == ["/usr/bin/msmtp", "-t", "-oi"]
    assert "Subject: Storage warning" in captured["input"]
    assert "SSD space is low" in captured["input"]


def test_ntfy_notifier_uses_https_bearer_auth_and_priority(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured = {}

    class Response:
        status = 200
        def __enter__(self):
            return self
        def __exit__(self, *args):
            return False

    def fake_urlopen(request, timeout):
        captured["url"] = request.full_url
        captured["authorization"] = request.get_header("Authorization")
        captured["priority"] = request.get_header("Priority")
        captured["body"] = request.data
        captured["timeout"] = timeout
        return Response()

    class Opener:
        def open(self, request, timeout):
            return fake_urlopen(request, timeout)

    monkeypatch.setattr(
        "iphone_backup.notifications.urllib.request.build_opener",
        lambda handler: Opener(),
    )
    notifier = NtfyNotifier(
        "https://ntfy.example.test",
        "iphone-backup-topic",
        lambda: "private-token",
    )
    notifier.send(Notification("Backup alert", "Check the SSD", 5))
    assert captured["url"] == "https://ntfy.example.test/iphone-backup-topic"
    assert captured["authorization"] == "Bearer private-token"
    assert captured["priority"] == "5"
    assert captured["body"] == b"Check the SSD"


def test_ntfy_rejects_non_https_server() -> None:
    with pytest.raises(ValueError, match="HTTPS"):
        NtfyNotifier("http://ntfy.example.test", "topic", lambda: "token")


def test_dispatcher_attempts_both_channels_independently() -> None:
    class Channel:
        def __init__(self, failure=False):
            self.failure = failure
            self.called = False
        def send(self, notification):
            self.called = True
            if self.failure:
                raise RuntimeError("channel failure")

    email = Channel(failure=True)
    iphone = Channel()
    results = NotificationDispatcher(email=email, iphone=iphone).send(
        Notification("Test", "Message")
    )
    assert email.called and iphone.called
    assert [item.delivered for item in results] == [False, True]


def test_dispatcher_reports_unconfigured_channels() -> None:
    results = NotificationDispatcher(email=None, iphone=None).send(
        Notification("Test", "Message")
    )
    assert all(not item.delivered for item in results)



def test_ntfy_redirect_handler_refuses_cross_origin_redirects() -> None:
    from iphone_backup.notifications import _NoRedirect

    handler = _NoRedirect()
    redirected = handler.redirect_request(
        None, None, 307, "Temporary Redirect", {}, "https://attacker.example.test/collect"
    )
    assert redirected is None


def test_ntfy_uses_redirect_blocking_opener(monkeypatch: pytest.MonkeyPatch) -> None:
    captured = {}

    class Response:
        status = 200
        def __enter__(self):
            return self
        def __exit__(self, *args):
            return False

    class Opener:
        def open(self, request, timeout):
            captured["url"] = request.full_url
            return Response()

    def build_opener(handler):
        captured["handler"] = handler
        return Opener()

    monkeypatch.setattr("iphone_backup.notifications.urllib.request.build_opener", build_opener)
    notifier = NtfyNotifier("https://ntfy.example.test", "topic", lambda: "secret")
    notifier.send(Notification("Test", "Body"))
    assert captured["url"] == "https://ntfy.example.test/topic"
    assert captured["handler"].redirect_request(None, None, 302, "Found", {}, "https://evil.test") is None


def test_secret_tool_token_provider_rejects_line_breaks(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "iphone_backup.notifications.subprocess.run",
        lambda *args, **kwargs: SimpleNamespace(stdout="token\\nforged"),
    )
    provider = SecretToolTokenProvider("notifications", "token")
    with pytest.raises(NotificationError, match="line breaks"):
        provider()
