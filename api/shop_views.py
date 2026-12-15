"""« Ma boutique Tchokos » : lien personnel du revendeur, marge, gains."""
from django.db import IntegrityError, transaction
from django.utils import timezone
from django.utils.text import slugify
from rest_framework import status
from rest_framework.decorators import api_view, permission_classes
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response

from accounts.permissions import IsAdminRole
from catalog.models import Product
from orders.models import Order, OrderItem
from trust.normalize import phone_key
from vendors.models import MAX_MARGIN_PERCENT, ShopProduct, Vendor

from .serializers import ProductDetailSerializer, ProductListSerializer


def _priced(selection: ShopProduct) -> Product:
    """Le produit tel que le client le voit dans la boutique du revendeur."""
    product = selection.product
    product.price = selection.price
    if product.compare_at_price and product.compare_at_price <= product.price:
        product.compare_at_price = None
    return product


def _selection(vendor):
    return (
        vendor.selection.filter(product__is_active=True)
        .select_related("product__category").prefetch_related("product__images")
        .order_by("-id")
    )


# ---- Public ----

@api_view(["GET"])
def shop(request, code):
    vendor = Vendor.objects.public().filter(code=code).first()
    if not vendor:
        return Response({"detail": "Boutique introuvable."}, status=status.HTTP_404_NOT_FOUND)
    products = [_priced(s) for s in _selection(vendor)]
    return Response({
        "code": vendor.code, "shop_name": vendor.shop_name, "city": vendor.city,
        "description": vendor.description,
        "approved_at": vendor.approved_at.isoformat() if vendor.approved_at else None,
        "products": ProductListSerializer(products, many=True, context={"request": request}).data,
    })


@api_view(["GET"])
def shop_product(request, code, slug):
    selection = (
        ShopProduct.objects.select_related("product__category", "vendor")
        .filter(vendor__in=Vendor.objects.public(), vendor__code=code,
                product__slug=slug, product__is_active=True).first()
    )
    if not selection:
        return Response({"detail": "Article introuvable."}, status=status.HTTP_404_NOT_FOUND)
    data = ProductDetailSerializer(_priced(selection), context={"request": request}).data
    return Response({**data, "shop": {"code": selection.vendor.code, "shop_name": selection.vendor.shop_name}})


# ---- Espace du revendeur ----

def _gains(vendor) -> dict:
    """Le gain est dû une fois la commande livrée, puis versé par Tchokos."""
    totals = {"pending": 0, "due": 0, "paid": 0}
    for item in vendor.sales.select_related("order").exclude(order__status=Order.Status.CANCELLED):
        if item.reseller_paid_at:
            totals["paid"] += int(item.reseller_gain)
        elif item.order.status == Order.Status.DELIVERED:
            totals["due"] += int(item.reseller_gain)
        else:
            totals["pending"] += int(item.reseller_gain)
    return totals


def _shop(vendor):
    return {
        "code": vendor.code, "shop_name": vendor.shop_name, "city": vendor.city,
        "phone": vendor.phone, "status": vendor.status, "status_display": vendor.get_status_display(),
        "is_public": vendor.is_public, "max_margin_percent": MAX_MARGIN_PERCENT,
        "selection": {s.product_id: s.effective_margin for s in _selection(vendor)},
        "gains": _gains(vendor),
        # Le revendeur voit ses ventes, jamais les coordonnées du client.
        "sales": [
            {
                "reference": i.order.reference, "product_name": i.product_name, "size": i.size,
                "quantity": i.quantity, "gain": int(i.reseller_gain),
                "status": i.order.status, "status_display": i.order.get_status_display(),
                "paid": bool(i.reseller_paid_at), "created_at": i.order.created_at.isoformat(),
            }
            for i in vendor.sales.select_related("order").order_by("-order__created_at")[:50]
        ],
    }


@api_view(["GET", "POST"])
@permission_classes([IsAuthenticated])
def my_shop(request):
    """GET : ma boutique ({"shop": null} si aucune). POST : demande d'ouverture."""
    vendor = Vendor.objects.filter(user=request.user).first()
    if request.method == "GET":
        return Response({"shop": _shop(vendor) if vendor else None})

    if vendor:
        return Response({"detail": "Vous avez déjà une boutique."}, status=status.HTTP_400_BAD_REQUEST)
    shop_name = str(request.data.get("shop_name") or "").strip()[:150]
    phone = phone_key(str(request.data.get("phone") or ""))
    if len(slugify(shop_name)) < 3:
        return Response({"detail": "Donnez un nom à votre boutique (3 lettres minimum)."},
                        status=status.HTTP_400_BAD_REQUEST)
    if "tchokos" in slugify(shop_name).replace("-", ""):
        return Response({"detail": "Le nom « Tchokos » est réservé à la boutique officielle."},
                        status=status.HTTP_400_BAD_REQUEST)
    if not (len(phone) == 9 and phone.startswith("6")):
        return Response({"detail": "Indiquez un numéro MTN ou Orange à 9 chiffres, commençant par 6."},
                        status=status.HTTP_400_BAD_REQUEST)
    if any(phone_key(p) == phone for p in Vendor.objects.values_list("phone", flat=True)):
        return Response({"detail": "Ce numéro a déjà une boutique. Écrivez-nous si c'est le vôtre."},
                        status=status.HTTP_400_BAD_REQUEST)
    vendor = Vendor(
        user=request.user, name=request.user.full_name or request.user.email,
        shop_name=shop_name, phone=phone, city=str(request.data.get("city") or "").strip()[:80],
    )
    vendor.set_code()
    try:
        with transaction.atomic():
            vendor.save()
    except IntegrityError:
        return Response({"detail": "Réessayez avec un autre nom."}, status=status.HTTP_400_BAD_REQUEST)
    return Response(_shop(vendor), status=status.HTTP_201_CREATED)


@api_view(["PUT", "DELETE"])
@permission_classes([IsAuthenticated])
def my_shop_product(request, product_id):
    """Ajoute un article à ma boutique ou change ma marge ; DELETE le retire."""
    vendor = Vendor.objects.filter(user=request.user, status=Vendor.Status.APPROVED, is_active=True).first()
    if not vendor:
        return Response({"detail": "Votre boutique n'est pas encore agréée."}, status=status.HTTP_403_FORBIDDEN)
    if request.method == "DELETE":
        vendor.selection.filter(product_id=product_id).delete()
        return Response(status=status.HTTP_204_NO_CONTENT)
    product = Product.objects.filter(pk=product_id, is_active=True).first()
    if not product:
        return Response({"detail": "Article introuvable."}, status=status.HTTP_404_NOT_FOUND)
    try:
        margin = int(request.data.get("margin"))
    except (TypeError, ValueError):
        margin = -1
    limit = ShopProduct.max_margin(product)
    if not 0 <= margin <= limit:
        return Response({"detail": f"Marge : entre 0 et {limit} FCFA pour cet article."},
                        status=status.HTTP_400_BAD_REQUEST)
    selection, _ = ShopProduct.objects.update_or_create(
        vendor=vendor, product=product, defaults={"margin": margin}
    )
    return Response({"product_id": product.id, "margin": selection.effective_margin, "price": selection.price})


# ---- Administration ----

def _admin_dict(vendor):
    return {
        "id": vendor.id, "shop_name": vendor.shop_name, "name": vendor.name, "phone": vendor.phone,
        "city": vendor.city, "code": vendor.code, "status": vendor.status,
        "status_display": vendor.get_status_display(), "created_at": vendor.created_at.isoformat(),
        "products": vendor.selection.count(), "gains": _gains(vendor),
    }


@api_view(["GET"])
@permission_classes([IsAdminRole])
def admin_resellers(request):
    # Les fiches « vendeur » historiques sans compte ne sont pas des revendeurs.
    rows = Vendor.objects.filter(code__isnull=False).order_by("-created_at")
    return Response([_admin_dict(v) for v in rows])


@api_view(["PATCH"])
@permission_classes([IsAdminRole])
def admin_reseller_detail(request, pk):
    vendor = Vendor.objects.filter(pk=pk, code__isnull=False).first()
    if not vendor:
        return Response({"detail": "Revendeur introuvable."}, status=status.HTTP_404_NOT_FOUND)
    if request.data.get("status") not in Vendor.Status.values:
        return Response({"detail": "Statut invalide."}, status=status.HTTP_400_BAD_REQUEST)
    vendor.status = request.data["status"]
    if vendor.status == Vendor.Status.APPROVED and not vendor.approved_at:
        vendor.approved_at = timezone.now()
    vendor.save(update_fields=["status", "approved_at"])
    return Response(_admin_dict(vendor))


@api_view(["POST"])
@permission_classes([IsAdminRole])
def admin_reseller_settle(request, pk):
    """Note comme versés les gains des commandes livrées. N'envoie PAS d'argent."""
    vendor = Vendor.objects.filter(pk=pk, code__isnull=False).first()
    if not vendor:
        return Response({"detail": "Revendeur introuvable."}, status=status.HTTP_404_NOT_FOUND)
    OrderItem.objects.filter(
        reseller=vendor, reseller_paid_at__isnull=True, order__status=Order.Status.DELIVERED
    ).update(reseller_paid_at=timezone.now())
    return Response(_admin_dict(vendor))
