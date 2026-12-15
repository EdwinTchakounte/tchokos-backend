"""Réservation d'un article d'arrivage contre acompte Mobile Money."""
from __future__ import annotations

import logging
import secrets
from datetime import timedelta

from django.db import transaction
from django.utils import timezone

from orders.models import Order, OrderItem
from payments.models import Payment
from payments.services import start_order_payment

from .models import ArrivalSize, Reservation

logger = logging.getLogger(__name__)

# Temps laissé au client pour valider l'acompte sur son téléphone.
HOLD = timedelta(minutes=15)


class SoldOut(Exception):
    pass


def reserve(size_id: int, *, name: str, phone: str, email: str = "", user=None):
    """Bloque l'article puis envoie la demande d'acompte. Retourne (réservation, paiement)."""
    now = timezone.now()
    with transaction.atomic():
        # Le verrou sur la taille évite que deux clients prennent le dernier article.
        size = (
            ArrivalSize.objects.select_for_update(of=("self",))
            .select_related("arrival")
            .get(pk=size_id, arrival__is_active=True)
        )
        arrival = size.arrival
        reservation = (
            size.reservations.select_related("order")
            .filter(status=Reservation.Status.PENDING, expires_at__gt=now, order__phone=phone)
            .first()
        )
        if reservation is None:
            if size.remaining < 1:
                raise SoldOut()
            order = Order.objects.create(
                reference="TCH-" + secrets.token_hex(3).upper(),
                user=user,
                customer_name=name,
                phone=phone,
                email=email,
                city="Douala",
                channel=Order.Channel.TARA,
                total=arrival.price,
                note=f"Réservation arrivage : {arrival.title} (taille {size.label}).",
            )
            OrderItem.objects.create(
                order=order, product=None, product_name=arrival.title,
                unit_price=arrival.price, quantity=1, size=size.label,
            )
            reservation = Reservation.objects.create(size=size, order=order, expires_at=now + HOLD)
        else:
            # Même client, même taille : on relance sans bloquer un second article.
            reservation.expires_at = now + HOLD
            reservation.save(update_fields=["expires_at"])

    order = reservation.order
    payment, _url, _raw = start_order_payment(order, phone=phone, amount=arrival.deposit)
    order.payment_reference = str(payment.idempotency_key)
    order.save(update_fields=["payment_reference", "updated_at"])
    if payment.statut == Payment.Statut.REJETE:
        release(order)
    return reservation, payment


def confirm(order) -> None:
    """Acompte reçu : l'article est gardé pour le client. Idempotent."""
    size = ArrivalSize.objects.select_for_update(of=("self",)).select_related("arrival").get(
        pk=order.reservation.size_id
    )
    reservation = Reservation.objects.get(pk=order.reservation.pk)
    if reservation.status in (Reservation.Status.CONFIRMED, Reservation.Status.COLLECTED):
        return
    now = timezone.now()
    held = reservation.status == Reservation.Status.PENDING and reservation.expires_at > now
    # Acompte arrivé trop tard et article repris entre-temps : on ne perd pas
    # l'argent du client, on le signale à l'équipe.
    reservation.oversold = not held and size.remaining < 1
    reservation.status = Reservation.Status.CONFIRMED
    reservation.expires_at = now + timedelta(days=size.arrival.pickup_days)
    reservation.save(update_fields=["status", "expires_at", "oversold"])
    if order.status in (Order.Status.NEW, Order.Status.CONTACTED, Order.Status.CANCELLED):
        order.status = Order.Status.CONFIRMED
        order.save(update_fields=["status", "updated_at"])
    if reservation.oversold:
        logger.error("Arrivage : acompte reçu hors délai, article épuisé (%s)", order.reference)


def release(order) -> None:
    """Acompte refusé : l'article redevient disponible."""
    changed = Reservation.objects.filter(
        order=order, status=Reservation.Status.PENDING
    ).update(status=Reservation.Status.CANCELLED)
    if changed:
        Order.objects.filter(pk=order.pk, status=Order.Status.NEW).update(
            status=Order.Status.CANCELLED, updated_at=timezone.now()
        )


def expire_pending() -> int:
    """Ferme les réservations sans acompte. Un paiement tardif reste accepté (cf. confirm)."""
    stale = Reservation.objects.filter(
        status=Reservation.Status.PENDING, expires_at__lte=timezone.now()
    ).select_related("order")
    count = 0
    for reservation in stale:
        release(reservation.order)
        count += 1
    return count
