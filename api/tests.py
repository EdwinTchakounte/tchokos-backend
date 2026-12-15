"""Parcours d'achat, paiement Tara, contact, arrivages, revendeurs et vérification, sans appel réseau réel."""
import importlib
import json
from datetime import timedelta
from unittest.mock import Mock, patch

import requests
from django.apps import apps
from django.core import mail
from django.core.cache import cache
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from django.utils import timezone

from catalog.models import Category, Product
from delivery.models import Delivery, DeliveryZone
from integrations import brevo
from orders.models import Order
from payments.models import Payment
from payments.tasks import reconcile_pending_payments
from siteconfig.models import BrandSettings
from accounts.models import User
from arrivals.models import Arrival, ArrivalSize, Reservation
from arrivals.services import expire_pending
from trust.models import ChannelReport, OfficialChannel
from trust.normalize import normalize
from vendors.models import ShopProduct, Vendor

TARA = "payments.providers.tara.requests.post"
WEBHOOK = "/api/payments/webhook/tara/"


def reply(data, code=200):
    return Mock(status_code=code, json=lambda: data, text=json.dumps(data))


@override_settings(
    TARA_API_KEY="cle-test", TARA_MERCHANT_ID="marchand-test",
    BREVO_API_KEY="test", SENDO_API_URL="", SENDO_API_KEY="",
    EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend",
    SECURE_SSL_REDIRECT=False,
)
class Base(TestCase):
    def setUp(self):
        cache.clear()  # compteurs de limitation par adresse IP
        cat = Category.objects.create(name="Homme")
        self.product = Product.objects.create(category=cat, name="Basket", price=12000)
        self.zone = DeliveryZone.objects.create(name="Akwa", fee=1000)
        brand = BrandSettings.load()
        brand.whatsapp_number = "237688094767"
        brand.email = "contact@example.com"
        brand.save()
        patcher = patch("payments.tasks.time.sleep")
        patcher.start()
        self.addCleanup(patcher.stop)

    def order(self, **extra):
        body = {
            "customer_name": "Awa", "phone": "677001122", "email": "awa@example.com",
            "items": [{"product_id": self.product.id, "quantity": 1, "size": "41"}], **extra,
        }
        return self.client.post("/api/orders/", body, content_type="application/json")

    def pay(self, answer=None, **extra):
        with patch(TARA, **({"side_effect": answer} if isinstance(answer, Exception)
                            else {"return_value": answer or reply({"status": "PENDING"})})) as post:
            res = self.order(**{"pay_online": True, "with_delivery": False, **extra})
        return res, post

    def webhook(self, **body):
        return self.client.post(WEBHOOK, {"businessId": "marchand-test", **body},
                                content_type="application/json")


class CommandeTests(Base):
    def test_commande_whatsapp(self):
        res = self.order(zone_id=self.zone.id)
        self.assertEqual(res.status_code, 201)
        self.assertIn("wa.me/237688094767", res.json()["whatsapp_link"])
        self.assertEqual(int(res.json()["grand_total"]), 13000)
        self.assertEqual(Delivery.objects.count(), 1)
        self.assertFalse(Payment.objects.exists())

    def test_whatsapp_accepte_un_numero_etranger(self):
        self.assertEqual(self.order(phone="+33 6 12 34 56 78").status_code, 201)

    def test_numeros_trop_courts_refuses_sans_creer_de_commande(self):
        for phone in ("123", "1234", "abc"):
            res = self.order(phone=phone)
            self.assertEqual(res.status_code, 400, phone)
            self.assertIn("phone", res.json())
        self.assertFalse(Order.objects.exists())

    def test_paiement_exige_un_mobile_camerounais(self):
        for phone in ("123", "1234", "233445566", "+33612345678", "67700112"):
            res, post = self.pay(phone=phone)
            self.assertEqual(res.status_code, 400, phone)
            post.assert_not_called()
        self.assertFalse(Order.objects.exists())

    def test_formats_de_numero_acceptes_et_normalises(self):
        for phone in ("677001122", "6 77 00 11 22", "+237 677-00-11-22", "00237677001122"):
            res, post = self.pay(phone=phone)
            self.assertEqual(res.status_code, 201, phone)
            self.assertEqual(post.call_args.kwargs["json"]["phoneNumber"], "237677001122")

    def test_article_inconnu_ou_retire_refuse(self):
        self.assertEqual(self.order(items=[{"product_id": 9999}]).status_code, 400)
        Product.objects.update(is_active=False)
        self.assertEqual(self.order().status_code, 400)


class PaiementTests(Base):
    def test_refus_immediat_de_tara_ne_plante_pas(self):
        res, _ = self.pay(reply({"status": "ERROR", "message": "INVALID_PHONE"}))
        self.assertEqual(res.status_code, 201)
        self.assertEqual(res.json()["payment_status"], "rejete")
        self.assertEqual(Payment.objects.get().statut, "rejete")

    def test_panne_de_tara_laisse_le_paiement_en_attente(self):
        for panne in (requests.Timeout(), requests.ConnectionError("x"), reply({}, 503)):
            res, _ = self.pay(panne)
            self.assertEqual(res.status_code, 201)
            self.assertEqual(res.json()["payment_status"], "en_attente")

    def _paye(self, **extra):
        res, _ = self.pay(**extra)
        payment = Payment.objects.get()
        wh = self.webhook(productId=str(payment.idempotency_key), status="SUCCESS", paymentId="MP1")
        self.assertEqual(wh.json(), {"ok": True, "status": "valide"})
        return res.json()["reference"], payment

    def test_paiement_confirme_retrait(self):
        ref, _ = self._paye()
        self.assertEqual(Order.objects.get().status, "paid")
        self.assertTrue(self.client.get(f"/api/payments/status/?ref={ref}").json()["is_paid"])

    def test_paiement_confirme_avec_livraison(self):
        self._paye(with_delivery=True, zone_id=self.zone.id)
        self.assertEqual(Order.objects.get().status, "paid")
        self.assertEqual(Delivery.objects.count(), 1)

    def test_livraison_en_echec_ne_perd_pas_le_paiement(self):
        with patch("delivery.services.create_delivery_for_order", side_effect=RuntimeError):
            self._paye(with_delivery=True, zone_id=self.zone.id)
        self.assertEqual(Payment.objects.get().statut, "valide")

    def test_webhook_rejoue(self):
        _, payment = self._paye(with_delivery=True, zone_id=self.zone.id)
        self.webhook(productId=str(payment.idempotency_key), status="SUCCESS", paymentId="MP1")
        self.webhook(productId=str(payment.idempotency_key), status="FAILURE")
        self.assertEqual(Payment.objects.get().statut, "valide")
        self.assertEqual(Delivery.objects.count(), 1)

    def test_refus_operateur(self):
        self.pay()
        key = str(Payment.objects.get().idempotency_key)
        self.webhook(productId=key, status="FAILURE")
        payment = Payment.objects.get()
        self.assertEqual(payment.statut, "rejete")
        self.assertIn("solde", payment.motif_rejet)
        # Le client valide finalement : le succès l'emporte.
        self.webhook(productId=key, status="SUCCESS")
        self.assertEqual(Payment.objects.get().statut, "valide")

    def test_faux_webhook_par_telephone_ignore(self):
        self.pay()
        with patch(TARA, return_value=reply({"status": "PENDING"})):
            self.client.post(WEBHOOK, {"phoneNumber": "237677001122", "status": "SUCCESS"},
                             content_type="application/json")
        self.assertEqual(Payment.objects.get().statut, "en_attente")
        with patch(TARA, side_effect=requests.Timeout()):
            self.webhook(phoneNumber="237677001122", status="SUCCESS")
        self.assertEqual(Payment.objects.get().statut, "en_attente")
        self.assertEqual(Order.objects.get().status, "new")

    def test_webhook_sans_cle_ne_vise_pas_un_paiement_sans_reference(self):
        self.pay(requests.Timeout())  # reference_externe vide
        with patch(TARA) as post:
            res = self.webhook(phoneNumber="237699999999", status="SUCCESS")
        self.assertEqual(res.status_code, 404)
        post.assert_not_called()

    def test_webhook_par_telephone_confirme_par_tara(self):
        self.pay()
        with patch(TARA, return_value=reply({"status": "SUCCESS"})):
            self.webhook(phoneNumber="237677001122", status="SUCCESS", paymentId="MP2")
        self.assertEqual(Payment.objects.get().statut, "valide")

    def test_webhook_autre_marchand_refuse(self):
        self.pay()
        res = self.webhook(businessId="autre", productId="x", status="SUCCESS")
        self.assertEqual(res.status_code, 401)


class ReconciliationTests(Base):
    def _attente(self, age, initiated=True):
        self.pay()
        when = timezone.now() - age
        Payment.objects.update(created_at=when, gateway_initiated_at=when if initiated else None)

    def _run(self, answer):
        with patch(TARA, return_value=reply(answer)):
            reconcile_pending_payments()
        return Payment.objects.get()

    def test_succes_rattrape_meme_apres_24h(self):
        self._attente(timedelta(hours=30))
        self.assertEqual(self._run({"status": "SUCCESS"}).statut, "valide")
        self.assertEqual(Order.objects.get().status, "paid")

    def test_echec_rattrape(self):
        for status in ("FAILURE", "FAILED"):
            Payment.objects.all().delete()
            self._attente(timedelta(minutes=5))
            self.assertEqual(self._run({"status": status}).statut, "rejete")

    def test_demande_inconnue_de_tara(self):
        unknown = {"status": "ERROR", "message": "TRANSACTION_NOT_FOUND"}
        self._attente(timedelta(minutes=5), initiated=False)
        self.assertEqual(self._run(unknown).statut, "en_attente")
        Payment.objects.update(created_at=timezone.now() - timedelta(hours=1))
        self.assertEqual(self._run(unknown).statut, "rejete")

    def test_abandon_apres_24h_sans_reponse(self):
        self._attente(timedelta(hours=2))
        self.assertEqual(self._run({"status": "PENDING"}).statut, "en_attente")
        Payment.objects.update(created_at=timezone.now() - timedelta(hours=25))
        self.assertEqual(self._run({"status": "PENDING"}).statut, "rejete")


class ContactTests(Base):
    body = {"name": "<b>Awa</b>", "message": "Bonjour"}

    def _messages(self):
        return apps.get_model("siteconfig", "ContactMessage").objects

    def test_message_conserve_et_envoye(self):
        res = self.client.post("/api/contact/", self.body, content_type="application/json")
        self.assertEqual(res.status_code, 201)
        self.assertTrue(self._messages().get().email_sent)
        self.assertIn("&lt;b&gt;", mail.outbox[0].alternatives[0][0])

    def test_message_conserve_si_email_en_panne(self):
        with patch("api.views.brevo.send_email", side_effect=brevo.BrevoError("x")):
            res = self.client.post("/api/contact/", self.body, content_type="application/json")
        self.assertEqual(res.status_code, 201)
        self.assertFalse(self._messages().get().email_sent)


class ImagesTests(Base):
    def test_visuels_disparus_retires(self):
        migration = importlib.import_module("catalog.migrations.0006_images_tchokos_shop")
        Product.objects.update(image_url="https://tchokos.shop/images/shoe-1.png")
        autre = Product.objects.create(category=self.product.category, name="B", price=1,
                                       image_url="https://images.unsplash.com/x")
        migration.forwards(apps, None)
        self.product.refresh_from_db()
        autre.refresh_from_db()
        self.assertEqual(self.product.image_url, "")
        self.assertEqual(autre.image_url, "https://images.unsplash.com/x")
        self.assertIsNone(self.client.get(f"/api/products/{self.product.slug}/").json()["image"])

    def test_visuels_de_categories_retires(self):
        migration = importlib.import_module("catalog.migrations.0007_categories_tchokos_shop")
        Category.objects.update(image_url="https://tchokos.shop/images/shoe-2.png")
        migration.forwards(apps, None)
        data = self.client.get("/api/categories/").json()["results"]
        self.assertFalse(data[0]["image"])


class AvecComptes(Base):
    """Connexion par session : même contrôle de droits que le JWT, sans jeton à gérer."""

    def login(self, email, **extra):
        user = User.objects.filter(email=email).first() or User.objects.create_user(email, "x", **extra)
        self.client.force_login(user)
        return user

    def admin(self):
        return self.login("admin@example.com", role="admin")

    def send(self, method, url, data=None):
        return getattr(self.client, method)(url, data or {}, content_type="application/json")


class ArrivageTests(AvecComptes):
    def setUp(self):
        super().setUp()
        self.arrival = Arrival.objects.create(title="Mocassins", price=15000, deposit=2000)
        self.size = ArrivalSize.objects.create(arrival=self.arrival, label="42", quantity=1)

    def reserve(self, phone="677001122", answer=None):
        with patch(TARA, return_value=answer or reply({"status": "PENDING"})) as post:
            res = self.send("post", "/api/arrivals/reserve/",
                            {"size_id": self.size.id, "name": "Awa", "phone": phone})
        return res, post

    def remaining(self):
        return self.client.get("/api/arrivals/").json()[0]["sizes"][0]["remaining"]

    def test_acompte_confirme_garde_l_article(self):
        res, post = self.reserve()
        self.assertEqual(res.status_code, 201, res.content)
        self.assertEqual(post.call_args.kwargs["json"]["productPrice"], 2000)
        self.assertEqual((res.json()["deposit"], res.json()["balance"]), (2000, 13000))
        self.assertEqual(self.remaining(), 0)
        payment = Payment.objects.get()
        self.webhook(productId=str(payment.idempotency_key), paymentId="MP1", status="SUCCESS")
        order = Order.objects.get()
        # Réservée, pas « payée » : il reste un solde à encaisser.
        self.assertEqual(order.status, Order.Status.CONFIRMED)
        self.assertEqual(order.reservation.status, Reservation.Status.CONFIRMED)
        self.assertEqual((order.amount_paid, order.amount_due), (2000, 13000))
        self.assertGreater(order.reservation.expires_at, timezone.now() + timedelta(days=2))

    def test_dernier_article_pris_une_seule_fois(self):
        self.reserve()
        res, post = self.reserve(phone="699001122")
        self.assertEqual(res.status_code, 409)
        post.assert_not_called()
        self.assertEqual(Order.objects.count(), 1)

    def test_meme_client_qui_reessaie_ne_bloque_pas_deux_articles(self):
        self.reserve()
        res, _ = self.reserve()
        self.assertEqual(res.status_code, 201)
        self.assertEqual((Order.objects.count(), Payment.objects.count()), (1, 1))

    def test_refus_operateur_libere_l_article(self):
        self.reserve()
        payment = Payment.objects.get()
        self.webhook(productId=str(payment.idempotency_key), paymentId="MP1", status="FAILURE")
        self.assertEqual(self.remaining(), 1)
        self.assertEqual(Order.objects.get().status, Order.Status.CANCELLED)

    def test_refus_immediat_libere_l_article(self):
        res, _ = self.reserve(answer=reply({"status": "ERROR", "message": "INVALID"}))
        self.assertEqual(res.status_code, 201)
        self.assertEqual(res.json()["payment_status"], "rejete")
        self.assertEqual(self.remaining(), 1)

    def test_sans_acompte_l_article_revient_apres_le_delai(self):
        self.reserve()
        Reservation.objects.update(expires_at=timezone.now() - timedelta(minutes=1))
        self.assertEqual(self.remaining(), 1)
        self.assertEqual(expire_pending(), 1)
        self.assertEqual(Order.objects.get().status, Order.Status.CANCELLED)

    def test_acompte_tardif_accepte_et_signale_si_epuise(self):
        self.reserve()
        Reservation.objects.update(expires_at=timezone.now() - timedelta(minutes=1))
        expire_pending()
        self.reserve(phone="699001122")  # un autre client prend l'article
        late = Payment.objects.get(phone="677001122")
        self.webhook(productId=str(late.idempotency_key), paymentId="MP1", status="SUCCESS")
        reservation = Reservation.objects.get(order=late.order)
        self.assertEqual(reservation.status, Reservation.Status.CONFIRMED)
        self.assertTrue(reservation.oversold)

    def test_numero_invalide_et_arrivage_masque(self):
        self.assertEqual(self.reserve(phone="1234")[0].status_code, 400)
        Arrival.objects.update(is_active=False)
        self.assertEqual(self.reserve()[0].status_code, 404)
        self.assertEqual(self.client.get("/api/arrivals/").json(), [])

    def test_publication_par_l_equipe(self):
        url = "/api/admin/arrivals/"
        form = {"title": "Sacs", "price": "12000", "deposit": "2000",
                "sizes": json.dumps([{"label": "Noir", "quantity": 3}])}
        self.assertIn(self.client.post(url, form).status_code, (401, 403))
        self.login("client@example.com")
        self.assertEqual(self.client.post(url, form).status_code, 403)
        self.admin()
        video = SimpleUploadedFile("v.mp4", b"x" * 1000, content_type="video/mp4")
        with self.settings(MEDIA_ROOT=self.tmp()):
            res = self.client.post(url, {**form, "video": video})
            self.assertEqual(res.status_code, 201, res.content)
            # iPhone : la vidéo doit pouvoir être lue par morceaux.
            part = self.client.get(res.json()["video"], HTTP_RANGE="bytes=10-19")
            self.assertEqual((part.status_code, part["Content-Range"]), (206, "bytes 10-19/1000"))
            self.assertEqual(len(b"".join(part.streaming_content)), 10)
            self.assertEqual(self.client.get(res.json()["video"], HTTP_RANGE="bytes=5000-").status_code, 416)
        for bad in ({"deposit": "90000"}, {"price": "abc"}, {"sizes": "[]"}, {"title": ""}):
            self.assertEqual(self.client.post(url, {**form, **bad}).status_code, 400, bad)
        exe = SimpleUploadedFile("v.html", b"<script>", content_type="video/mp4")
        self.assertEqual(self.client.post(url, {**form, "video": exe}).status_code, 400)

    def test_retrait_et_annulation(self):
        self.reserve()
        self.admin()
        r = Reservation.objects.get()
        url = f"/api/admin/reservations/{r.id}/"
        self.assertEqual(self.send("patch", url, {"status": "collected"}).status_code, 400)
        self.webhook(productId=str(Payment.objects.get().idempotency_key), paymentId="M", status="SUCCESS")
        self.assertEqual(self.send("patch", url, {"status": "collected"}).status_code, 200)
        self.assertEqual(Order.objects.get().status, Order.Status.DELIVERED)
        self.assertEqual(self.remaining(), 0)
        self.send("patch", url, {"status": "cancelled"})
        self.assertEqual(self.remaining(), 1)

    def tmp(self):
        import tempfile
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        return folder.name


class RevendeurTests(AvecComptes):
    def open_shop(self, approve=True, margin=3000):
        self.login("rev@example.com", full_name="Paul")
        res = self.send("post", "/api/my-shop/", {"shop_name": "Mode Paul", "phone": "6 99 00 11 22", "city": "Yaoundé"})
        self.assertEqual(res.status_code, 201, res.content)
        shop = Vendor.objects.get(code="mode-paul")
        if approve:
            self.admin()
            self.send("patch", f"/api/admin/resellers/{shop.id}/", {"status": "approved"})
            self.login("rev@example.com")
            res = self.send("put", f"/api/my-shop/products/{self.product.id}/", {"margin": margin})
            self.assertEqual(res.status_code, 200, res.content)
        self.client.logout()
        return shop

    def buy(self, **item):
        return self.order(items=[{"product_id": self.product.id, "quantity": 2, "shop": "mode-paul", **item}])

    def test_rien_de_public_avant_agrement(self):
        shop = self.open_shop(approve=False)
        self.assertEqual(self.client.get("/api/shops/mode-paul/").status_code, 404)
        self.login("rev@example.com")
        self.assertEqual(self.send("put", f"/api/my-shop/products/{self.product.id}/", {"margin": 0}).status_code, 403)
        self.assertEqual(shop.status, Vendor.Status.PENDING)
        self.assertEqual(self.client.get("/api/verify/?q=699001122").json()["status"], "unknown")

    def test_prix_marge_et_gain(self):
        shop = self.open_shop()
        data = self.client.get("/api/shops/mode-paul/").json()
        self.assertEqual(int(data["products"][0]["price"]), 15000)
        self.assertNotIn("phone", data)
        detail = self.client.get(f"/api/shops/mode-paul/products/{self.product.slug}/").json()
        self.assertEqual((int(detail["price"]), detail["shop"]["code"]), (15000, "mode-paul"))

        self.assertEqual(int(self.buy(unit_price=15000).json()["total"]), 30000)
        self.login("rev@example.com")
        mine = self.client.get("/api/my-shop/").json()["shop"]
        self.assertEqual(mine["gains"], {"pending": 6000, "due": 0, "paid": 0})
        self.assertNotIn("Awa", json.dumps(mine))  # pas de coordonnées du client
        self.assertNotIn("677001122", json.dumps(mine))

        Order.objects.update(status=Order.Status.DELIVERED)
        self.assertEqual(self.client.get("/api/my-shop/").json()["shop"]["gains"]["due"], 6000)
        self.assertEqual(self.send("post", f"/api/admin/resellers/{shop.id}/settle/").status_code, 403)
        self.admin()
        res = self.send("post", f"/api/admin/resellers/{shop.id}/settle/")
        self.assertEqual(res.json()["gains"], {"pending": 0, "due": 0, "paid": 6000})

    def test_commande_annulee_sans_gain(self):
        self.open_shop()
        self.buy()
        Order.objects.update(status=Order.Status.CANCELLED)
        self.login("rev@example.com")
        self.assertEqual(self.client.get("/api/my-shop/").json()["shop"]["gains"]["pending"], 0)

    def test_boutique_suspendue_revient_au_prix_tchokos(self):
        shop = self.open_shop()
        Vendor.objects.filter(pk=shop.pk).update(status=Vendor.Status.SUSPENDED)
        self.assertEqual(self.client.get("/api/shops/mode-paul/").status_code, 404)
        res = self.buy(unit_price=15000)
        self.assertEqual(int(res.json()["total"]), 24000)

    def test_hausse_de_prix_apres_mise_au_panier_refusee(self):
        self.open_shop()
        res = self.buy(unit_price=14000)
        self.assertEqual(res.status_code, 400)
        self.assertIn("15 000", json.dumps(res.json(), ensure_ascii=False))
        self.assertFalse(Order.objects.exists())

    def test_marge_plafonnee(self):
        self.open_shop()
        self.login("rev@example.com")
        for margin in (6001, -1, "abc", None):
            res = self.send("put", f"/api/my-shop/products/{self.product.id}/", {"margin": margin})
            self.assertEqual(res.status_code, 400, margin)
        self.product.price = 4000  # baisse du prix Tchokos : le plafond suit
        self.product.save()
        self.assertEqual(ShopProduct.objects.get().price, 6000)

    def test_noms_et_numeros_proteges(self):
        self.open_shop(approve=False)
        self.login("faux@example.com")
        for body in ({"shop_name": "Tchokos Officiel", "phone": "677112233"},
                     {"shop_name": "T-chokos", "phone": "677112233"},
                     {"shop_name": "Autre", "phone": "+237 699001122"},
                     {"shop_name": "Autre", "phone": "12"}, {"shop_name": "", "phone": "677112233"}):
            self.assertEqual(self.send("post", "/api/my-shop/", body).status_code, 400, body)

    def test_espace_reserve(self):
        self.assertIn(self.client.get("/api/my-shop/").status_code, (401, 403))
        self.login("client@example.com")
        self.assertIsNone(self.client.get("/api/my-shop/").json()["shop"])
        self.assertEqual(self.client.get("/api/admin/resellers/").status_code, 403)


class VerificationTests(AvecComptes):
    def setUp(self):
        super().setUp()
        brand = BrandSettings.load()
        brand.tiktok_url = "https://www.tiktok.com/@tchokos"
        brand.save()

    def check(self, q):
        return self.client.get("/api/verify/", {"q": q}).json().get("status")

    def test_numeros_et_liens_officiels(self):
        for q in ("688094767", "+237 688 09 47 67", "00237688094767", "https://wa.me/237688094767?text=x",
                  "tiktok.com/@Tchokos", "https://m.tiktok.com/@tchokos/video/12", "@tchokos"):
            self.assertEqual(self.check(q), "official", q)

    def test_imitations_jamais_officielles(self):
        for q in ("688094768", "tiktok.com/@tchokos.officiel", "@tchokos_", "facebook.com/tchokos",
                  "https://tiktok.com@pirate.com/@tchokos", "tiktok.com.pirate.com/@tchokos",
                  "https://pirate.com/tiktok.com/@tchokos"):
            self.assertEqual(self.check(q), "unknown", q)

    def test_saisie_illisible(self):
        for q in ("", "bonjour", "123", "a" * 400):
            self.assertEqual(self.client.get("/api/verify/", {"q": q}).status_code, 400, q)

    def test_signalement_visible_seulement_apres_validation(self):
        body = {"value": "facebook.com/tchokos.promo", "comment": "Demande un acompte", "phone": "677001122"}
        self.assertEqual(self.send("post", "/api/verify/report/", body).status_code, 201)
        self.assertEqual(self.check("https://www.facebook.com/Tchokos.Promo/"), "unknown")
        self.admin()
        r = ChannelReport.objects.get()
        self.assertEqual(self.send("patch", f"/api/admin/reports/{r.id}/", {"status": "confirmed"}).status_code, 200)
        self.assertEqual(self.check("facebook.com/tchokos.promo"), "fake")

    def test_un_faux_confirme_n_efface_pas_un_canal_officiel(self):
        ChannelReport.objects.create(value="688094767", key="688094767", status="confirmed")
        self.assertEqual(self.check("688094767"), "official")

    def test_gestion_des_canaux(self):
        self.assertIn(self.client.get("/api/admin/channels/").status_code, (401, 403))
        self.admin()
        body = {"label": "Caisse", "value": "675 00 00 00"}
        bad = self.send("post", "/api/admin/channels/", {"label": "Caisse", "value": "bonjour"})
        self.assertEqual(bad.status_code, 400)
        body["value"] = "675000000"
        self.assertEqual(self.send("post", "/api/admin/channels/", body).status_code, 201)
        self.assertEqual(self.send("post", "/api/admin/channels/", body).status_code, 400)
        self.assertEqual(self.check("+237675000000"), "official")
        self.client.delete(f"/api/admin/channels/{OfficialChannel.objects.get().id}/")
        self.assertEqual(self.check("675000000"), "unknown")

    def test_revendeur_agree(self):
        Vendor.objects.create(name="P", shop_name="Mode Paul", phone="699001122", code="mode-paul",
                              status="approved", city="Yaoundé")
        self.assertEqual(self.client.get("/api/verify/?q=699001122").json()["label"], "Mode Paul")

    def test_limite_par_adresse(self):
        codes = [self.send("post", "/api/verify/report/", {"value": "677001122"}).status_code for _ in range(12)]
        self.assertIn(429, codes)

    def test_profil_facebook_numerique(self):
        self.assertNotEqual(normalize("facebook.com/profile.php?id=1"), normalize("facebook.com/profile.php?id=2"))


class OutilsAdminTests(AvecComptes):
    def test_quartiers_proposes_restent_hors_ligne(self):
        self.admin()
        res = self.send("post", "/api/admin/delivery-zones/prefill/")
        self.assertEqual(res.json()["created"], 15)  # Akwa existe déjà
        self.assertEqual(int(DeliveryZone.objects.get(name="Akwa").fee), 1000)
        public = self.client.get("/api/delivery-zones/").json()
        self.assertEqual([z["name"] for z in public], ["Akwa"])
        self.assertEqual(self.send("post", "/api/admin/delivery-zones/prefill/").json()["created"], 0)

    def test_paiement_d_essai(self):
        url = "/api/admin/payments/test/"
        self.login("client@example.com")
        self.assertEqual(self.send("post", url, {"phone": "677001122"}).status_code, 403)
        self.admin()
        for body in ({"phone": "12"}, {"phone": "677001122", "amount": 50000}):
            self.assertEqual(self.send("post", url, body).status_code, 400, body)
        with patch(TARA, return_value=reply({"status": "PENDING"})) as post:
            res = self.send("post", url, {"phone": "677001122"})
        self.assertEqual(res.status_code, 201, res.content)
        self.assertEqual(post.call_args.kwargs["json"]["productPrice"], 100)

    def test_message_whatsapp_dit_comment_recevoir(self):
        from urllib.parse import unquote
        text = lambda **k: unquote(self.order(**k).json()["whatsapp_link"])
        self.assertIn("Retrait en boutique", text(with_delivery=False, pay_online=False))
        self.assertIn("frais à confirmer", text(with_delivery=True, address="Bonapriso"))
