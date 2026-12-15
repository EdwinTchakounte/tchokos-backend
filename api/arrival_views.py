"""« Arrivage du jour » : liste publique, réservation par acompte, gestion."""
import json

from django.core.exceptions import ValidationError
from django.db import transaction
from rest_framework import serializers, status
from rest_framework.decorators import api_view, permission_classes, throttle_classes
from rest_framework.response import Response

from accounts.permissions import IsAdminRole
from arrivals.models import Arrival, ArrivalSize, Reservation
from arrivals.services import SoldOut
from arrivals.services import reserve as reserve_size
from orders.models import Order
from payments.providers.tara import TaraProvider
from trust.normalize import phone_key

from .throttles import PublicFormThrottle

MAX_VIDEO = 40 * 1024 * 1024
MAX_PHOTO = 8 * 1024 * 1024


def _url(request, f):
    return request.build_absolute_uri(f.url) if f else None


def _dict(request, a: Arrival, *, admin=False):
    data = {
        "id": a.id, "title": a.title, "description": a.description,
        "price": int(a.price), "deposit": int(a.deposit), "pickup_days": a.pickup_days,
        "video": _url(request, a.video), "poster": _url(request, a.poster),
        "created_at": a.created_at.isoformat(),
        "sizes": [
            {"id": s.id, "label": s.label, "remaining": s.remaining, **({"quantity": s.quantity} if admin else {})}
            for s in a.sizes.all()
        ],
    }
    if admin:
        data["is_active"] = a.is_active
    return data


@api_view(["GET"])
def arrivals(request):
    rows = Arrival.objects.filter(is_active=True).prefetch_related("sizes")[:20]
    return Response([_dict(request, a) for a in rows])


class ReserveSerializer(serializers.Serializer):
    size_id = serializers.IntegerField()
    name = serializers.CharField(max_length=150)
    phone = serializers.CharField(max_length=30)
    email = serializers.EmailField(required=False, allow_blank=True)

    def validate_phone(self, value):
        key = phone_key(value)
        if not (len(key) == 9 and key.startswith("6")):
            raise serializers.ValidationError(
                "Indiquez un numéro MTN ou Orange du Cameroun à 9 chiffres, commençant par 6."
            )
        return key


@api_view(["POST"])
@throttle_classes([PublicFormThrottle])
def reserve(request):
    form = ReserveSerializer(data=request.data)
    form.is_valid(raise_exception=True)
    data = form.validated_data
    try:
        reservation, payment = reserve_size(
            data["size_id"], name=data["name"], phone=data["phone"], email=data.get("email", ""),
            user=request.user if request.user.is_authenticated else None,
        )
    except ArrivalSize.DoesNotExist:
        return Response({"detail": "Cet arrivage n'est plus en ligne."}, status=status.HTTP_404_NOT_FOUND)
    except SoldOut:
        return Response({"detail": "Cette taille vient de partir. Choisissez-en une autre."},
                        status=status.HTTP_409_CONFLICT)
    return Response({
        "reference": reservation.order.reference,
        "deposit": int(payment.montant),
        "balance": int(reservation.order.grand_total - payment.montant),
        "payment_status": payment.statut,
        "payment_is_stub": TaraProvider()._mock_mode,
        "hold_until": reservation.expires_at.isoformat(),
    }, status=status.HTTP_201_CREATED)


# ---- Administration ----

def _int(value, label, low=0):
    try:
        number = int(str(value).strip())
    except (TypeError, ValueError):
        raise ValidationError(f"{label} : indiquez un nombre.")
    if number < low:
        raise ValidationError(f"{label} : minimum {low}.")
    return number


def _apply(arrival: Arrival, request):
    """Applique le formulaire (création ou modification). Lève ValidationError."""
    d = request.data
    if "title" in d or arrival.pk is None:
        arrival.title = str(d.get("title") or "").strip()
        if not arrival.title:
            raise ValidationError("Le titre est obligatoire.")
    if "description" in d:
        arrival.description = str(d["description"] or "").strip()
    if "price" in d or arrival.pk is None:
        arrival.price = _int(d.get("price"), "Prix", 1)
    if "deposit" in d or arrival.pk is None:
        arrival.deposit = _int(d.get("deposit"), "Acompte", 100)
    if arrival.deposit > arrival.price:
        raise ValidationError("L'acompte ne peut pas dépasser le prix.")
    if "pickup_days" in d:
        arrival.pickup_days = _int(d["pickup_days"], "Jours de garde", 1)
    if "is_active" in d:
        arrival.is_active = str(d["is_active"]).lower() in ("1", "true", "on")
    for field, limit in (("video", MAX_VIDEO), ("poster", MAX_PHOTO)):
        upload = request.FILES.get(field)
        if upload:
            if upload.size > limit:
                raise ValidationError(f"Fichier trop lourd (maximum {limit // 1024 // 1024} Mo).")
            setattr(arrival, field, upload)

    sizes = None
    if "sizes" in d or arrival.pk is None:
        raw = d.get("sizes") or "[]"
        try:
            rows = json.loads(raw) if isinstance(raw, str) else raw
            sizes = {str(r["label"]).strip()[:30]: _int(r["quantity"], "Quantité") for r in rows}
        except (ValueError, KeyError, TypeError):
            raise ValidationError("Tailles illisibles.")
        sizes.pop("", None)
        if not sizes:
            raise ValidationError("Ajoutez au moins une taille avec sa quantité.")

    arrival.full_clean(exclude=["created_at"])
    with transaction.atomic():
        arrival.save()
        if sizes is None:
            return
        for size in arrival.sizes.all():
            if size.label not in sizes:
                if size.reservations.exists():
                    raise ValidationError(f"Taille {size.label} : déjà réservée, mettez sa quantité à 0.")
                size.delete()
        for label, quantity in sizes.items():
            ArrivalSize.objects.update_or_create(
                arrival=arrival, label=label, defaults={"quantity": quantity}
            )


def _reservation(r: Reservation):
    o = r.order
    return {
        "id": r.id, "order_id": o.id, "reference": o.reference, "customer_name": o.customer_name, "phone": o.phone,
        "article": r.size.arrival.title, "size": r.size.label,
        "status": r.status, "status_display": r.get_status_display(), "oversold": r.oversold,
        "expires_at": r.expires_at.isoformat(), "created_at": r.created_at.isoformat(),
        "amount_paid": int(o.amount_paid), "amount_due": int(o.amount_due),
    }


@api_view(["GET", "POST"])
@permission_classes([IsAdminRole])
def admin_arrivals(request):
    if request.method == "POST":
        arrival = Arrival()
        try:
            _apply(arrival, request)
        except ValidationError as exc:
            return Response({"detail": " ".join(exc.messages)}, status=status.HTTP_400_BAD_REQUEST)
        return Response(_dict(request, arrival, admin=True), status=status.HTTP_201_CREATED)
    reservations = Reservation.objects.select_related("size__arrival", "order").prefetch_related(
        "order__payments"
    )[:100]
    return Response({
        "arrivals": [
            _dict(request, a, admin=True) for a in Arrival.objects.prefetch_related("sizes")[:60]
        ],
        "reservations": [_reservation(r) for r in reservations],
    })


@api_view(["PATCH"])
@permission_classes([IsAdminRole])
def admin_arrival_detail(request, pk):
    arrival = Arrival.objects.filter(pk=pk).first()
    if not arrival:
        return Response({"detail": "Arrivage introuvable."}, status=status.HTTP_404_NOT_FOUND)
    try:
        _apply(arrival, request)
    except ValidationError as exc:
        return Response({"detail": " ".join(exc.messages)}, status=status.HTTP_400_BAD_REQUEST)
    arrival.refresh_from_db()
    return Response(_dict(request, arrival, admin=True))


@api_view(["PATCH"])
@permission_classes([IsAdminRole])
def admin_reservation_detail(request, pk):
    """Retiré (solde encaissé en boutique) ou annulé (l'article redevient disponible)."""
    r = Reservation.objects.select_related("order", "size__arrival").filter(pk=pk).first()
    if not r:
        return Response({"detail": "Réservation introuvable."}, status=status.HTTP_404_NOT_FOUND)
    moves = {
        Reservation.Status.COLLECTED: Order.Status.DELIVERED,
        Reservation.Status.CANCELLED: Order.Status.CANCELLED,
    }
    new = request.data.get("status")
    if new not in moves:
        return Response({"detail": "Statut invalide."}, status=status.HTTP_400_BAD_REQUEST)
    if new == Reservation.Status.COLLECTED and r.status != Reservation.Status.CONFIRMED:
        return Response({"detail": "L'acompte n'a pas été reçu."}, status=status.HTTP_400_BAD_REQUEST)
    with transaction.atomic():
        r.status = new
        r.save(update_fields=["status"])
        r.order.status = moves[new]
        r.order.save(update_fields=["status", "updated_at"])
    return Response(_reservation(r))
