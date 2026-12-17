# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Building and sending the operator's mail over SMTP.

build() makes the message from the operator's configuration (the recipient is the configured one,
never one a request names); send() delivers it and check() only connects and logs in. Every
failure is a MailError whose text says what happened and never holds the password.

Stdlib only.
"""
import re
import smtplib
import ssl
from email.message import EmailMessage
from email.utils import formataddr, formatdate, make_msgid

MAX_SUBJECT = 200
MAX_BODY = 60000
TIMEOUT_S = 30


class MailError(Exception):
    pass


class Unreachable(MailError):
    """The server could not be reached at all (as against refusing something)."""


def build(cfg, subject, html=None, text=None, session=None):
    if not isinstance(subject, str) or not subject.strip() or len(subject) > MAX_SUBJECT \
            or any(c in subject for c in "\r\n\0"):
        raise MailError("the subject must be one line of at most %d characters" % MAX_SUBJECT)
    for name, body in (("html", html), ("text", text)):
        if body is not None and (not isinstance(body, str) or len(body) > MAX_BODY):
            raise MailError("the %s body must be text of at most %d characters" % (name, MAX_BODY))
    if not html and not text:
        raise MailError("the message has no body")
    message = EmailMessage()
    message["From"] = (formataddr((cfg["from_name"], cfg["from"])) if cfg.get("from_name")
                       else cfg["from"])
    message["To"] = cfg["to"]
    message["Subject"] = subject
    message["Date"] = formatdate(localtime=True)
    message["Message-ID"] = make_msgid(domain=cfg["from"].split("@", 1)[1])
    if session:
        message["X-Nsight-Session"] = str(session)
    if html:
        message.set_content(text or _plain(html))
        message.add_alternative(html, subtype="html")
    else:
        message.set_content(text)
    return message


def _plain(html):
    """A readable plain-text part for a message that came as HTML alone."""
    text = re.sub(r"(?is)<(script|style).*?</\1>", "", html)
    text = re.sub(r"(?i)<br\s*/?>|</(p|div|tr|h[1-6]|li|table)>", "\n", text)
    text = re.sub(r"<[^>]+>", " ", text)
    text = re.sub(r"&nbsp;", " ", text)
    text = re.sub(r"[ \t]+", " ", text)
    return re.sub(r"\n\s*\n+", "\n\n", text).strip() or "(HTML message)"


def _connect(cfg, timeout):
    if cfg["security"] == "ssl":
        return smtplib.SMTP_SSL(cfg["host"], cfg["port"], timeout=timeout,
                                context=ssl.create_default_context())
    return smtplib.SMTP(cfg["host"], cfg["port"], timeout=timeout)


def _scrub(text, cfg):
    text = str(text)
    if cfg.get("password"):
        text = text.replace(cfg["password"], "***")
    return text


def _session(cfg, timeout):
    """(a connected, encrypted and logged-in client, the server's greeting)."""
    client = _connect(cfg, timeout)
    try:
        banner = client.ehlo()[1]
        if cfg["security"] == "starttls":
            client.starttls(context=ssl.create_default_context())
            client.ehlo()
        if cfg.get("user"):
            client.login(cfg["user"], cfg["password"])
        return client, banner
    except BaseException:
        try:
            client.close()
        except Exception:
            pass
        raise


def _error(e, cfg):
    """The MailError for `e`: Unreachable when the server never answered."""
    unreachable = isinstance(e, (OSError, smtplib.SMTPConnectError)) and not isinstance(e, ssl.SSLError)
    return (Unreachable if unreachable else MailError)(_explain(e, cfg))


def _explain(e, cfg):
    where = "%s:%d" % (cfg["host"], cfg["port"])
    if isinstance(e, smtplib.SMTPAuthenticationError):
        return "the mail server %s rejected the login (%s)" % (where, e.smtp_code)
    if isinstance(e, smtplib.SMTPRecipientsRefused):
        return "the mail server %s refused the recipient" % where
    if isinstance(e, smtplib.SMTPSenderRefused):
        return "the mail server %s refused the sender (%s)" % (where, e.smtp_code)
    if isinstance(e, smtplib.SMTPNotSupportedError):
        return "the mail server %s does not support STARTTLS or the login the configuration asks for" % where
    if isinstance(e, ssl.SSLError):
        return "the TLS connection to %s failed: %s" % (where, _scrub(e, cfg))
    if isinstance(e, smtplib.SMTPResponseException):
        return "the mail server %s answered %s: %s" % (
            where, e.smtp_code, _scrub(e.smtp_error.decode(errors="replace")
                                       if isinstance(e.smtp_error, bytes) else e.smtp_error, cfg)[:200])
    if isinstance(e, (OSError, smtplib.SMTPException)):
        return "could not reach %s: %s" % (where, _scrub(e, cfg)[:200])
    return "%s: %s" % (type(e).__name__, _scrub(e, cfg)[:200])


def send(cfg, message, timeout=TIMEOUT_S):
    client = None
    try:
        client, _ = _session(cfg, timeout)
        client.send_message(message)
    except MailError:
        raise
    except Exception as e:
        if client is not None:
            try:
                client.close()
            except Exception:
                pass
        raise _error(e, cfg) from None
    try:  # the server has the message: a QUIT it drops is not a failure
        client.quit()
    except Exception:
        try:
            client.close()
        except Exception:
            pass


def check(cfg, timeout=TIMEOUT_S):
    """Connect, encrypt and log in as a message would, and send nothing. The server's greeting."""
    client = None
    try:
        client, banner = _session(cfg, timeout)
        client.noop()
        client.quit()
        return "%s: %s" % (cfg["host"], banner.decode(errors="replace").splitlines()[0])
    except Exception as e:
        if client is not None:
            try:
                client.close()
            except Exception:
                pass
        raise _error(e, cfg) from None
