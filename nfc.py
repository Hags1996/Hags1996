"""NFC-отметка прихода: постоянная метка филиала. Только стандартная библиотека.

Мини-приложение Telegram не читает NFC, поэтому на метке — обычная ссылка
https://t.me/<бот>?start=nfc_<код филиала>_<подпись>. Телефон сам читает метку и открывает
ссылку, бот получает «/start nfc_…» и даёт кнопку мини-приложения «✅ Подтвердить приход».

Подпись = первые SIG_LEN символов HMAC-SHA256(QR_SECRET_KEY, "nfc:" + код филиала).
Она не меняется со временем: ссылку можно скопировать, поэтому место отметки
сверяется с точкой филиала (geo.py), а телефон — с привязанным (db.bind_device).
В ссылке только код филиала и подпись — без имён, ролей и ID.
"""
import hashlib
import hmac
import re

START_PREFIX = "nfc_"      # параметр /start для NFC-метки
SIG_LEN = 10               # символов hex (40 бит), как код QR

_PAYLOAD_RE = re.compile(r"nfc_([a-z0-9]{1,20})_([0-9a-f]{%d})" % SIG_LEN)


def make_sig(secret: str, branch_code: str) -> str:
    """Постоянная подпись метки филиала."""
    return hmac.new(secret.encode(), f"nfc:{branch_code}".encode(), hashlib.sha256).hexdigest()[:SIG_LEN]


def make_payload(secret: str, branch_code: str) -> str:
    """Параметр start для метки: nfc_<филиал>_<подпись>."""
    return f"{START_PREFIX}{branch_code}_{make_sig(secret, branch_code)}"


def parse_payload(payload) -> tuple[str, str] | None:
    """«nfc_abaya_0123456789» → («abaya», «0123456789»); None — плохой формат."""
    m = _PAYLOAD_RE.fullmatch(payload) if isinstance(payload, str) else None
    return m.groups() if m else None


def verify(secret: str, branch_code: str, sig: str) -> bool:
    """Подпись верна для этого филиала (сравнение за постоянное время)."""
    return hmac.compare_digest(make_sig(secret, branch_code), sig)
