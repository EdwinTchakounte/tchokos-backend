"""« Arrivage du jour » : une vidéo, des tailles, un stock réel, une réservation par acompte."""
from django.core.validators import FileExtensionValidator
from django.db import models
from django.db.models import Q
from django.utils import timezone


class Arrival(models.Model):
    title = models.CharField("titre", max_length=150)
    description = models.TextField("description", blank=True)
    price = models.DecimalField("prix (FCFA)", max_digits=12, decimal_places=0)
    deposit = models.DecimalField(
        "acompte pour réserver (FCFA)", max_digits=12, decimal_places=0, default=2000
    )
    pickup_days = models.PositiveIntegerField("jours de garde après l'acompte", default=3)
    video = models.FileField(
        "vidéo", upload_to="arrivages/", blank=True,
        validators=[FileExtensionValidator(["mp4", "webm", "mov"])],
    )
    poster = models.ImageField("photo", upload_to="arrivages/", blank=True)
    is_active = models.BooleanField("en ligne", default=True)
    created_at = models.DateTimeField("publié le", auto_now_add=True)

    class Meta:
        verbose_name = "arrivage"
        verbose_name_plural = "arrivages"
        ordering = ["-created_at"]

    def __str__(self):
        return self.title


class ArrivalSize(models.Model):
    arrival = models.ForeignKey(Arrival, related_name="sizes", on_delete=models.CASCADE)
    label = models.CharField("taille", max_length=30, default="Unique")
    quantity = models.PositiveIntegerField("quantité reçue", default=1)

    class Meta:
        verbose_name = "taille"
        ordering = ["id"]
        constraints = [
            models.UniqueConstraint(fields=["arrival", "label"], name="taille_unique_par_arrivage")
        ]

    def __str__(self):
        return f"{self.arrival} ({self.label})"

    @property
    def taken(self):
        return self.reservations.filter(Reservation.holding()).count()

    @property
    def remaining(self):
        return max(0, self.quantity - self.taken)


class Reservation(models.Model):
    class Status(models.TextChoices):
        PENDING = "pending", "Acompte en attente"
        CONFIRMED = "confirmed", "Réservé"
        COLLECTED = "collected", "Retiré"
        CANCELLED = "cancelled", "Annulé"

    size = models.ForeignKey(ArrivalSize, related_name="reservations", on_delete=models.PROTECT)
    order = models.OneToOneField(
        "orders.Order", related_name="reservation", on_delete=models.CASCADE
    )
    status = models.CharField(
        "statut", max_length=12, choices=Status.choices, default=Status.PENDING
    )
    # Pendant l'attente de l'acompte, l'article est bloqué jusqu'à cette heure ;
    # après l'acompte, c'est la date limite de retrait.
    expires_at = models.DateTimeField("valable jusqu'au")
    oversold = models.BooleanField(
        "payé après la fin du blocage", default=False,
        help_text="L'acompte est arrivé alors que l'article était déjà pris : à régler avec le client.",
    )
    created_at = models.DateTimeField("créée le", auto_now_add=True)

    class Meta:
        verbose_name = "réservation"
        verbose_name_plural = "réservations"
        ordering = ["-created_at"]

    def __str__(self):
        return f"{self.order.reference} ({self.get_status_display()})"

    @classmethod
    def holding(cls):
        """Réservations qui occupent réellement un article."""
        return Q(status__in=[cls.Status.CONFIRMED, cls.Status.COLLECTED]) | Q(
            status=cls.Status.PENDING, expires_at__gt=timezone.now()
        )
