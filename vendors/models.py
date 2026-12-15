from django.conf import settings
from django.db import models
from django.utils.text import slugify
from django.utils.translation import gettext_lazy as _

# Plafond de marge : protège le client final et l'image de la marque.
MAX_MARGIN_PERCENT = 50


class VendorQuerySet(models.QuerySet):
    def public(self):
        """Boutiques revendeur réellement approuvées par Tchokos."""
        return self.filter(status=Vendor.Status.APPROVED, is_active=True, code__isnull=False)


class Vendor(models.Model):
    """Vendeur de la plateforme : Tchokos et ses revendeurs agréés."""

    class Status(models.TextChoices):
        PENDING = "pending", _("À valider")
        APPROVED = "approved", _("Agréé")
        SUSPENDED = "suspended", _("Suspendu")

    name = models.CharField(_("nom du responsable"), max_length=150)
    shop_name = models.CharField(_("nom de la boutique"), max_length=150)
    phone = models.CharField(_("téléphone"), max_length=30, unique=True)
    description = models.TextField(_("description"), blank=True)
    is_active = models.BooleanField(_("actif"), default=True)
    created_at = models.DateTimeField(auto_now_add=True)

    # Espace « Ma boutique Tchokos »
    user = models.OneToOneField(
        settings.AUTH_USER_MODEL, null=True, blank=True,
        on_delete=models.SET_NULL, related_name="shop", verbose_name=_("compte"),
    )
    code = models.SlugField(_("adresse de la boutique"), max_length=60, unique=True, null=True, blank=True)
    city = models.CharField(_("ville"), max_length=80, blank=True)
    status = models.CharField(
        _("agrément"), max_length=12, choices=Status.choices, default=Status.PENDING
    )
    approved_at = models.DateTimeField(_("agréé le"), null=True, blank=True)

    objects = VendorQuerySet.as_manager()

    class Meta:
        verbose_name = _("vendeur")
        verbose_name_plural = _("vendeurs")
        ordering = ["shop_name"]

    def __str__(self):
        return f"{self.shop_name} ({self.name})"

    @property
    def is_public(self):
        return self.status == self.Status.APPROVED and self.is_active and bool(self.code)

    def set_code(self):
        base = slugify(self.shop_name)[:50] or "boutique"
        code, i = base, 2
        while Vendor.objects.exclude(pk=self.pk).filter(code=code).exists():
            code, i = f"{base}-{i}", i + 1
        self.code = code


class ShopProduct(models.Model):
    """Article choisi par un revendeur, avec la marge qu'il ajoute."""

    vendor = models.ForeignKey(Vendor, related_name="selection", on_delete=models.CASCADE)
    product = models.ForeignKey("catalog.Product", related_name="resold_by", on_delete=models.CASCADE)
    margin = models.DecimalField(_("marge (FCFA)"), max_digits=12, decimal_places=0, default=0)

    class Meta:
        verbose_name = _("article revendu")
        verbose_name_plural = _("articles revendus")
        constraints = [
            models.UniqueConstraint(fields=["vendor", "product"], name="article_unique_par_boutique")
        ]

    @staticmethod
    def max_margin(product):
        return int(product.price * MAX_MARGIN_PERCENT / 100)

    @property
    def effective_margin(self):
        """Le prix Tchokos a pu baisser depuis : le plafond reste respecté."""
        return min(int(self.margin), self.max_margin(self.product))

    @property
    def price(self):
        return int(self.product.price) + self.effective_margin
