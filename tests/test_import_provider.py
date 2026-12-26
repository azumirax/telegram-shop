from io import BytesIO
from unittest.mock import AsyncMock, patch

import pytest
from pydantic import SecretStr

from app.import_provider import main
from app.shop import ConflictError


class Terminal(BytesIO):
    def isatty(self) -> bool:
        return True


@pytest.mark.parametrize("name", ["sms", "gateway"])
def test_import_receives_only_one_private_value(
    name: str, capsys: pytest.CaptureFixture[str]
) -> None:
    key = "test-only#%+/?=$!"
    with patch("app.import_provider._import", new_callable=AsyncMock) as store:
        assert main([name], BytesIO((key + "\n").encode())) == 0
        store.assert_awaited_once_with(name, SecretStr(key))
    assert key not in str(capsys.readouterr())


@pytest.mark.parametrize(
    "data",
    [
        b"",
        b"\n",
        b"test-only",
        b" test-only\n",
        b"test-only \n",
        b"test-only\r\n",
        b"test-only\nanother\n",
        b"test-only\xff\n",
        b"test-only\x00\n",
        b"!" * 1025 + b"\n",
    ],
)
def test_malformed_records_never_reach_the_database(
    data: bytes, capsys: pytest.CaptureFixture[str]
) -> None:
    with patch("app.import_provider._import", new_callable=AsyncMock) as store:
        assert main(["sms"], BytesIO(data)) == 1
        store.assert_not_called()
    assert "test-only" not in str(capsys.readouterr())


def test_tty_argument_values_and_unsupported_provider_are_refused(
    capsys: pytest.CaptureFixture[str],
) -> None:
    with patch("app.import_provider._import", new_callable=AsyncMock) as store:
        assert main(["gateway"], Terminal(b"test-only\n")) == 1
        for args in ([], ["gateway", "live"], ["sms", "test-only"], ["other"]):
            assert main(args, BytesIO(b"test-only\n")) == 2
        store.assert_not_called()
    assert "test-only" not in str(capsys.readouterr())


@pytest.mark.parametrize(
    ("failure", "code"), [(ConflictError(), 3), (RuntimeError("test-only"), 1)]
)
def test_command_does_not_print_private_errors(
    failure: Exception, code: int, capsys: pytest.CaptureFixture[str]
) -> None:
    with patch("app.import_provider._import", side_effect=failure):
        assert main(["sms"], BytesIO(b"test-only\n")) == code
    assert "test-only" not in str(capsys.readouterr())
