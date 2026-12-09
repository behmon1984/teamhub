"""One HTML layout for every email: table based, inline CSS only, dark theme.

No external CSS, JS, fonts or images other than the optional operator-supplied logo
(``Settings.email_logo_url``). Every interpolated value goes through ``html.escape``.
"""

from __future__ import annotations

from html import escape

from app.config import Locale
from app.i18n import is_rtl, t

PAGE_BG = "#071A14"
CARD_BG = "#0C2620"
CARD_BORDER = "rgba(158,211,122,0.28)"
TEXT = "#F3F5E8"
TEXT_SECONDARY = "#A9BDB1"
TEXT_MUTED = "#6F8A7D"
BRAND = "#9ED37A"
BRAND_DEEP = "#5FA04B"

_FONT_LTR = "-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,Helvetica,Arial,sans-serif"
_FONT_FA = "Tahoma,Vazirmatn,Arial,sans-serif"
_MONO = "'SFMono-Regular',Menlo,Consolas,'Liberation Mono','Courier New',monospace"
PRODUCT_NAME = "TeamHub"


def _font(locale: Locale) -> str:
    return _FONT_FA if is_rtl(locale) else _FONT_LTR


def _align(locale: Locale) -> str:
    return "right" if is_rtl(locale) else "left"


def _safe_url(url: str | None) -> str | None:
    """Only http(s) URLs may become an ``href``/``src``; anything else is dropped."""
    if url and url.strip().lower().startswith(("https://", "http://")):
        return url.strip()
    return None


def heading(text: str, locale: Locale) -> str:
    return (
        f'<h1 style="margin:0 0 12px 0;font-size:20px;line-height:28px;font-weight:700;'
        f'color:{TEXT};font-family:{_font(locale)};text-align:{_align(locale)}">'
        f"{escape(text)}</h1>"
    )


def paragraph(text: str, locale: Locale, *, muted: bool = False) -> str:
    color = TEXT_MUTED if muted else TEXT_SECONDARY
    size = 13 if muted else 15
    body = escape(text).replace("\n", "<br>")
    return (
        f'<p style="margin:0 0 16px 0;font-size:{size}px;line-height:{size + 10}px;'
        f'color:{color};font-family:{_font(locale)};text-align:{_align(locale)}">{body}</p>'
    )


def link_line(url: str, locale: Locale) -> str:
    safe = escape(url, quote=True)
    return (
        f'<p style="margin:0 0 16px 0;font-size:14px;line-height:22px;word-break:break-all;'
        f'font-family:{_font(locale)};text-align:{_align(locale)}">'
        f'<a href="{safe}" style="color:{BRAND};text-decoration:underline">{safe}</a></p>'
    )


def code_box(code: str) -> str:
    """A bordered box with the code as ONE selectable string, in ASCII, left-to-right."""
    return (
        '<table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" '
        'style="margin:8px 0 20px 0"><tr>'
        f'<td align="center" bgcolor="{PAGE_BG}" style="background-color:{PAGE_BG};'
        f'border:2px solid {BRAND};border-radius:10px;padding:16px 8px">'
        f'<span dir="ltr" style="display:inline-block;font-family:{_MONO};font-size:32px;'
        f"line-height:40px;font-weight:700;letter-spacing:8px;color:{BRAND};"
        f'unicode-bidi:isolate;direction:ltr;text-indent:8px">{escape(code)}</span>'
        "</td></tr></table>"
    )


def layout(
    *,
    title: str,
    body_html: str,
    locale: Locale,
    logo_url: str | None = None,
    preheader: str = "",
) -> str:
    """A complete HTML document. ``body_html`` must already be escaped (use the helpers)."""
    rtl = is_rtl(locale)
    direction, lang, align = ("rtl", "fa", "right") if rtl else ("ltr", "en", "left")
    font = _font(locale)
    logo = _safe_url(logo_url)
    logo_html = (
        f'<img src="{escape(logo, quote=True)}" alt="" height="32" '
        'style="display:inline-block;height:32px;width:auto;border:0;vertical-align:middle;'
        'margin:0 8px">'
        if logo
        else ""
    )
    pre = (
        f'<div style="display:none;max-height:0;overflow:hidden;opacity:0;color:{PAGE_BG}">'
        f"{escape(preheader)}</div>"
        if preheader
        else ""
    )
    footer = escape(t("email.footer", locale))
    return (
        "<!DOCTYPE html>\n"
        f'<html lang="{lang}" dir="{direction}" xmlns="http://www.w3.org/1999/xhtml">\n'
        "<head>\n"
        '<meta charset="utf-8">\n'
        '<meta name="viewport" content="width=device-width, initial-scale=1">\n'
        '<meta http-equiv="X-UA-Compatible" content="IE=edge">\n'
        '<meta name="color-scheme" content="dark">\n'
        '<meta name="supported-color-schemes" content="dark">\n'
        f"<title>{escape(title)}</title>\n"
        "</head>\n"
        f'<body bgcolor="{PAGE_BG}" style="margin:0;padding:0;background-color:{PAGE_BG};'
        f'color:{TEXT};color-scheme:dark">\n'
        f"{pre}"
        f'<table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" '
        f'bgcolor="{PAGE_BG}" style="background-color:{PAGE_BG}"><tr>'
        f'<td align="center" style="padding:24px 12px">'
        '<table role="presentation" width="480" cellpadding="0" cellspacing="0" border="0" '
        'style="width:100%;max-width:480px">'
        f'<tr><td align="center" style="padding:0 0 16px 0;font-family:{font};">'
        f"{logo_html}"
        f'<span style="font-size:22px;line-height:32px;font-weight:700;color:{BRAND};'
        f'vertical-align:middle;font-family:{_FONT_LTR}">{PRODUCT_NAME}</span>'
        "</td></tr>"
        f'<tr><td bgcolor="{CARD_BG}" align="{align}" style="background-color:{CARD_BG};'
        f"border:1px solid {CARD_BORDER};border-radius:14px;padding:28px 24px;"
        f'border-top:3px solid {BRAND_DEEP};text-align:{align};font-family:{font}">'
        f"{body_html}"
        "</td></tr>"
        f'<tr><td align="center" style="padding:16px 8px 0 8px;font-size:12px;line-height:18px;'
        f'color:{TEXT_MUTED};font-family:{font}">{footer}</td></tr>'
        "</table></td></tr></table>\n"
        "</body>\n</html>\n"
    )


def render_otp_html(*, code: str, minutes: int, locale: Locale, logo_url: str | None = None) -> str:
    key = "email.otp.expiry_one" if minutes == 1 else "email.otp.expiry_other"
    title = t("email.otp.title", locale)
    body = (
        heading(title, locale)
        + paragraph(t("email.otp.intro", locale), locale)
        + code_box(code)
        + paragraph(t(key, locale, minutes=minutes), locale)
        + paragraph(t("email.otp.ignore", locale), locale, muted=True)
    )
    return layout(
        title=title,
        body_html=body,
        locale=locale,
        logo_url=logo_url,
        preheader=t("email.otp.intro", locale),
    )


def render_notification_html(
    *, title: str, body: str, link: str | None, locale: Locale, logo_url: str | None = None
) -> str:
    parts = [heading(title, locale)]
    if body:
        parts.append(paragraph(body, locale))
    safe_link = _safe_url(link)
    if safe_link:
        parts.append(link_line(safe_link, locale))
    return layout(
        title=title, body_html="".join(parts), locale=locale, logo_url=logo_url, preheader=body[:90]
    )
