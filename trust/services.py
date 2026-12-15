from siteconfig.models import BrandSettings
from vendors.models import Vendor

from .models import ChannelReport, OfficialChannel
from .normalize import handle_of, normalize


def official_channels() -> list[dict]:
    """Canaux officiels : ceux des réglages du site, puis ceux ajoutés par l'équipe."""
    brand = BrandSettings.load()
    rows = [
        ("WhatsApp commandes", brand.whatsapp_number),
        ("WhatsApp arrivages", brand.whatsapp_arrivages),
        ("Téléphone", brand.phone),
        ("TikTok", brand.tiktok_url),
        ("Facebook", brand.facebook_url),
        ("Instagram", brand.instagram_url),
    ]
    rows += list(OfficialChannel.objects.values_list("label", "value"))
    seen, out = set(), []
    for label, value in rows:
        kind, key = normalize(value)
        if kind and key not in seen:
            seen.add(key)
            out.append({"label": label, "value": value, "kind": kind, "key": key})
    return out


def check(query: str) -> dict | None:
    """Réponse publique pour un numéro ou un lien ; None si la saisie est illisible."""
    kind, key = normalize(query)
    if not kind:
        return None
    for channel in official_channels():
        same = channel["key"] == key if kind != "handle" else handle_of(channel["key"]) == key
        if same:
            return {
                "status": "official", "label": channel["label"], "value": channel["value"],
                # Un « @nom » peut exister ailleurs en faux : on donne le vrai lien.
                "only_there": kind == "handle",
            }
    if kind == "phone":
        for shop in Vendor.objects.public():
            if normalize(shop.phone)[1] == key:
                return {"status": "reseller", "label": shop.shop_name, "city": shop.city, "code": shop.code}
    if ChannelReport.objects.filter(key=key, status=ChannelReport.Status.CONFIRMED).exists():
        return {"status": "fake"}
    return {"status": "unknown"}
