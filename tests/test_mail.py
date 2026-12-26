"""
E-mail over SMTP, against a small server on the event loop of the test.

`Relay` answers as a mail server does, and as one that refuses: `replies` has its answer to a command, where an empty
one ends the connection, and `refusals` that to a recipient. What it takes is in `letters`.
"""

from __future__ import annotations

import asyncio
import base64
import pickle
import ssl
import subprocess
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from email import message_from_bytes, policy
from email.utils import formataddr
from typing import TYPE_CHECKING

import pytest
from pydantic import ValidationError

from kwik.database import after_commit
from kwik.mail import Attachment, Email, MailError, MailSettings, MemorySender, SmtpSender
from kwik.settings import BaseKwikSettings

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator
    from email.message import EmailMessage
    from pathlib import Path

    from kwik.database import KwikAsyncSession
    from kwik.mail import MailSender

HOST = "localhost"
# One of those that the name may have: with port 0 a server gets another port for each.
ADDRESS = "127.0.0.1"
FROM = "Library <library@example.com>"
FROM_ADDRESS = "library@example.com"
ADA, BOB = "ada@example.com", "bob@example.com"
USER, PASSWORD = "library", "a-password-of-the-relay"
SUBJECT, TEXT, HTML = "Your loan", "It ends tomorrow.", "<p>It ends tomorrow.</p>"
PDF = b"%PDF-1.7 \x00\xff"
SHORT = 0.2
# Only ends a test that would otherwise hang.
WAIT_LIMIT = 10.0
END_OF_DATA = b"\r\n.\r\n"
UNKNOWN_USER = "550 5.1.1 <ada@example.com>: no such user"
TRY_LATER = "451 4.7.1 <ada@example.com>: try again later"
STARTTLS_PORT, TLS_PORT, PLAIN_PORT = 587, 465, 25


@dataclass
class Letter:
    """What the relay has taken: the envelope, the message, and how it came."""

    sender: str
    recipients: list[str]
    data: bytes
    encrypted: bool
    login: tuple[str, str] | None

    @property
    def message(self) -> EmailMessage:
        """Return the message as a client reads it."""
        return message_from_bytes(self.data, policy=policy.default)


@dataclass
class Relay:
    """A mail server for one letter after the other."""

    certificate: ssl.SSLContext
    offers_starttls: bool = True
    encrypted: bool = False
    replies: dict[str, str] = field(default_factory=dict)
    refusals: dict[str, str] = field(default_factory=dict)
    letters: list[Letter] = field(default_factory=list)
    port: int = 0

    async def serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        """Answer one client until it leaves."""
        encrypted, login, sender, recipients = self.encrypted, None, "", []
        writer.write(f"{self.replies.get('greeting', '220 relay')}\r\n".encode())
        while line := (await reader.readline()).decode().rstrip("\r\n"):
            verb, _, rest = line.partition(" ")
            reply = "250 fine"
            if verb in self.replies:
                reply = self.replies[verb]
            elif verb == "ehlo":
                reply = f"250-relay\r\n{'250-STARTTLS\r\n' if self.offers_starttls else ''}250 AUTH PLAIN"
            elif verb == "AUTH":
                _, *login = base64.b64decode(rest.split()[1]).decode().split("\0")
                reply = "235 welcome"
            elif verb == "mail":
                sender, recipients = _between_brackets(rest), []
            elif verb == "rcpt":
                recipient = _between_brackets(rest)
                reply = self.refusals.get(recipient, reply)
                recipients += [] if recipient in self.refusals else [recipient]
            elif verb == "STARTTLS":
                writer.write(b"220 go ahead\r\n")
                await writer.start_tls(self.certificate)
                encrypted = True
                continue
            elif verb == "data":
                writer.write(b"354 go ahead\r\n")
                data = (await reader.readuntil(END_OF_DATA)).removesuffix(END_OF_DATA).replace(b"\r\n..", b"\r\n.")
                self.letters.append(Letter(sender, recipients, data, encrypted, login and tuple(login)))
            if not reply:
                break
            writer.write(f"{reply}\r\n".encode())
        writer.close()


def _between_brackets(argument: str) -> str:
    """Return the address of `FROM:<ada@example.com> size=1`."""
    return argument.partition("<")[2].partition(">")[0]


@pytest.fixture(scope="session")
def certificate(tmp_path_factory: pytest.TempPathFactory) -> tuple[Path, ssl.SSLContext]:
    """Return a new certificate for this host that nobody trusts, and what a server needs to show it."""
    folder = tmp_path_factory.mktemp("relay")
    cert, key = folder / "cert.pem", folder / "key.pem"
    command = (
        "openssl req -x509 -nodes -newkey ec -pkeyopt ec_paramgen_curve:prime256v1 -days 2 -subj /CN=localhost "
        f"-addext subjectAltName=DNS:localhost -keyout {key} -out {cert}"
    )
    subprocess.run(command.split(), check=True, capture_output=True)  # noqa: S603 - the command above
    context = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
    context.load_cert_chain(cert, key)
    return cert, context


@pytest.fixture
async def relay(certificate: tuple[Path, ssl.SSLContext]) -> AsyncGenerator[Relay, None]:
    """Run a relay that is not encrypted at first."""
    async with running_relay(Relay(certificate[1])) as relay:
        yield relay


@pytest.fixture
def trusted(certificate: tuple[Path, ssl.SSLContext], monkeypatch: pytest.MonkeyPatch) -> None:
    """Let this process trust the certificate, as one that the system knows."""
    monkeypatch.setenv("SSL_CERT_FILE", str(certificate[0]))


@asynccontextmanager
async def running_relay(relay: Relay) -> AsyncGenerator[Relay, None]:
    """Let the relay listen around the block."""
    server = await asyncio.start_server(relay.serve, ADDRESS, 0, ssl=relay.certificate if relay.encrypted else None)
    relay.port = server.sockets[0].getsockname()[1]
    try:
        yield relay
    finally:
        server.close()


def settings_for(relay: Relay, **changes: object) -> MailSettings:
    """Return settings for the relay, without encryption unless `changes` say so."""
    return MailSettings(
        **{"MAIL_HOST": HOST, "MAIL_PORT": relay.port, "MAIL_FROM": FROM, "MAIL_SECURITY": "none"} | changes
    )


def email_to(*recipients: str, **changes: object) -> Email:
    """Return an e-mail with a subject and a text."""
    return Email(**{"to": recipients, "subject": SUBJECT, "text": TEXT} | changes)


async def sent(relay: Relay, email: Email) -> Letter:
    """Send the e-mail, and return the one letter that the relay has got."""
    await SmtpSender(settings_for(relay)).send(email)
    (letter,) = relay.letters
    return letter


async def refused(relay: Relay, email: Email, **changes: object) -> MailError:
    """Send the e-mail, and return the error."""
    with pytest.raises(MailError) as error:
        await SmtpSender(settings_for(relay, **changes), timeout=SHORT * 10).send(email)
    return error.value


class TestEmail:
    """An e-mail that no server could send is refused where it is made, before anything is committed."""

    @pytest.mark.parametrize(
        "address",
        [
            f"{ADA}\r\nBcc: {BOB}",
            f"Ada\nBcc: {BOB} <{ADA}>",
            f"=?utf-8?q?Ada=0ABcc?= <{ADA}>",
            f"{ADA}, {BOB}",
            f"Ada, {BOB} <{ADA}>",
            f"Ada <{ADA}> {BOB}",
            "ada",
            "ada@",
            "@example.com",
            "ada@exa mple.com",
            "ada@a..b",
            "\x00ada@example.com",
            "<",
            ":; <ada@example.com>",
            "",
        ],
    )
    @pytest.mark.parametrize("name", ["to", "reply_to"])
    def test_what_is_not_one_address_is_refused(self, name: str, address: str) -> None:
        """A line break would write a header of its own, and a comma add a recipient. The error does not quote it."""
        with pytest.raises(ValueError, match=f"^{name} ") as error:
            Email(**{"to": ADA, "subject": SUBJECT, "text": TEXT, name: address})

        assert "example" not in str(error.value)

    def test_it_needs_a_recipient(self) -> None:
        """An empty list is a mistake, and not a mail to nobody."""
        with pytest.raises(ValueError, match="recipient"):
            email_to()

    @pytest.mark.parametrize(
        "mime_type",
        ["pdf", "application/", "/pdf", *(f"text/csv;{each}a=b" for each in ("\r\n", "\n", "\x0b", "\x85", "\u2028"))],
    )
    def test_an_attachment_needs_a_type(self, mime_type: str) -> None:
        """It has two parts and is one line, also for what counts as the end of one only in Python."""
        with pytest.raises(ValueError, match="mime_type"):
            Attachment(filename="loan.pdf", content=PDF, mime_type=mime_type)

    @pytest.mark.parametrize("name", ["subject", "text", "html"])
    def test_half_a_character_is_refused(self, name: str) -> None:
        """A lone surrogate, as in the name of a file that is no UTF-8, cannot be sent. The error does not quote it."""
        with pytest.raises(ValueError, match=f"^{name} ") as error:
            Email(**{"to": ADA, "subject": SUBJECT, "text": TEXT, name: f"{TEXT}\udcff"})

        assert type(error.value) is ValueError
        assert TEXT not in str(error.value)

    def test_half_a_character_in_the_name_of_a_file(self) -> None:
        """It is refused as well."""
        with pytest.raises(ValueError, match=r"^filename "):
            Attachment(filename="\udcff.pdf", content=PDF, mime_type="application/pdf")

    def test_its_text_is_not_in_its_repr(self) -> None:
        """It may have a link with which anybody can set a password."""
        email = email_to(ADA, html=HTML, attachments=[Attachment("loan.pdf", PDF, "application/pdf")])

        assert TEXT not in repr(email)
        assert HTML not in repr(email)
        assert "PDF-1.7" not in repr(email)

    @pytest.mark.parametrize("to", [ADA, [ADA], iter([ADA])])
    def test_it_keeps_what_it_was_given(self, to: str | list[str]) -> None:
        """Whichever way: an iterator would be at its end when the message is sent, and a list can change until then."""
        attachments = iter([Attachment("a.txt", b"", "text/plain")])
        email = Email(to=to, subject=SUBJECT, text=TEXT, attachments=attachments)

        assert email.recipients == email.recipients == (ADA,)
        assert len(email.attachments) == 1


class TestSmtpSender:
    """What arrives at the relay."""

    async def test_text_html_and_attachment(self, relay: Relay) -> None:
        """The two texts are alternatives, and the attachment is beside them with its name and type."""
        attachment = Attachment(filename="loan.pdf", content=PDF, mime_type="application/pdf")
        letter = await sent(relay, email_to(ADA, html=HTML, attachments=[attachment]))

        message = letter.message
        plain, html = message.get_body(("plain",)), message.get_body(("html",))
        assert (plain.get_content().strip(), html.get_content().strip()) == (TEXT, HTML)
        assert message.get_body(("related", "html", "plain")) == html
        (attached,) = message.iter_attachments()
        assert (attached.get_filename(), attached.get_content_type()) == ("loan.pdf", "application/pdf")
        assert attached.get_content() == PDF

    async def test_headers(self, relay: Relay) -> None:
        """They name the sender of the settings, a date, and an id that does not name this machine."""
        letter = await sent(relay, email_to(f"Ada <{ADA}>", reply_to=f"Desk <{BOB}>"))

        assert (letter.sender, letter.recipients) == (FROM_ADDRESS, [ADA])
        message = letter.message
        assert [message[name] for name in ("From", "To", "Reply-To", "Subject")] == [
            FROM,
            f"Ada <{ADA}>",
            f"Desk <{BOB}>",
            SUBJECT,
        ]
        assert message["Date"].datetime is not None
        assert message["Message-ID"].endswith("@example.com>")

    async def test_several_recipients_get_one_message(self, relay: Relay) -> None:
        """Each sees the others."""
        letter = await sent(relay, email_to(ADA, BOB))

        assert letter.recipients == [ADA, BOB]
        assert letter.message["To"] == f"{ADA}, {BOB}"

    @pytest.mark.parametrize("line_break", ["\n", "\r\n", "\r", "\u2028"])
    async def test_line_breaks_become_spaces(self, relay: Relay, line_break: str) -> None:
        """In the subject and in the name of a file, which people type: nobody adds a header with them."""
        attachment = Attachment(f"a{line_break}Bcc: x.txt", b"", "text/plain")
        email = email_to(ADA, subject=f"Loan{line_break}Bcc: {BOB}", attachments=[attachment])

        letter = await sent(relay, email)

        assert letter.recipients == [ADA]
        assert letter.message["Subject"] == f"Loan Bcc: {BOB}"
        assert letter.message["Bcc"] is None
        assert [part.get_filename() for part in letter.message.iter_attachments()] == ["a Bcc: x.txt"]

    @pytest.mark.parametrize("name", ["Дарья", "Lovelace, Ada", 'Ada "the first"', "Dr. Ada", "Дарья, Bob"])
    async def test_other_alphabets_are_encoded(self, relay: Relay, name: str) -> None:
        """A relay that knows only ASCII takes the message, and the reader sees what was written."""
        subject, text, filename = "Prêt — 貸出", "Es endet morgen, schöne Grüße. 終わり", "прокат.txt"
        attachment = Attachment(filename=filename, content=b"", mime_type="text/plain")
        letter = await sent(
            relay, email_to(formataddr((name, ADA)), subject=subject, text=text, attachments=[attachment])
        )

        assert letter.data.isascii()
        message = letter.message
        assert [(each.display_name, each.addr_spec) for each in message["To"].addresses] == [(name, ADA)]
        assert message["Subject"] == subject
        assert message.get_body(("plain",)).get_content().strip() == text
        assert [part.get_filename() for part in message.iter_attachments()] == [filename]

    @pytest.mark.parametrize(
        ("domain", "known"),
        [("bücher.example", "xn--bcher-kva.example"), ("straße.example", "xn--strae-oqa.example")],
    )
    async def test_a_domain_of_another_alphabet(self, relay: Relay, domain: str, known: str) -> None:
        """It is written as the registries know it: with `ss` for `ß` it would be the domain of somebody else."""
        letter = await sent(relay, email_to(f"ada@{domain}"))

        assert letter.recipients == [f"ada@{known}"]

    @pytest.mark.usefixtures("trusted")
    @pytest.mark.parametrize("security", ["starttls", "tls"])
    async def test_an_encrypted_connection(self, certificate: tuple[Path, ssl.SSLContext], security: str) -> None:
        """The user signs in after the encryption."""
        async with running_relay(Relay(certificate[1], encrypted=security == "tls")) as relay:
            settings = settings_for(relay, MAIL_SECURITY=security, MAIL_USER=USER, MAIL_PASSWORD=PASSWORD)
            await SmtpSender(settings).send(email_to(ADA))

        (letter,) = relay.letters
        assert (letter.encrypted, letter.login) == (True, (USER, PASSWORD))

    @pytest.mark.parametrize("security", ["starttls", "tls"])
    async def test_a_certificate_that_nobody_vouches_for(
        self, certificate: tuple[Path, ssl.SSLContext], security: str
    ) -> None:
        """It is refused before the password is sent, and trying again does not help."""
        async with running_relay(Relay(certificate[1], encrypted=security == "tls")) as relay:
            error = await refused(relay, email_to(ADA), MAIL_SECURITY=security, MAIL_USER=USER, MAIL_PASSWORD=PASSWORD)

        assert not error.is_transient
        assert relay.letters == []

    async def test_a_relay_without_encryption(self, relay: Relay) -> None:
        """Nothing is sent in the clear when the settings ask for an encryption."""
        relay.offers_starttls = False

        assert not (await refused(relay, email_to(ADA), MAIL_SECURITY="starttls")).is_transient
        assert relay.letters == []

    @pytest.mark.parametrize(
        ("command", "reply", "is_transient"),
        [
            ("greeting", "421 too many connections", True),
            ("greeting", "554 go away", False),
            ("mail", "451 try again later", True),
            ("mail", "550 not from you", False),
            ("mail", "", True),
            ("data", "452 no space", True),
            ("data", "554 5.7.1 looks like spam", False),
        ],
    )
    async def test_a_refusal(self, relay: Relay, command: str, reply: str, *, is_transient: bool) -> None:
        """A code from 400 to 499 says that the relay may take the message later. The error has the code."""
        relay.replies[command] = reply
        error = await refused(relay, email_to(ADA))

        assert (error.is_transient, error.refused) == (is_transient, ())
        assert reply[:3] in str(error)

    @pytest.mark.usefixtures("trusted")
    @pytest.mark.parametrize(("reply", "is_transient"), [("535 wrong password", False), ("454 later", True)])
    async def test_a_login_that_is_refused(self, relay: Relay, reply: str, *, is_transient: bool) -> None:
        """The error does not name the user or the password."""
        relay.replies["AUTH"] = reply
        error = await refused(relay, email_to(ADA), MAIL_SECURITY="starttls", MAIL_USER=USER, MAIL_PASSWORD=PASSWORD)

        assert error.is_transient is is_transient
        assert PASSWORD not in str(error)

    async def test_nobody_listens(self, certificate: tuple[Path, ssl.SSLContext]) -> None:
        """The relay may be back soon."""
        async with running_relay(Relay(certificate[1])) as relay:
            pass

        assert (await refused(relay, email_to(ADA))).is_transient

    async def test_a_relay_that_says_nothing(self, relay: Relay) -> None:
        """The sender does not wait for ever, and neither does the thread in which it works."""
        silent = asyncio.Event()

        async def say_nothing(_reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            await silent.wait()
            writer.close()

        server = await asyncio.start_server(say_nothing, ADDRESS, 0)
        relay.port = server.sockets[0].getsockname()[1]
        try:
            with pytest.raises(MailError) as error:
                async with asyncio.timeout(WAIT_LIMIT):
                    await SmtpSender(settings_for(relay), timeout=SHORT).send(email_to(ADA))
        finally:
            # Also for a thread that would wait for ever.
            silent.set()
            server.close()

        assert error.value.is_transient

    @pytest.mark.parametrize(("reply", "is_transient"), [(UNKNOWN_USER, False), (TRY_LATER, True)])
    @pytest.mark.parametrize("others", [(), (BOB,)])
    async def test_a_recipient_that_is_refused(
        self, relay: Relay, reply: str, others: tuple[str, ...], *, is_transient: bool
    ) -> None:
        """The others get the message, and the error says as whom to try again; its text names nobody."""
        relay.refusals[ADA] = reply
        given = f"Ada <{ADA}>"
        error = await refused(relay, email_to(given, *others))

        assert (error.refused, error.is_transient) == ((given,), is_transient)
        assert [letter.recipients for letter in relay.letters] == ([[*others]] if others else [])
        assert "example.com" not in str(error)
        assert reply[:3] in str(error)

    async def test_a_relay_that_hangs_up_at_a_recipient(self, relay: Relay) -> None:
        """With 421 it takes the message for nobody, those included that it has not been asked about."""
        relay.refusals[BOB] = "421 4.7.0 too many messages"
        carol = "carol@example.com"

        error = await refused(relay, email_to(ADA, BOB, carol))

        assert (error.refused, error.is_transient) == ((ADA, BOB, carol), True)
        assert relay.letters == []

    async def test_one_recipient_for_good_and_one_for_now(self, relay: Relay) -> None:
        """Trying again makes sense while one of them may be taken later."""
        relay.refusals |= {ADA: UNKNOWN_USER, BOB: TRY_LATER}

        error = await refused(relay, email_to(ADA, BOB))

        assert (error.refused, error.is_transient) == ((ADA, BOB), True)

    def test_an_error_can_go_to_another_process(self) -> None:
        """As the result of a task that has failed: it is what it was."""
        error = MailError("no", is_transient=True, refused=[ADA])

        copy = pickle.loads(pickle.dumps(error))  # noqa: S301 - made in this line

        assert (str(copy), copy.is_transient, copy.refused) == ("no", True, (ADA,))

    async def test_a_farewell_that_goes_wrong(self, relay: Relay) -> None:
        """The relay has the message then: an error would have it sent twice."""
        relay.replies["quit"] = ""

        assert await sent(relay, email_to(ADA))

    async def test_the_log_names_nobody(self, relay: Relay, loguru_messages: list[str]) -> None:
        """It says that a message was sent, with the id by which the relay knows it."""
        letter = await sent(relay, email_to(ADA))

        (line,) = [line for line in loguru_messages if letter.message["Message-ID"] in line]
        assert ADA not in line
        assert SUBJECT not in line


class TestAfterCommit:
    """`after_commit` awaits a sender, so that no mail tells of what was rolled back."""

    async def test_it_is_sent_when_the_session_commits(self, session: KwikAsyncSession) -> None:
        """Not before, and not at all after a rollback."""
        sender: MailSender = MemorySender()
        lost, kept = email_to(ADA), email_to(BOB)

        await session.begin()
        after_commit(session, sender.send, lost)
        await session.rollback()
        after_commit(session, sender.send, kept)
        assert sender.sent == []
        await session.commit()

        assert sender.sent == [kept]

    @pytest.mark.parametrize("command", ["rcpt", "data"])
    async def test_a_failure_is_only_logged(
        self, session: KwikAsyncSession, relay: Relay, loguru_messages: list[str], command: str
    ) -> None:
        """The commit has happened. The log has the error, without the address that the relay quotes, and the text."""
        relay.replies[command] = UNKNOWN_USER
        after_commit(session, SmtpSender(settings_for(relay)).send, email_to(ADA))

        await session.commit()

        (line,) = [line for line in loguru_messages if "MailError" in line]
        assert ADA not in line
        assert TEXT not in line


class TestMailSettings:
    """The settings come from the environment, and a mistake in them stops the start."""

    def test_they_are_read_from_the_environment(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """With the prefix of kwik, and an encrypted connection unless they say otherwise."""
        for name, value in {"HOST": HOST, "FROM": FROM, "USER": USER, "PASSWORD": PASSWORD}.items():
            monkeypatch.setenv(f"KWIK_MAIL_{name}", value)

        settings = MailSettings()

        assert (settings.MAIL_HOST, settings.MAIL_FROM, settings.MAIL_USER) == (HOST, FROM, USER)
        assert settings.MAIL_SECURITY == "starttls"
        assert PASSWORD not in repr(settings)

    @pytest.mark.parametrize(
        ("security", "port"), [("starttls", STARTTLS_PORT), ("tls", TLS_PORT), ("none", PLAIN_PORT)]
    )
    def test_the_port_follows_from_the_security(self, security: str, port: int) -> None:
        """Each way has a port of its own, which counts unless another is given."""
        settings = {"MAIL_HOST": HOST, "MAIL_FROM": FROM, "MAIL_SECURITY": security}

        assert port == MailSettings(**settings).MAIL_PORT
        assert MailSettings(**settings, MAIL_PORT=1).MAIL_PORT == 1

    @pytest.mark.parametrize(
        ("changes", "message"),
        [
            ({"MAIL_USER": USER, "MAIL_PASSWORD": PASSWORD, "MAIL_SECURITY": "none"}, "in the clear"),
            ({"MAIL_USER": USER}, "MAIL_PASSWORD"),
            ({"MAIL_PASSWORD": PASSWORD}, "MAIL_USER"),
            ({"MAIL_FROM": "library"}, "MAIL_FROM"),
            ({"MAIL_FROM": f"{ADA}, {BOB}"}, "MAIL_FROM"),
            ({"MAIL_SECURITY": "ssl"}, "MAIL_SECURITY"),
            ({"MAIL_USER": USER, "MAIL_PASSWORD": f"{PASSWORD}é"}, "ASCII"),
        ],
    )
    def test_a_mistake_is_refused(self, changes: dict[str, str], message: str) -> None:
        """A password would be read on its way, and one half of a login would silently not be used."""
        with pytest.raises(ValidationError, match=message) as error:
            MailSettings(**{"MAIL_HOST": HOST, "MAIL_FROM": FROM} | changes)

        assert PASSWORD not in str(error.value)

    def test_they_can_be_part_of_those_of_the_application(self) -> None:
        """One class of settings derives from both, and hides the password as every other."""

        class AppSettings(BaseKwikSettings, MailSettings):
            pass

        settings = AppSettings(MAIL_HOST=HOST, MAIL_FROM=FROM, MAIL_USER=USER, MAIL_PASSWORD=PASSWORD)

        assert SmtpSender(settings)
        assert PASSWORD not in repr(settings)
