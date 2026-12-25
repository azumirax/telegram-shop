"""استعلام مستقل قالب وب، بدون شبکه و با ورودی ساختگی."""

import importlib.util
import json
import ssl
import subprocess
import sys
from pathlib import Path
from unittest.mock import Mock, patch

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "deploy" / "check_sms.py"
spec = importlib.util.spec_from_file_location("check_sms", SCRIPT)
assert spec is not None and spec.loader is not None
sms = importlib.util.module_from_spec(spec)
spec.loader.exec_module(sms)

SAMPLE = {
    "TemplateId": 92501,
    "Type": 1,
    "Status": 2,
    "Body": "کد تایید استارینو: #CODE#",
    "Parameters": [{"Name": "CODE"}],
    "WebSiteUrl": "https://starino.top/",
}


def response(data: object, status: int = 200) -> Mock:
    reply = Mock(status=status, length=None)
    reply.read.return_value = (
        data if isinstance(data, bytes) else json.dumps(data).encode()
    )
    return reply


@pytest.fixture
def https(monkeypatch: pytest.MonkeyPatch) -> Mock:
    terminal = Mock()
    terminal.isatty.return_value = True
    monkeypatch.setattr(
        sms,
        "sys",
        Mock(argv=["check_sms.py"], stdin=terminal, stdout=terminal, stderr=terminal),
    )
    monkeypatch.setattr(
        sms.getpass, "getpass", Mock(side_effect=["web-sample-test", "92501"])
    )
    connection = Mock()
    monkeypatch.setattr(sms.http.client, "HTTPSConnection", connection)
    return connection


def test_noninteractive_run_refuses_before_reading() -> None:
    run = subprocess.run(
        [sys.executable, "-I", "-S", "-B", str(SCRIPT)],
        input="web-sample-test\n92501\n",
        check=False,
        capture_output=True,
        text=True,
        timeout=3,
    )
    assert run.returncode == 2 and "پایانه" in run.stdout
    assert not run.stderr and "web-sample-test" not in run.stdout


def test_only_get_private_header_and_selected_template(
    https: Mock, capsys: pytest.CaptureFixture[str]
) -> None:
    first = response({"Status": 1, "Data": {"TotalCount": 2, "Items": [{"Id": 7}]}})
    second = response({"Status": 1, "Data": {"TotalCount": 2, "Items": [SAMPLE]}})
    client = https.return_value
    client.getresponse.side_effect = [first, second]
    assert sms.main() == 0
    assert https.call_count == client.close.call_count == client.request.call_count == 2
    for connection in https.call_args_list:
        assert connection.args == ("api.sms.ir",)
        assert connection.kwargs["timeout"] == 5
        context = connection.kwargs["context"]
        assert context.check_hostname and context.verify_mode == ssl.CERT_REQUIRED
    for page, call in enumerate(client.request.call_args_list, start=1):
        assert call.args == ("GET", f"/v1/templates?PageNumber={page}&PageSize=100")
        assert call.kwargs == {
            "headers": {
                "X-API-KEY": "web-sample-test",
                "Accept": "application/json",
                "Content-Type": "application/json",
            }
        }
    for item in (first, second):
        item.read.assert_called_once_with(1024 * 1024 + 1)
    report = capsys.readouterr()
    assert not report.err and "پیامکی ارسال نشد" in report.out
    assert "92501" not in report.out and "web-sample-test" not in report.out


@pytest.mark.parametrize(
    ("changes", "notice"),
    [
        ({"Status": 1}, "درخواست تکراری ثبت نکنید"),
        ({"Status": 3}, "رد شده"),
        ({"Status": True}, "مشخص نیست"),
        ({"Status": 2.0}, "مشخص نیست"),
        ({"Type": True}, "نوع قالب"),
        ({"Body": "کد تایید استارینو: #CODE# "}, "متن مصوب"),
        ({"Parameters": "code"}, "CODE"),
        ({"ParameterNames": ["CODE", "EXTRA"]}, "CODE"),
        ({"WebSiteUrl": "https://starino.top.example.invalid"}, "نشانی"),
        ({"TemplateId": 70}, "پیدا نشد"),
    ],
)
def test_reports_only_the_missing_precondition(
    https: Mock,
    capsys: pytest.CaptureFixture[str],
    changes: dict[str, object],
    notice: str,
) -> None:
    https.return_value.getresponse.return_value = response(
        {"status": 1, "data": [SAMPLE | changes]}
    )
    assert sms.main() == 1
    output = capsys.readouterr()
    assert not output.err and notice in output.out
    if "Status" in changes:
        assert "سرویس‌دهنده قالب را تأیید کرده" not in output.out
    assert all(
        word not in output.out
        for word in ("92501", "web-sample-test", "invalid", "EXTRA", "#CODE#")
    )


def test_no_text_or_site_is_not_an_approval(
    https: Mock, capsys: pytest.CaptureFixture[str]
) -> None:
    row = {k: v for k, v in SAMPLE.items() if k not in ("Body", "WebSiteUrl")}
    https.return_value.getresponse.return_value = response({"status": 1, "data": [row]})
    assert sms.main() == 1
    output = capsys.readouterr().out
    assert "متن دقیق" in output and "فیلد جداگانه" in output


def test_exact_body_supplies_code_if_no_parameter_list(https: Mock) -> None:
    row = {k: v for k, v in SAMPLE.items() if k != "Parameters"}
    https.return_value.getresponse.return_value = response({"status": 1, "data": [row]})
    assert sms.main() == 0


@pytest.mark.parametrize(
    "reply",
    [
        response("web-sample-test", 302),
        response("web-sample-test", 401),
        response("web-sample-test", 429),
        response("web-sample-test", 500),
        response({"status": True, "data": [SAMPLE]}),
        response({"status": 1, "data": [SAMPLE, SAMPLE]}),
        response({"status": 1, "data": [SAMPLE], "totalCount": 2, "totalPages": 1}),
        response(b'{"Status":1,"status":1,"data":[]}'),
        response(b" " * 1024 * 1024 + b"x"),
        response(b"web-sample-test"),
        TimeoutError("web-sample-test"),
    ],
)
def test_failure_never_follows_redirect_or_prints_response(
    https: Mock,
    capsys: pytest.CaptureFixture[str],
    reply: object,
) -> None:
    https.return_value.getresponse.side_effect = [reply]
    assert sms.main() == 2
    assert https.call_count == https.return_value.request.call_count == 1
    output = capsys.readouterr()
    assert (
        not output.err
        and "web-sample-test" not in output.out
        and "92501" not in output.out
    )


def test_no_argv_no_fallback_no_header_injection(https: Mock) -> None:
    with patch.object(sms.sys, "argv", ["check_sms.py", "unsafe"]):
        assert sms.main() == 2
    sms.getpass.getpass.assert_not_called()
    with patch.object(sms.getpass, "getpass", side_effect=sms.getpass.GetPassWarning):
        assert sms.main() == 2
    with patch.object(
        sms.getpass, "getpass", side_effect=["unexpected\nheader", "92501"]
    ):
        assert sms.main() == 2
    https.assert_not_called()
