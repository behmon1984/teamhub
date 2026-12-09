"""Message catalogue for the texts the server writes for end users.

The language is server-wide (``Settings.locale``). Every key lives in ``EN``; ``FA`` mirrors it
and falls back to English. API error messages are developer-facing and are not listed here.
"""

from __future__ import annotations

from app.config import Locale

_RETRY_EN = "You can try again."
_RETRY_FA = "می‌توانید دوباره تلاش کنید."

EN: dict[str, str] = {
    "someone": "Someone",
    "notify.by": "by {who}",
    "notify.mention.title": "{who} mentioned you",
    "notify.assigned.title": "“{title}” was assigned to you",
    "notify.handover.title": "Handoff note for “{title}”",
    "notify.handover.voice": "Voice note attached",
    "notify.status.title": "Status of “{title}” changed",
    "notify.status.new_state": " — new status: {state}",
    "notify.comment.title": "New comment on “{title}”",
    "notify.comment.attachment_only": "Attachment / voice note",
    "notify.bug.title": "New bug: “{title}”",
    "notify.bug.body": "Reported by {who}",
    "voice_failed.title": "Voice-to-text failed",
    "voice_failed.default": f"Something went wrong during voice-to-text. {_RETRY_EN}",
    "voice_failed.stt_timeout": f"Voice-to-text took too long. {_RETRY_EN}",
    "voice_failed.stt_unavailable": f"The voice-to-text service was unavailable. {_RETRY_EN}",
    "voice_failed.audio_unreadable": f"The audio file could not be read. {_RETRY_EN}",
    "voice_failed.audio_too_large": f"The audio file was too large. {_RETRY_EN}",
    "voice_failed.audio_gone": f"The audio file is no longer available. {_RETRY_EN}",
    "email.otp.subject": "Your TeamHub sign-in code",
    "email.otp.body_one": (
        "Your TeamHub sign-in code is: {code}\n\n"
        "It expires in {minutes} minute.\n"
        "If you did not ask for it, you can ignore this email.\n"
    ),
    "email.otp.body_other": (
        "Your TeamHub sign-in code is: {code}\n\n"
        "It expires in {minutes} minutes.\n"
        "If you did not ask for it, you can ignore this email.\n"
    ),
    "email.footer": "Sent by TeamHub",
    "email.otp.title": "Your sign-in code",
    "email.otp.intro": "Use this code to sign in to TeamHub.",
    "email.otp.expiry_one": "This code is valid for {minutes} minute.",
    "email.otp.expiry_other": "This code is valid for {minutes} minutes.",
    "email.otp.ignore": "If you did not ask for it, you can ignore this email.",
}

_OTP_BODY_FA = (
    "کد ورود شما به TeamHub: {code}\n\n"
    "این کد تا {minutes} دقیقه معتبر است.\n"
    "اگر این کد را درخواست نکرده‌اید، این ایمیل را نادیده بگیرید.\n"
)

FA: dict[str, str] = {
    "someone": "کسی",
    "notify.by": "توسط {who}",
    "notify.mention.title": "{who} شما را منشن کرد",
    "notify.assigned.title": "«{title}» به شما واگذار شد",
    "notify.handover.title": "یادداشت تحویل برای «{title}»",
    "notify.handover.voice": "voice note attached (یادداشت صوتی پیوست شد)",
    "notify.status.title": "وضعیت «{title}» تغییر کرد",
    "notify.status.new_state": " — وضعیت جدید: {state}",
    "notify.comment.title": "دیدگاه جدید روی «{title}»",
    "notify.comment.attachment_only": "پیوست / یادداشت صوتی",
    "notify.bug.title": "باگ جدید: «{title}»",
    "notify.bug.body": "گزارش از {who}",
    "voice_failed.title": "تبدیل صدا به متن انجام نشد",
    "voice_failed.default": f"تبدیل صدا به متن با خطا روبه‌رو شد. {_RETRY_FA}",
    "voice_failed.stt_timeout": f"تبدیل صدا به متن بیش از حد طول کشید. {_RETRY_FA}",
    "voice_failed.stt_unavailable": f"سرویس تبدیل صدا به متن در دسترس نبود. {_RETRY_FA}",
    "voice_failed.audio_unreadable": f"فایل صوتی خوانده نشد. {_RETRY_FA}",
    "voice_failed.audio_too_large": f"فایل صوتی بیش از حد بزرگ بود. {_RETRY_FA}",
    "voice_failed.audio_gone": f"فایل صوتی دیگر در دسترس نیست. {_RETRY_FA}",
    "email.otp.subject": "کد ورود شما به TeamHub",
    "email.otp.body_one": _OTP_BODY_FA,
    "email.otp.body_other": _OTP_BODY_FA,
    "email.footer": "ارسال‌شده توسط TeamHub",
    "email.otp.title": "کد ورود شما",
    "email.otp.intro": "برای ورود به TeamHub از این کد استفاده کنید.",
    "email.otp.expiry_one": "این کد تا {minutes} دقیقه معتبر است.",
    "email.otp.expiry_other": "این کد تا {minutes} دقیقه معتبر است.",
    "email.otp.ignore": "اگر این کد را درخواست نکرده‌اید، این ایمیل را نادیده بگیرید.",
}

_RTL: frozenset[Locale] = frozenset({"fa"})


def t(key: str, locale: Locale, /, **params: object) -> str:
    """The text for ``key`` in ``locale``. An unknown key raises ``KeyError``."""
    template = FA.get(key) if locale == "fa" else None
    if template is None:
        template = EN[key]
    return template.format(**params)


def is_rtl(locale: Locale) -> bool:
    return locale in _RTL
