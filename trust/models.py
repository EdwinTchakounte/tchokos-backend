from django.core.exceptions import ValidationError
from django.db import models

from .normalize import normalize


class OfficialChannel(models.Model):
    """Numéro, page ou site appartenant réellement à Tchokos."""

    label = models.CharField("nom affiché", max_length=100, help_text="Ex. : Caisse Mobile Money")
    value = models.CharField("numéro ou lien", max_length=255)
    key = models.CharField(max_length=255, unique=True, editable=False)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = "canal officiel"
        verbose_name_plural = "canaux officiels"
        ordering = ["label"]

    def __str__(self):
        return f"{self.label} ({self.value})"

    def clean(self):
        kind, self.key = normalize(self.value)
        if kind not in ("phone", "link"):
            raise ValidationError({"value": "Indiquez un numéro de téléphone ou un lien complet."})


class ChannelReport(models.Model):
    """Faux compte ou faux numéro signalé. Rien n'est affiché au public sans validation."""

    class Status(models.TextChoices):
        NEW = "new", "À vérifier"
        CONFIRMED = "confirmed", "Faux confirmé"
        DISMISSED = "dismissed", "Écarté"

    value = models.CharField("numéro ou lien signalé", max_length=300)
    key = models.CharField(max_length=300, db_index=True, editable=False)
    comment = models.TextField("ce qui s'est passé", blank=True)
    phone = models.CharField("téléphone du client", max_length=30, blank=True)
    status = models.CharField(max_length=12, choices=Status.choices, default=Status.NEW)
    created_at = models.DateTimeField("reçu le", auto_now_add=True)

    class Meta:
        verbose_name = "signalement"
        verbose_name_plural = "signalements"
        ordering = ["-created_at"]

    def __str__(self):
        return self.value
