"""Emails to churches. Each is written once, as a few blocks, and goes out in
the Treasury style with a plain-text copy that says the same. One button at
most: the next step."""
from dataclasses import dataclass, field
from html import escape

from django.conf import settings
from django.core.mail import EmailMultiAlternatives

GREEN, NIGHT, BRASS = "#0b6b4f", "#0b1914", "#d79a35"
INK, SOFT, MUTED, LINE, GROUND = "#0f1c18", "#3a4a44", "#5d6c66", "#e5eae7", "#f3f5f4"
FONT = "-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,Helvetica,Arial,sans-serif"


@dataclass(frozen=True)
class Facts:
    """Label and value pairs, such as how to pay."""
    rows: tuple

    def __init__(self, rows):
        object.__setattr__(self, "rows", tuple((k, v) for k, v in rows if v))


@dataclass(frozen=True)
class Button:
    """The next step. ``note`` is said beside the link."""
    label: str
    url: str
    note: str = ""


@dataclass(frozen=True)
class Quote:
    """Somebody's own words."""
    text: str


@dataclass
class Letter:
    #: the outcome in a few words, set large at the top
    headline: str
    greeting: str
    blocks: list = field(default_factory=list)
    #: whose letter it is, at the top and the end
    sender: str = "Treasury"
    #: a quiet last line, such as who to ask
    footer: str = ""

    def text(self):
        parts = [f"{self.greeting},"]
        for b in self.blocks:
            if isinstance(b, Facts):
                parts.append("\n".join(f"{k}: {v}" for k, v in b.rows))
            elif isinstance(b, Button):
                parts.append(f"{b.label}{f' ({b.note})' if b.note else ''}:\n{b.url}")
            elif isinstance(b, Quote):
                parts.append(b.text)
            else:
                parts.append(b)
        parts.append(self.footer)
        parts.append(self.sender)
        return "\n\n".join(p for p in parts if p) + "\n"

    def html(self):
        body = "".join(_html_block(b) for b in self.blocks if b)
        foot = f'<p style="margin:0">{_br(self.footer)}</p>' if self.footer else ""
        return (
            f'<!doctype html><html lang="en"><head><meta charset="utf-8">'
            f'<meta name="viewport" content="width=device-width, initial-scale=1">'
            f'<meta name="color-scheme" content="light"><title>{escape(self.headline)}</title></head>'
            f'<body style="margin:0;padding:0;background:{GROUND}">'
            f'<table role="presentation" width="100%" cellpadding="0" cellspacing="0" '
            f'style="background:{GROUND}"><tr><td align="center" style="padding:24px 12px 32px">'
            f'<table role="presentation" width="100%" cellpadding="0" cellspacing="0" '
            f'style="max-width:560px;font-family:{FONT};text-align:left">'
            f'<tr><td style="background:{NIGHT};border-radius:14px 14px 0 0;'
            f'border-bottom:3px solid {BRASS};padding:16px 28px;color:#ffffff;font-size:15px;'
            f'font-weight:600">{escape(self.sender)}</td></tr>'
            f'<tr><td style="background:#ffffff;border:1px solid {LINE};border-top:0;'
            f'border-radius:0 0 14px 14px;padding:26px 28px 24px;color:{SOFT};font-size:15px;'
            f'line-height:1.55">'
            f'<h1 style="margin:0 0 16px;font-size:22px;line-height:1.25;font-weight:600;'
            f'color:{INK}">{escape(self.headline)}</h1>'
            f'<p style="margin:0 0 14px">{escape(self.greeting)},</p>{body}</td></tr>'
            f'<tr><td style="padding:16px 28px 0;color:{MUTED};font-size:13px;line-height:1.5">'
            f'{foot}</td></tr></table></td></tr></table></body></html>')

    def send(self, subject, to, *, attachments=(), from_email=None, reply_to=None):
        """Send it. Returns how many went; raises when the mail server does."""
        to = [a for a in to if a]
        if not to:
            return 0
        msg = EmailMultiAlternatives(
            " ".join(subject.split()), self.text(),
            from_email or getattr(settings, "DEFAULT_FROM_EMAIL", None), to, reply_to=reply_to)
        msg.attach_alternative(self.html(), "text/html")
        for name, content, mime in attachments:
            msg.attach(name, content, mime)
        return msg.send(fail_silently=False)


def _br(text):
    return escape(str(text)).replace("\n", "<br>")


def _html_block(b):
    if isinstance(b, Facts):
        rows = "".join(
            f'<tr><td style="padding:7px 16px 7px 0;color:{MUTED};font-size:14px;'
            f'vertical-align:top;white-space:nowrap">{escape(str(k))}</td>'
            f'<td style="padding:7px 0;color:{INK};font-size:14px;font-weight:600;'
            f'vertical-align:top;word-break:break-word;overflow-wrap:anywhere">{_br(v)}</td></tr>' for k, v in b.rows)
        return (f'<table role="presentation" cellpadding="0" cellspacing="0" width="100%" '
                f'style="margin:4px 0 18px;border-top:1px solid {LINE};'
                f'border-bottom:1px solid {LINE}">{rows}</table>') if rows else ""
    if isinstance(b, Button):
        url = escape(b.url, quote=True)
        note = f"{escape(b.note)}. " if b.note else ""
        return (f'<p style="margin:20px 0 12px"><a href="{url}" style="display:inline-block;'
                f'background:{GREEN};color:#ffffff;text-decoration:none;font-weight:600;'
                f'font-size:15px;padding:12px 22px;border-radius:9px">{escape(b.label)}</a></p>'
                f'<p style="margin:0 0 18px;color:{MUTED};font-size:12.5px;'
                f'word-break:break-all">{note[:1].upper() + note[1:]}Or open {url}</p>')
    if isinstance(b, Quote):
        return (f'<div style="margin:0 0 18px;padding:12px 16px;background:{GROUND};'
                f'border-left:3px solid {GREEN};border-radius:0 8px 8px 0;color:{INK}">'
                f'{_br(b.text)}</div>')
    return f'<p style="margin:0 0 14px">{_br(b)}</p>'


def church_url(church, path):
    """The address of a page at a church, or "" while it has no address."""
    dom = church.domains.using("control").order_by("-is_primary", "host").first()
    return f"https://{dom.host}{path}" if dom else ""
