import string
from datetime import UTC, datetime
from pathlib import Path

import pytest

from app.modules.notifications.formatting import format_local_time
from app.modules.notifications.service import TEMPLATE_DIR, Email, EmailTemplate, render

# A value for every placeholder any template may use.
SAMPLE_VALUES = {
    "code": "123456",
    "minutes": "15",
    "when": "5 Ocak 2027 Sal\u0131, 14:30",
    "new_when": "6 Ocak 2027 Çarşamba, 10:00",
    "psychologist_name": "Uzm. Psk. Elif Ayd\u0131n",
    "service_name": "Bireysel terapi",
    "client_name": "Ada Y\u0131lmaz",
    "status": "Onay bekliyor",
}


def placeholders(text: str) -> set[str]:
    return {
        named or braced
        for _, named, braced, _ in string.Template.pattern.findall(text)
        if named or braced
    }


@pytest.mark.parametrize("template", list(EmailTemplate))
def test_every_email_template_renders(template: EmailTemplate) -> None:
    email = Email(to="a@example.com", template=template, link="https://x/y", values=SAMPLE_VALUES)

    subject, body = render(email)

    assert subject.startswith("Seans")
    assert "$" not in body


@pytest.mark.parametrize("template", list(EmailTemplate))
def test_no_subject_takes_a_placeholder(template: EmailTemplate) -> None:
    """Subjects show in inbox previews, so they never carry names or therapy details."""
    text = (TEMPLATE_DIR / f"{template}.txt").read_text(encoding="utf-8")
    subject = text.partition("\n")[0]

    assert placeholders(subject) == set()
    assert "$" not in subject


def test_fills_values_and_rejects_a_missing_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    template = EmailTemplate.PASSWORD_RESET
    (tmp_path / f"{template}.txt").write_text("Seans: test\n\nKod: $code\n$link\n", "utf-8")
    monkeypatch.setattr("app.modules.notifications.service.TEMPLATE_DIR", tmp_path)

    _, body = render(Email(to="a@example.com", template=template, link="L", values={"code": "7"}))

    assert body == "Kod: 7\nL\n"
    with pytest.raises(KeyError):
        render(Email(to="a@example.com", template=template))


class TestFormatLocalTime:
    def test_uses_turkish_names_and_the_local_clock(self) -> None:
        moment = datetime(2027, 1, 5, 11, 30, tzinfo=UTC)

        assert format_local_time(moment, "Europe/Istanbul") == "5 Ocak 2027 Sal\u0131, 14:30"

    def test_follows_the_given_timezone(self) -> None:
        moment = datetime(2027, 7, 31, 23, 15, tzinfo=UTC)

        assert format_local_time(moment, "Europe/Istanbul") == "1 Ağustos 2027 Pazar, 02:15"
        assert format_local_time(moment, "UTC") == "31 Temmuz 2027 Cumartesi, 23:15"
