"""
E-mail over SMTP, with what Python has for it.

An `Email` is what to send, a `MailSender` sends it. `SmtpSender` does so through the mail server of the `MailSettings`,
and `MemorySender` keeps what it is given, for tests:

    sender = SmtpSender(MailSettings())  # or SmtpSender(), with the fields of these in the settings of the application
    await sender.send(Email(to="ada@example.com", subject="Your loan", text="It ends tomorrow."))

There are no templates, no queue and no second attempts here. What fails raises a `MailError`, which says whether trying
again makes sense. Nothing else in kwik sends mail.
"""

import re
import smtplib
import ssl
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import UTC, datetime
from email import policy
from email.errors import NonASCIILocalPartDefect, ObsoleteHeaderDefect
from email.headerregistry import Address
from email.message import EmailMessage
from email.utils import format_datetime, make_msgid
from typing import TYPE_CHECKING, Final, Literal, Protocol, Self, cast

import idna
from pydantic import NonNegativeInt, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings

from kwik._callables import describe_callable
from kwik.concurrency import run_blocking
from kwik.logging import logger
from kwik.settings import (
    _KWIK_SETTINGS_CONFIG,
    _current_settings,
    _derive,
    _is_what_use_settings_returns,
    _known_kind_of_settings,
    _require_settings,
)

if TYPE_CHECKING:
    from collections.abc import Iterable, Sequence

# For the error of a sender that has no settings: who has none, and how to give them.
_WITHOUT_SETTINGS: Final = ("SmtpSender", "SmtpSender(MailSettings())")
# Every relay takes a message in ASCII.
_POLICY: Final = policy.SMTP.clone(cte_type="7bit")
_PORTS: Final = {"starttls": 587, "tls": 465, "none": 25}
# Two words and what follows a semicolon, in ASCII that can be printed.
_MIME_TYPE: Final = re.compile(r"[!-.0-:<-~]+/[!-.0-:<-~]+(;[ -~]*)?")
# What the parser reports about an address that works all the same, as `Dr. Ada <ada@example.com>`.
_HARMLESS: Final = (ObsoleteHeaderDefect, NonASCIILocalPartDefect)
# The first digit of an SMTP code for what the server refuses for good.
_FOR_GOOD: Final = 5


def _address(text: str, what: str) -> Address:
    """
    Return the one address in `text`, with the name before it and the domain in ASCII.

    Raises:
        ValueError: If it is not exactly one address. The error says `what` it is and does not quote it.

    """
    msg = f"{what} is not exactly one e-mail address, alone or after a name, as in: Name <address>"
    if "\r" in text or "\n" in text:
        raise ValueError(msg)
    try:
        header = _POLICY.header_factory("to", text)
        (address,) = header.addresses
        # As `EmailStr` does it. The codec of Python knows only the older rules, by which `ß` is `ss`: another domain.
        domain = address.domain if address.domain.isascii() else idna.encode(address.domain, uts46=True).decode()
        address = Address(address.display_name, address.username, domain)
    except Exception:  # noqa: BLE001 - what the parser raises for a text that it did not expect is not documented
        raise ValueError(msg) from None
    if not (address.username and domain) or any(not isinstance(each, _HARMLESS) for each in header.defects):
        raise ValueError(msg)
    return address


def _refuse_unsendable(text: str, what: str) -> None:
    """
    Look for half a character, such as Python makes of the name of a file that is no UTF-8.

    Raises:
        ValueError: If there is one. The error does not quote the text, where the one of the codec would have it.

    """
    try:
        text.encode()
    except UnicodeEncodeError:
        msg = f"{what} has a character that cannot be sent, a lone surrogate"
        raise ValueError(msg) from None


def _one_line(text: str) -> str:
    """Return `text` with a space for each line break: people type what ends up in a header."""
    return " ".join(text.splitlines())


@dataclass(frozen=True)
class Attachment:
    """A file that goes with an e-mail. The type is as in ``application/pdf``."""

    filename: str
    content: bytes = field(repr=False)
    mime_type: str

    def __post_init__(self) -> None:
        """
        Look at the type and the name.

        Raises:
            ValueError: If the type has not two parts, or a character that is not printable ASCII, or if the name
                cannot be sent.

        """
        _refuse_unsendable(self.filename, "filename")
        if not _MIME_TYPE.fullmatch(self.mime_type):
            msg = "mime_type is not a type such as application/pdf"
            raise ValueError(msg)


@dataclass(frozen=True)
class Email:
    """
    What to send, and to whom.

    An address is alone, or has a name before it: ``Ada <ada@example.com>``. For a name from somewhere else use
    ``email.utils.formataddr((name, address))``, which quotes a comma in it. Each of several recipients sees the others.
    ``html`` is another form of the ``text``, for the readers that show it.

    The texts and the attachments are not in the ``repr``, since a text may have a link that is a secret.

    Raises:
        ValueError: When it is made, without a recipient, for an address that is not exactly one, or for a text that
            cannot be sent.

    """

    to: str | Sequence[str]
    subject: str
    text: str = field(repr=False)
    html: str | None = field(default=None, repr=False)
    attachments: Sequence[Attachment] = field(default=(), repr=False)
    reply_to: str | None = None

    def __post_init__(self) -> None:
        """Look at what it is given: what no server could send is refused here, and not after a commit."""
        # An iterator would be at its end after the first look.
        if not isinstance(self.to, str):
            object.__setattr__(self, "to", tuple(self.to))
        object.__setattr__(self, "attachments", tuple(self.attachments))
        if not self.recipients:
            msg = "an Email needs a recipient"
            raise ValueError(msg)
        for each in self.recipients:
            _address(each, "to")
        if self.reply_to is not None:
            _address(self.reply_to, "reply_to")
        for name, text in (("subject", self.subject), ("text", self.text), ("html", self.html or "")):
            _refuse_unsendable(text, name)

    @property
    def recipients(self) -> tuple[str, ...]:
        """The addresses in ``to``, also when it is only one."""
        return (self.to,) if isinstance(self.to, str) else tuple(self.to)


class MailError(Exception):
    """
    An e-mail was not sent, or not to everybody.

    ``is_transient`` says whether trying again later makes sense: the server was not there, or has refused with a code
    from 400 to 499. ``refused`` has the recipients who did not get the message because the server refused one or more,
    as the `Email` has them. When it is not empty, all others have got it, so try again with ``refused`` alone. When it
    is empty, nobody has got it.

    The text has the code of the server, and neither an address nor what the server has written, which may quote one.
    """

    def __init__(self, message: str, *, is_transient: bool = False, refused: Iterable[str] = ()) -> None:
        """Initialize the error with its message, and what a second attempt goes by."""
        super().__init__(message)
        self.is_transient = is_transient
        self.refused = tuple(refused)


def _mail_error(error: OSError) -> MailError:
    """Return the error for what `smtplib` or the connection has raised, when nobody has got the message."""
    kind = type(error).__name__
    if isinstance(error, smtplib.SMTPResponseException):
        is_transient = error.smtp_code // 100 != _FOR_GOOD
        return MailError(f"the mail server answered {error.smtp_code} ({kind})", is_transient=is_transient)
    if isinstance(error, smtplib.SMTPException) and not isinstance(error, smtplib.SMTPServerDisconnected):
        return MailError(f"the mail server lacks what the message or the settings need ({kind})", is_transient=False)
    is_transient = not isinstance(error, ssl.SSLCertVerificationError)
    return MailError(f"no connection to the mail server ({kind})", is_transient=is_transient)


class MailSettings(BaseSettings):
    """
    How to reach the mail server, from variables such as ``KWIK_MAIL_HOST``.

    Use it as it is, or derive your class of settings from `BaseKwikSettings` and this one.
    """

    MAIL_HOST: str
    # `starttls` begins in the clear and is encrypted before anything is sent, `tls` is encrypted from the start. Both
    # check the certificate of the server.
    MAIL_SECURITY: Literal["starttls", "tls", "none"] = "starttls"
    # 0 means the usual one: 587 with `starttls`, 465 with `tls` and 25 with `none`.
    MAIL_PORT: NonNegativeInt = 0
    MAIL_USER: str | None = None
    MAIL_PASSWORD: SecretStr | None = None
    # The sender of every message: `library@example.com`, or `Library <library@example.com>`.
    MAIL_FROM: str

    @field_validator("MAIL_FROM")
    @classmethod
    def check_mail_from(cls, v: str) -> str:
        """Refuse what is not one address."""
        _address(v, "MAIL_FROM")
        return v

    @model_validator(mode="after")
    def check_mail_login(self) -> Self:
        """Give the port its usual value, and refuse half a login and a password that others could read on its way."""
        if self.MAIL_PORT == 0:
            _derive(self, "MAIL_PORT", _PORTS[self.MAIL_SECURITY])
        if (self.MAIL_USER is None) != (self.MAIL_PASSWORD is None):
            msg = "MAIL_USER and MAIL_PASSWORD are given together, or neither"
            raise ValueError(msg)
        if self.MAIL_PASSWORD is not None and self.MAIL_SECURITY == "none":
            msg = 'MAIL_PASSWORD would be sent in the clear with MAIL_SECURITY "none": use "starttls" or "tls"'
            raise ValueError(msg)
        login = (self.MAIL_USER or "", self.MAIL_PASSWORD.get_secret_value() if self.MAIL_PASSWORD else "")
        if not all(each.isascii() for each in login):
            msg = "MAIL_USER and MAIL_PASSWORD can have ASCII characters only: Python cannot send others"
            raise ValueError(msg)
        return self

    model_config = _KWIK_SETTINGS_CONFIG


class MailSender(Protocol):
    """What sends an `Email`. Annotate with it what your code gets, so that a test can pass a `MemorySender`."""

    async def send(self, email: Email) -> None:
        """
        Send the e-mail.

        Raises:
            MailError: If it was not sent to everybody.

        """
        ...


class MemorySender:
    """A `MailSender` for tests, which keeps in ``sent`` what it is given."""

    def __init__(self) -> None:
        """Begin with an empty list."""
        self.sent: list[Email] = []

    async def send(self, email: Email) -> None:
        """Keep the e-mail."""
        self.sent.append(email)


def _refuse_without_mail_server(kind: type) -> None:
    """
    Look whether a class of settings has the fields of `MailSettings`.

    Raises:
        TypeError: If it lacks some. The error has the line to write, and no value.

    """
    missing = MailSettings.model_fields.keys() - getattr(kind, "model_fields", {}).keys()
    if missing:
        msg = (
            f"SmtpSender needs the mail server, and {describe_callable(kind)} has no {', '.join(sorted(missing))}: "
            "derive the settings of your application from both, as class Settings(BaseKwikSettings, MailSettings), or "
            f"give the sender its own, as {_WITHOUT_SETTINGS[1]}"
        )
        raise TypeError(msg)


class SmtpSender:
    """
    A `MailSender` that hands each e-mail to the server of its settings, over a connection of its own.

    It works in a worker thread, one of those that all blocking calls share (`kwik.concurrency.run_blocking`).
    ``timeout`` is in seconds, for the connection to each address of the server and each time that it says nothing, not
    for the whole.

    Without ``settings`` each e-mail goes by the settings that the object of `kwik.settings.use_settings` has at that
    moment: in a request those of the application that serves it. Their class needs the fields of `MailSettings`.

    Raises:
        TypeError: When it is made, if there are neither ``settings`` nor those of ``use_settings``, or if the class of
            these is known and lacks a field of `MailSettings`. What is known only later is refused by `send`.

    """

    def __init__(self, settings: MailSettings | None = None, *, timeout: float = 10.0) -> None:
        """Keep the settings; the connection is opened by `send`."""
        self._settings = None if _is_what_use_settings_returns(settings) else settings
        self._timeout = timeout
        if self._settings is None:
            _require_settings(*_WITHOUT_SETTINGS)
            kind = _known_kind_of_settings()
            if kind is not None:
                _refuse_without_mail_server(kind)

    def _settings_now(self) -> MailSettings:
        """Return the settings for one e-mail, and not an object whose values may change while it is sent."""
        if self._settings is not None:
            return self._settings
        settings = _current_settings()
        if settings is None:
            _require_settings(*_WITHOUT_SETTINGS)
        _refuse_without_mail_server(type(settings))
        return cast("MailSettings", settings)

    async def send(self, email: Email) -> None:
        """
        Send the e-mail, and return when the server has taken it. Whether it arrives is not known then.

        Raises:
            MailError: If the server cannot be reached, or does not take the message for everybody.
            TypeError: If the settings in use have no mail server.

        """
        settings = self._settings_now()
        message = self._compose(email, settings)
        await run_blocking(self._deliver, message, email.recipients, settings)
        logger.info("Sent the e-mail {} to {} recipients", message["Message-ID"], len(email.recipients))

    def _compose(self, email: Email, settings: MailSettings) -> EmailMessage:
        """Return the message as the server gets it."""
        sender = _address(settings.MAIL_FROM, "MAIL_FROM")
        message = EmailMessage(policy=_POLICY)
        message["From"] = sender
        message["To"] = [_address(each, "to") for each in email.recipients]
        if email.reply_to is not None:
            message["Reply-To"] = _address(email.reply_to, "reply_to")
        message["Subject"] = _one_line(email.subject)
        message["Date"] = format_datetime(datetime.now(UTC))
        # Without the domain it would have the name of this machine.
        message["Message-ID"] = make_msgid(domain=sender.domain)
        message.set_content(email.text)
        if email.html is not None:
            message.add_alternative(email.html, subtype="html")
        for each in email.attachments:
            maintype, _, subtype = each.mime_type.partition("/")
            message.add_attachment(each.content, maintype=maintype, subtype=subtype, filename=_one_line(each.filename))
        return message

    def _deliver(self, message: EmailMessage, recipients: tuple[str, ...], settings: MailSettings) -> None:
        """
        Hand the message to the server.

        No `MailError` has the error of the library as its cause: a log would show it, and it quotes the addresses.
        """
        given = {_address(each, "to").addr_spec: each for each in recipients}
        try:
            answers = self._transmit(message, list(given), settings)
        except smtplib.SMTPRecipientsRefused as error:
            # Nobody has the message, also when others were not refused: a server that answers 421 to one hangs up.
            answers, refused = error.recipients, tuple(given.values())
        except OSError as error:  # what `smtplib` raises too
            raise _mail_error(error) from None
        else:
            refused = tuple(given[each] for each in answers)
        if refused:
            codes = sorted({code for code, _ in answers.values()})
            msg = f"the mail server refused {len(refused)} of {len(given)} recipients ({', '.join(map(str, codes))})"
            raise MailError(msg, is_transient=any(code // 100 != _FOR_GOOD for code in codes), refused=refused)

    def _transmit(
        self, message: EmailMessage, recipients: list[str], settings: MailSettings
    ) -> dict[str, tuple[int, bytes]]:
        """Send the message over a new connection, and return the recipients that the server has refused."""
        context = ssl.create_default_context()
        if settings.MAIL_SECURITY == "tls":
            smtp: smtplib.SMTP = smtplib.SMTP_SSL(
                settings.MAIL_HOST, settings.MAIL_PORT, timeout=self._timeout, context=context
            )
        else:
            smtp = smtplib.SMTP(settings.MAIL_HOST, settings.MAIL_PORT, timeout=self._timeout)
        try:
            if settings.MAIL_SECURITY == "starttls":
                smtp.starttls(context=context)
            if settings.MAIL_USER is not None and settings.MAIL_PASSWORD is not None:
                smtp.login(settings.MAIL_USER, settings.MAIL_PASSWORD.get_secret_value())
            return smtp.send_message(message, message["From"].addresses[0].addr_spec, recipients)
        finally:
            # The server has the message, or has refused it: what it says to the farewell changes nothing.
            with suppress(smtplib.SMTPException, OSError):
                smtp.quit()
            smtp.close()


__all__ = [
    "Attachment",
    "Email",
    "MailError",
    "MailSender",
    "MailSettings",
    "MemorySender",
    "SmtpSender",
]
