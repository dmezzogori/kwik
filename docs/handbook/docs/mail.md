---
title: Mail
description: Sending e-mail over SMTP, after the commit, and testing what was sent
---

# Mail

`kwik.mail` sends an e-mail through an SMTP server. It has no templates, no queue and no second attempts: you give it the texts, and it says whether the server has taken them. Kwik itself sends nothing.

```python
from kwik.mail import Attachment, Email, MailSettings, SmtpSender

sender = SmtpSender(MailSettings())
await sender.send(
    Email(
        to="Ada <ada@example.com>",
        subject="Your invoice",
        text="It is attached.",
        html="<p>It is attached.</p>",  # another form of the text
        attachments=[Attachment(filename="invoice.pdf", content=pdf, mime_type="application/pdf")],
        reply_to="billing@example.com",
    )
)
```

Only `to`, `subject` and `text` are required. `to` takes a list as well, and each recipient sees the others: send an e-mail to each where they should not.

`Email` and `Attachment` look at what they get when they are made. They raise `ValueError` for what is not exactly one address, such as one with a comma or a line break in it, for a type that is none, and for a text with half a character. If the name before the address comes from somebody else, write it with `email.utils.formataddr((user.name, user.email))`, which quotes it. A line break in the subject or in the name of a file becomes a space.

## Settings {#settings}

| Variable | Default | Meaning |
|---|---|---|
| `KWIK_MAIL_HOST` | | The mail server. |
| `KWIK_MAIL_FROM` | | The sender of every message, `billing@example.com` or `Billing <billing@example.com>`. |
| `KWIK_MAIL_SECURITY` | `starttls` | `starttls` begins in the clear and is encrypted before anything is sent, `tls` is encrypted from the start, `none` is not encrypted. |
| `KWIK_MAIL_PORT` | 587, 465 or 25 | The port. The default is the usual one for `starttls`, `tls` and `none`. |
| `KWIK_MAIL_USER`, `KWIK_MAIL_PASSWORD` | | The login, if the server asks for one. |

With `starttls` and `tls` the certificate of the server has to be valid for the host, and a server that offers no encryption gets nothing. A password together with `none` is refused when the settings are read, since others could read it on its way, and so is a login with characters that are not ASCII.

`MailSettings` stands alone, or is part of the settings of your application, which then does not start without a mail server:

```python
from kwik.mail import MailSettings
from kwik.settings import BaseKwikSettings


class AppSettings(BaseKwikSettings, MailSettings): ...
```

If you give this class to [`use_settings`](writing-endpoints.md#use-settings), `SmtpSender()` needs no argument, and can be made once for a module. It reads the settings at each e-mail: in a request those of the application that serves it. A class without the fields of `MailSettings` is a `TypeError` when the sender is made, or at the first e-mail if `use_settings` got a function that has not run yet.

## In an endpoint {#endpoint}

Let a dependency give the sender, so that a test can replace it. To make one costs nothing: each `send` opens a connection of its own.

```python
from typing import Annotated

from fastapi import Depends
from kwik.dependencies import get_settings
from kwik.mail import MailSender, SmtpSender


async def get_mail_sender(settings: Annotated[AppSettings, Depends(get_settings)]) -> MailSender:
    return SmtpSender(settings)


Mail = Annotated[MailSender, Depends(get_mail_sender)]
```

With `use_settings` the function has no parameter and returns `SmtpSender()`.

Send with [`after_commit`](database.md#after-commit), so that no mail tells of what was rolled back:

```python
@orders_router.post("/", response_model=OrderProfile, dependencies=(has_permission(OrderPermissions.create),))
async def create_order(order_in: OrderDefinition, context: UserContext, mail: Mail) -> Order:
    order = await crud_orders.create(obj_in=order_in, context=context)
    text = f"We have your order {order.id}."
    after_commit(context.session, mail.send, Email(to=context.user.email, subject="Your order", text=text))
    return order
```

The response waits until the server has taken the message, and an error is only logged: the client is not told. While the server does not answer, each such request waits for the `timeout` of the sender, and holds one of the 40 threads that all blocking calls share. Where a message must not get lost, save what is to be sent in the same transaction, and let a [task](database.md#tasks-and-scripts) send it.

A route that sends mail for anybody who asks needs a limit. For a forgotten password Kwik has the route and the limit, and you write the mail: see [A forgotten password](authentication.md#reset-link).

## When it fails {#errors}

`send` raises a `MailError`. `is_transient` says whether trying again later makes sense: it does if the server was not there or has answered with a code from 400 to 499, and it does not after a code from 500 on, a certificate that is not valid, or a server without encryption.

The server may take a message for one recipient and refuse another. Then `refused` has those who did not get it, and the others have it, so send it again to `refused` alone. When `refused` is empty, nobody has got it:

```python
from dataclasses import replace

from kwik.mail import MailError


async def send_or_keep(mail: MailSender, email: Email) -> Email | None:
    """Return what to send later, if anything."""
    try:
        await mail.send(email)
    except MailError as error:
        if error.is_transient:
            return replace(email, to=error.refused or email.to)
        raise
    return None
```

That `send` returns means that the server has the message, and not that it arrives. The `timeout` of `SmtpSender` is how many seconds it waits each time that the server says nothing, 10 unless you say otherwise; there is no limit for the whole.

The text of the error has the code of the server, and no address. The log has one line for each message that was sent, with its id and the number of recipients. The texts and the attachments of an `Email` are not in its `repr` either, because a text may have a link that is a secret.

## A sender of your own {#own-sender}

What has an `async def send(self, email: Email) -> None` is a `MailSender`, for example one that calls the API of a provider. Raise a `MailError` from it, so that code which looks at `is_transient` works with it too.

## Testing {#testing}

`MemorySender` keeps what it is given in `sent`:

```python
import pytest
from kwik.mail import MemorySender
from kwik.testing import IdentityAwareTestClient


@pytest.fixture
def outbox(kwik_app):
    sender = MemorySender()

    async def get_outbox() -> MemorySender:
        return sender

    kwik_app.app.dependency_overrides[get_mail_sender] = get_outbox
    yield sender
    del kwik_app.app.dependency_overrides[get_mail_sender]


async def test_an_order_is_confirmed(client, regular_user, outbox):
    await IdentityAwareTestClient(client).post_as(regular_user, "/api/v1/orders/", json={"item": "book"})

    (email,) = outbox.sent
    assert email.to == regular_user.email
```
