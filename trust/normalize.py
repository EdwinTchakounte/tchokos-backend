"""Met un numéro ou un lien sous une forme unique, pour comparer ce qui est comparable."""
import re
from urllib.parse import parse_qs, urlsplit

_HOSTS = {
    "facebook.com": "facebook", "fb.com": "facebook", "tiktok.com": "tiktok",
    "instagram.com": "instagram",
}


def phone_key(value: str) -> str:
    """« +237 6 88 09 47 67 » → « 688094767 ». Vide si ce n'est pas un numéro."""
    if re.search(r"[^\d\s().+\-]", value or ""):
        return ""
    digits = re.sub(r"\D", "", value or "")
    if digits.startswith("00"):
        digits = digits[2:]
    if len(digits) == 12 and digits.startswith("237"):
        digits = digits[3:]
    return digits if 8 <= len(digits) <= 15 else ""


def normalize(value: str) -> tuple[str, str]:
    """Retourne (type, clé) ; type parmi phone, link, handle, ou ("", "") si illisible."""
    value = (value or "").strip()
    if not value or len(value) > 300:
        return "", ""
    if key := phone_key(value):
        return "phone", key
    if re.fullmatch(r"@[\w.\-]{2,60}", value):
        return "handle", value.lower()
    if " " in value or "." not in value:
        return "", ""
    try:
        parts = urlsplit(value if "://" in value else f"https://{value}")
        host = (parts.hostname or "").lower()
    except ValueError:
        return "", ""
    # « https://tchokos-sarl.com@pirate.com » mène à pirate.com : hostname le voit.
    if not re.fullmatch(r"[a-z0-9.\-]+\.[a-z]{2,}", host):
        return "", ""
    host = re.sub(r"^(www|m|web|fr-fr|vm|vt)\.", "", host)
    if host in ("wa.me", "api.whatsapp.com"):
        number = parts.path.strip("/") if host == "wa.me" else parse_qs(parts.query).get("phone", [""])[0]
        key = phone_key(number)
        return ("phone", key) if key else ("link", f"{host}{parts.path.rstrip('/').lower()}")
    path = parts.path.rstrip("/").lower()
    if host in _HOSTS:
        if path == "/profile.php":
            path += "?id=" + parse_qs(parts.query).get("id", [""])[0]
        elif host in ("tiktok.com", "instagram.com"):
            path = "/" + path.strip("/").split("/")[0]  # le compte, pas une vidéo précise
        return "link", ("facebook.com" if host == "fb.com" else host) + path
    # Pour un site, c'est le domaine qui compte.
    return "link", host


def handle_of(key: str) -> str:
    """« tiktok.com/@tchokos » → « @tchokos »."""
    host, _, path = key.partition("/")
    return "@" + path.lstrip("@") if host in _HOSTS and path and "?" not in path else ""
