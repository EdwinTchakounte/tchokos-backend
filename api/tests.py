"""Parcours d'achat, paiement Tara, contact et assistant — sans appel réseau réel."""
import importlib
import json
from datetime import timedelta
from unittest.mock import Mock, patch

import requests
from django.apps import apps
from django.core import mail
from django.test import TestCase, override_settings
from django.utils import timezone

from catalog.models import Category, Product
from delivery.models import Delivery, DeliveryZone
from integrations import brevo
from orders.models import Order
from payments.models import Payment
from payments.tasks import reconcile_pending_payments
from siteconfig.models import BrandSettings

TARA = "payments.providers.tara.requests.post"
WEBHOOK = "/api/payments/webhook/tara/"


def reply(data, code=200):
    return Mock(status_code=code, json=lambda: data, text=json.dumps(data))


@override_settings(
    TARA_API_KEY="cle-test", TARA_MERCHANT_ID="marchand-test", OPENROUTER_API_KEY="",
    BREVO_API_KEY="test", SENDO_API_URL="", SENDO_API_KEY="",
    EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend",
    SECURE_SSL_REDIRECT=False,
)
class Base(TestCase):
    def setUp(self):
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


class AssistantTests(Base):
    def _ask(self, locale="fr"):
        return self.client.post(
            "/api/chat/", {"messages": [{"role": "user", "content": "Bonjour"}], "locale": locale},
            content_type="application/json").json()["reply"]

    def test_repli_avec_le_numero_du_site(self):
        for key in ("", "valeur-exemple"):
            with override_settings(OPENROUTER_API_KEY=key), \
                 patch("integrations.openrouter.requests.post") as post:
                self.assertIn("+237 688 094 767", self._ask())
                self.assertIn("Sorry", self._ask("en"))
                post.assert_not_called()

    @override_settings(OPENROUTER_API_KEY="sk-or-test")
    def test_reponse_et_panne(self):
        ok = reply({"choices": [{"message": {"content": "Oui !"}}]})
        with patch("integrations.openrouter.requests.post", return_value=ok) as post:
            self.assertEqual(self._ask(), "Oui !")
        self.assertIn("+237 688 094 767", post.call_args.kwargs["json"]["messages"][0]["content"])
        for bad in (reply({"error": "x"}, 401), reply({"vide": 1})):
            with patch("integrations.openrouter.requests.post", return_value=bad):
                self.assertIn("+237 688 094 767", self._ask())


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
