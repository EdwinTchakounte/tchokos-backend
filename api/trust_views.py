"""« Vérifié Tchokos » : ce numéro ou ce lien est-il vraiment à Tchokos ?"""
from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from rest_framework import status
from rest_framework.decorators import api_view, permission_classes, throttle_classes
from rest_framework.response import Response

from accounts.permissions import IsAdminRole
from trust.models import ChannelReport, OfficialChannel
from trust.normalize import normalize
from trust.services import check, official_channels

from .throttles import PublicFormThrottle, VerifyThrottle

UNREADABLE = "Indiquez un numéro de téléphone ou l'adresse complète d'une page."


@api_view(["GET"])
@throttle_classes([VerifyThrottle])
def verify(request):
    """Sans ?q= : la liste officielle. Avec ?q= : le verdict."""
    query = request.query_params.get("q")
    if query is None:
        return Response([{k: c[k] for k in ("label", "value", "kind")} for c in official_channels()])
    result = check(query)
    if result is None:
        return Response({"detail": UNREADABLE}, status=status.HTTP_400_BAD_REQUEST)
    return Response(result)


@api_view(["POST"])
@throttle_classes([PublicFormThrottle])
def report(request):
    value = str(request.data.get("value") or "").strip()
    kind, key = normalize(value)
    if not kind:
        return Response({"detail": UNREADABLE}, status=status.HTTP_400_BAD_REQUEST)
    ChannelReport.objects.create(
        value=value, key=key,
        comment=str(request.data.get("comment") or "").strip()[:1000],
        phone=str(request.data.get("phone") or "").strip()[:30],
    )
    return Response({"detail": "Merci. L'équipe Tchokos va vérifier."}, status=status.HTTP_201_CREATED)


# ---- Administration ----

def _channel(c):
    return {"id": c.id, "label": c.label, "value": c.value}


def _report(r):
    return {
        "id": r.id, "value": r.value, "comment": r.comment, "phone": r.phone,
        "status": r.status, "status_display": r.get_status_display(),
        "created_at": r.created_at.isoformat(),
    }


@api_view(["GET", "POST"])
@permission_classes([IsAdminRole])
def admin_channels(request):
    if request.method == "POST":
        channel = OfficialChannel(
            label=str(request.data.get("label") or "").strip(),
            value=str(request.data.get("value") or "").strip(),
        )
        try:
            channel.full_clean()
            with transaction.atomic():
                channel.save()
        except ValidationError as exc:
            return Response({"detail": " ".join(exc.messages)}, status=status.HTTP_400_BAD_REQUEST)
        except IntegrityError:
            return Response({"detail": "Ce canal est déjà dans la liste."}, status=status.HTTP_400_BAD_REQUEST)
        return Response(_channel(channel), status=status.HTTP_201_CREATED)
    added = list(OfficialChannel.objects.all())
    keys = {c.key for c in added}
    return Response({
        "from_settings": [
            {"label": c["label"], "value": c["value"]} for c in official_channels() if c["key"] not in keys
        ],
        "added": [_channel(c) for c in added],
        "reports": [_report(r) for r in ChannelReport.objects.all()[:200]],
    })


@api_view(["DELETE"])
@permission_classes([IsAdminRole])
def admin_channel_detail(request, pk):
    OfficialChannel.objects.filter(pk=pk).delete()
    return Response(status=status.HTTP_204_NO_CONTENT)


@api_view(["PATCH"])
@permission_classes([IsAdminRole])
def admin_report_detail(request, pk):
    report = ChannelReport.objects.filter(pk=pk).first()
    if not report:
        return Response({"detail": "Signalement introuvable."}, status=status.HTTP_404_NOT_FOUND)
    if request.data.get("status") not in ChannelReport.Status.values:
        return Response({"detail": "Statut invalide."}, status=status.HTTP_400_BAD_REQUEST)
    report.status = request.data["status"]
    report.save(update_fields=["status"])
    return Response(_report(report))
