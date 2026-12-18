
import json
import re
import razorpay

from datetime import timedelta
from decimal import Decimal
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from jobs.models import (
    Job,
    Payment,
    WebhookEvent,
    JobCreditBalance,
)
from jobs.payment_documents import generate_pdf
from jobs.pricing import PRICING_PLANS, calculate_price
from jobs.credit_services import consume_job_credits, refund_payment_credits


class JobSEOTests(TestCase):

    def setUp(self):
        self.job = Job.objects.create(
            title="Python Developer Intern",
            slug="python-developer-intern",
            description="Develop Python applications using Django.",
            location="Hyderabad",
            department="IT",
            job_type="Internship",
            salary="15000",
            closing_date=timezone.localdate() + timedelta(days=30),
            is_active=True,
        )

    def test_job_detail_returns_200(self):
        response = self.client.get(
            reverse('job_detail', kwargs={'slug': self.job.slug})
        )
        self.assertEqual(response.status_code, 200)

    def test_job_detail_contains_json_ld(self):
        response = self.client.get(
            reverse('job_detail', kwargs={'slug': self.job.slug})
        )
        self.assertContains(response, 'application/ld+json')
        self.assertContains(response, 'JobPosting')

    def test_json_ld_is_valid(self):
        response = self.client.get(
            reverse('job_detail', kwargs={'slug': self.job.slug})
        )
        html = response.content.decode()

        match = re.search(
            r'<script type="application/ld\+json">(.*?)</script>',
            html,
            re.DOTALL
        )

        self.assertIsNotNone(match)
        data = json.loads(match.group(1))

        self.assertEqual(data['@type'], 'JobPosting')
        self.assertEqual(data['title'], self.job.title)
        self.assertEqual(
            data['hiringOrganization']['name'],
            'Avalanche High-Tech Enterprises'
        )

    def test_expired_job_returns_404(self):
        self.job.closing_date = timezone.localdate() - timedelta(days=1)
        self.job.save()

        response = self.client.get(
            reverse('job_detail', kwargs={'slug': self.job.slug})
        )
        self.assertEqual(response.status_code, 404)

    def test_sitemap_contains_active_job(self):
        response = self.client.get('/sitemap.xml')
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, self.job.slug)

    def test_sitemap_excludes_expired_job(self):
        self.job.closing_date = timezone.localdate() - timedelta(days=1)
        self.job.save()

        response = self.client.get('/sitemap.xml')
        self.assertNotContains(response, self.job.slug)

    def test_expire_jobs_command(self):
        expired_job = Job.objects.create(
            title="Expired Developer",
            slug="expired-developer",
            description="Expired job description",
            location="Hyderabad",
            department="IT",
            job_type="Full-time",
            salary="20000",
            closing_date=timezone.localdate() - timedelta(days=1),
            is_active=True,
        )

        call_command('expire_jobs')

        expired_job.refresh_from_db()
        self.assertFalse(expired_job.is_active)

        self.job.refresh_from_db()
        self.assertTrue(self.job.is_active)


@override_settings(RAZORPAY_WEBHOOK_SECRET='test_webhook_secret')
class PaymentWebhookTests(TestCase):

    def setUp(self):
        self.user = get_user_model().objects.create_user(
            username='paymenttester',
            email='paymenttester@example.com',
            password='test-password-123'
        )

        self.payment = Payment.objects.create(
            user=self.user,
            plan_id='basic',
            plan_name='Basic',
            job_credits=1,
            razorpay_order_id='order_test_123',
            amount=58882,
            currency='INR',
            status='created'
        )

        self.url = reverse('razorpay_webhook')

    def send_webhook(
        self, event_type, event_id, status, amount=None, **extra
    ):
        payment_entity = {
            'id': 'pay_test_123',
            'order_id': self.payment.razorpay_order_id,
            'amount': amount if amount is not None else self.payment.amount,
            'currency': self.payment.currency,
            'status': status,
            'method': 'card',
        }
        payment_entity.update(extra)

        payload = {
            'event': event_type,
            'payload': {
                'payment': {
                    'entity': payment_entity
                }
            }
        }

        if event_type == 'order.paid':
            payload['payload']['order'] = {
                'entity': {
                    'id': self.payment.razorpay_order_id,
                    'status': 'paid'
                }
            }

        with patch('jobs.views.razorpay.Client') as mock_client:
            mock_client.return_value.utility.verify_webhook_signature.return_value = None

            response = self.client.post(
                self.url,
                data=json.dumps(payload),
                content_type='application/json',
                HTTP_X_RAZORPAY_SIGNATURE='test_signature',
                HTTP_X_RAZORPAY_EVENT_ID=event_id
            )

        return response

    def send_refund_webhook(
        self, event_id, amount_refunded, cumulative_refunded=None
    ):
        payload = {
            'event': 'refund.processed',
            'payload': {
                'refund': {
                    'entity': {
                        'id': 'rfnd_test_123',
                        'payment_id': 'pay_test_123',
                        'amount': amount_refunded,
                        'currency': self.payment.currency,
                        'status': 'processed',
                    }
                },
                'payment': {
                    'entity': {
                        'id': 'pay_test_123',
                        'order_id': self.payment.razorpay_order_id,
                        'amount': self.payment.amount,
                        'amount_refunded': (
                            amount_refunded
                            if cumulative_refunded is None
                            else cumulative_refunded
                        ),
                        'currency': self.payment.currency,
                        'status': 'captured',
                    }
                }
            }
        }

        with patch('jobs.views.razorpay.Client') as mock_client:
            mock_client.return_value.utility.verify_webhook_signature.return_value = None

            return self.client.post(
                self.url,
                data=json.dumps(payload),
                content_type='application/json',
                HTTP_X_RAZORPAY_SIGNATURE='test_signature',
                HTTP_X_RAZORPAY_EVENT_ID=event_id
            )

    def test_failed_payment_is_recorded_without_credits(self):
        response = self.send_webhook(
            'payment.failed',
            'event_failed_1',
            'failed',
            error_description='Payment declined'
        )

        self.assertEqual(response.status_code, 200)

        self.payment.refresh_from_db()
        self.assertEqual(self.payment.status, 'failed')
        self.assertFalse(self.payment.credits_awarded)
        self.assertFalse(
            JobCreditBalance.objects.filter(user=self.user).exists()
        )

    def test_refunded_payment_is_recorded(self):
        self.payment.status = 'captured'
        self.payment.razorpay_payment_id = 'pay_test_123'
        self.payment.credits_awarded = True
        self.payment.save()

        response = self.send_webhook(
            'payment.refunded',
            'event_refunded_1',
            'refunded',
            amount_refunded=self.payment.amount
        )

        self.assertEqual(response.status_code, 200)

        self.payment.refresh_from_db()
        self.assertEqual(self.payment.status, 'refunded')

    def test_refund_processed_full_refund(self):
        self.payment.status = 'captured'
        self.payment.razorpay_payment_id = 'pay_test_123'
        self.payment.credits_awarded = True
        self.payment.save()

        response = self.send_refund_webhook(
            'event_refund_processed_full',
            self.payment.amount
        )

        self.assertEqual(response.status_code, 200)

        self.payment.refresh_from_db()
        self.assertEqual(self.payment.status, 'refunded')


    def test_refund_processed_revokes_unused_credits(self):
        self.payment.status = 'captured'
        self.payment.razorpay_payment_id = 'pay_test_123'
        self.payment.credits_awarded = True
        self.payment.credit_tracking_enabled = True
        self.payment.save()

        JobCreditBalance.objects.create(
            user=self.user,
            available_credits=1,
            legacy_credits=0
        )

        response = self.send_refund_webhook(
            'event_refund_revoke_credits',
            self.payment.amount
        )

        self.assertEqual(response.status_code, 200)

        self.payment.refresh_from_db()
        self.assertEqual(self.payment.status, 'refunded')
        self.assertEqual(self.payment.credits_revoked, 1)

        balance = JobCreditBalance.objects.get(user=self.user)
        self.assertEqual(balance.available_credits, 0)


    def test_refund_processed_preserves_consumed_credits(self):
        self.payment.status = 'captured'
        self.payment.razorpay_payment_id = 'pay_test_123'
        self.payment.credits_awarded = True
        self.payment.credit_tracking_enabled = True
        self.payment.credits_consumed = 0
        self.payment.save()

        JobCreditBalance.objects.create(
            user=self.user,
            available_credits=1,
            legacy_credits=0
        )

        # Simulate the credit having already been consumed.
        self.payment.credits_consumed = 1
        self.payment.save(update_fields=['credits_consumed'])

        balance = JobCreditBalance.objects.get(user=self.user)
        balance.available_credits = 0
        balance.save(update_fields=['available_credits'])

        response = self.send_refund_webhook(
            'event_refund_consumed_credit',
            self.payment.amount
        )

        self.assertEqual(response.status_code, 200)

        self.payment.refresh_from_db()
        self.assertEqual(self.payment.status, 'refunded')
        self.assertEqual(self.payment.credits_consumed, 1)
        self.assertEqual(self.payment.credits_revoked, 0)

        balance.refresh_from_db()
        self.assertEqual(balance.available_credits, 0)

    def test_duplicate_refund_processed_event_does_not_revoke_twice(self):
        self.payment.status = 'captured'
        self.payment.razorpay_payment_id = 'pay_test_123'
        self.payment.credits_awarded = True
        self.payment.credit_tracking_enabled = True
        self.payment.save()

        JobCreditBalance.objects.create(
            user=self.user,
            available_credits=1,
            legacy_credits=0
        )

        response1 = self.send_refund_webhook(
            'event_refund_duplicate',
            self.payment.amount
        )

        response2 = self.send_refund_webhook(
            'event_refund_duplicate',
            self.payment.amount
        )

        self.assertEqual(response1.status_code, 200)
        self.assertEqual(response2.status_code, 200)

        self.payment.refresh_from_db()
        self.assertEqual(self.payment.credits_revoked, 1)

        balance = JobCreditBalance.objects.get(user=self.user)
        self.assertEqual(balance.available_credits, 0)

    def test_refund_processed_partial_refund(self):
        self.payment.status = 'captured'
        self.payment.razorpay_payment_id = 'pay_test_123'
        self.payment.credits_awarded = True
        self.payment.save()

        partial_refund_amount = self.payment.amount // 2

        response = self.send_refund_webhook(
            'event_refund_processed_partial',
            partial_refund_amount
        )

        self.assertEqual(response.status_code, 200)

        self.payment.refresh_from_db()
        self.assertEqual(self.payment.status, 'captured')

    def test_refund_amount_exceeds_cumulative_amount_is_rejected(self):
        self.payment.status = 'captured'
        self.payment.razorpay_payment_id = 'pay_test_123'
        self.payment.credits_awarded = True
        self.payment.save()

        response = self.send_refund_webhook(
            'event_refund_invalid_cumulative',
            self.payment.amount // 2,
            cumulative_refunded=self.payment.amount // 4
        )

        self.assertEqual(response.status_code, 400)

        self.payment.refresh_from_db()
        self.assertEqual(self.payment.status, 'captured')
        self.assertEqual(self.payment.credits_revoked, 0)

    def test_late_captured_event_does_not_reverse_refund(self):
        self.payment.status = 'refunded'
        self.payment.razorpay_payment_id = 'pay_test_123'
        self.payment.credits_awarded = True
        self.payment.save()

        response = self.send_webhook(
            'payment.captured',
            'event_late_capture_1',
            'captured'
        )

        self.assertEqual(response.status_code, 200)

        self.payment.refresh_from_db()
        self.assertEqual(self.payment.status, 'refunded')

    def test_duplicate_webhook_event_is_ignored(self):
        first_response = self.send_webhook(
            'payment.failed',
            'event_duplicate_1',
            'failed'
        )

        second_response = self.send_webhook(
            'payment.failed',
            'event_duplicate_1',
            'failed'
        )

        self.assertEqual(first_response.status_code, 200)
        self.assertEqual(second_response.status_code, 200)

        self.assertEqual(
            WebhookEvent.objects.filter(
                event_id='event_duplicate_1'
            ).count(),
            1
        )

    def test_authorized_payment_does_not_award_credits(self):
        self.payment.status = 'authorized'
        self.payment.save()

        self.payment.refresh_from_db()
        self.assertEqual(self.payment.status, 'authorized')
        self.assertFalse(self.payment.credits_awarded)
        self.assertFalse(
            JobCreditBalance.objects.filter(user=self.user).exists()
        )

    @patch('jobs.views.razorpay.Client')
    def test_pending_payment_is_not_confirmed(self, mock_client):
        self.client.force_login(self.user)

        mock_client.return_value.utility.verify_payment_signature.return_value = None
        mock_client.return_value.payment.fetch.return_value = {
            'id': 'pay_test_123',
            'order_id': self.payment.razorpay_order_id,
            'amount': self.payment.amount,
            'currency': 'INR',
            'status': 'pending',
            'method': 'card',
        }

        response = self.client.post(
            reverse('verify_razorpay_payment'),
            {
                'razorpay_order_id': self.payment.razorpay_order_id,
                'razorpay_payment_id': 'pay_test_123',
                'razorpay_signature': 'test_signature',
            }
        )

        self.assertEqual(response.status_code, 409)

        self.payment.refresh_from_db()
        self.assertEqual(self.payment.status, 'created')
        self.assertFalse(self.payment.credits_awarded)
        self.assertFalse(
            JobCreditBalance.objects.filter(user=self.user).exists()
        )

    @patch('jobs.views.razorpay.Client')
    def test_failed_checkout_payment_is_recorded(self, mock_client):
        self.client.force_login(self.user)

        mock_client.return_value.utility.verify_payment_signature.return_value = None
        mock_client.return_value.payment.fetch.return_value = {
            'id': 'pay_test_123',
            'order_id': self.payment.razorpay_order_id,
            'amount': self.payment.amount,
            'currency': 'INR',
            'status': 'failed',
            'method': 'card',
            'error_description': 'Payment declined',
        }

        response = self.client.post(
            reverse('verify_razorpay_payment'),
            {
                'razorpay_order_id': self.payment.razorpay_order_id,
                'razorpay_payment_id': 'pay_test_123',
                'razorpay_signature': 'test_signature',
            }
        )

        self.assertEqual(response.status_code, 409)

        self.payment.refresh_from_db()
        self.assertEqual(self.payment.status, 'failed')
        self.assertEqual(self.payment.failure_reason, 'Payment declined')
        self.assertFalse(self.payment.credits_awarded)
        self.assertFalse(
            JobCreditBalance.objects.filter(user=self.user).exists()
        )

    def test_tampered_payment_amount_is_rejected(self):
        response = self.send_webhook(
            'payment.captured',
            'event_tampered_amount_1',
            'captured',
            amount=self.payment.amount + 100
        )

        self.assertEqual(response.status_code, 400)

        self.payment.refresh_from_db()
        self.assertEqual(self.payment.status, 'created')
        self.assertFalse(self.payment.credits_awarded)

        self.assertFalse(
            JobCreditBalance.objects.filter(user=self.user).exists()
        )

    @patch('jobs.views.razorpay.Client')
    def test_invalid_webhook_signature_is_rejected(self, mock_client):
        mock_client.return_value.utility.verify_webhook_signature.side_effect = (
            razorpay.errors.SignatureVerificationError(
                'Invalid signature'
            )
        )

        payload = {
            'event': 'payment.captured',
            'payload': {
                'payment': {
                    'entity': {
                        'id': 'pay_test_123',
                        'order_id': self.payment.razorpay_order_id,
                        'amount': self.payment.amount,
                        'currency': 'INR',
                        'status': 'captured',
                    }
                }
            }
        }

        response = self.client.post(
            self.url,
            data=json.dumps(payload),
            content_type='application/json',
            HTTP_X_RAZORPAY_SIGNATURE='invalid_signature',
            HTTP_X_RAZORPAY_EVENT_ID='event_invalid_signature_1'
        )

        self.assertEqual(response.status_code, 400)

        self.payment.refresh_from_db()
        self.assertEqual(self.payment.status, 'created')
        self.assertFalse(self.payment.credits_awarded)

        self.assertFalse(
            JobCreditBalance.objects.filter(user=self.user).exists()
        )

        self.assertFalse(
            WebhookEvent.objects.filter(
                event_id='event_invalid_signature_1'
            ).exists()
        )

    @patch('jobs.views.schedule_payment_documents')
    def test_successful_payment_awards_credits_only_once(self, mock_documents):
        first_response = self.send_webhook(
            'payment.captured',
            'event_success_1',
            'captured'
        )

        second_response = self.send_webhook(
            'payment.captured',
            'event_success_1',
            'captured'
        )

        self.assertEqual(first_response.status_code, 200)
        self.assertEqual(second_response.status_code, 200)

        self.payment.refresh_from_db()
        self.assertEqual(self.payment.status, 'captured')
        self.assertTrue(self.payment.credits_awarded)

        balance = JobCreditBalance.objects.get(user=self.user)
        self.assertEqual(balance.available_credits, 1)

        mock_documents.assert_called_once()


class PricingTests(TestCase):

    def test_basic_plan_pricing(self):
        result = calculate_price("basic")

        self.assertEqual(result["base_price"], Decimal("499.00"))
        self.assertEqual(result["job_credits"], 1)
        self.assertEqual(result["gst_amount"], Decimal("89.82"))
        self.assertEqual(result["total_price"], Decimal("588.82"))

    def test_standard_plan_pricing(self):
        result = calculate_price("standard")

        self.assertEqual(result["base_price"], Decimal("1999.00"))
        self.assertEqual(result["job_credits"], 5)
        self.assertEqual(result["gst_amount"], Decimal("359.82"))
        self.assertEqual(result["total_price"], Decimal("2358.82"))

    def test_premium_plan_pricing(self):
        result = calculate_price("premium")

        self.assertEqual(result["base_price"], Decimal("3499.00"))
        self.assertEqual(result["job_credits"], 10)
        self.assertEqual(result["gst_amount"], Decimal("629.82"))
        self.assertEqual(result["total_price"], Decimal("4128.82"))

    def test_invalid_plan_is_rejected(self):
        with self.assertRaises(ValueError):
            calculate_price("invalid")

    def test_all_plans_have_valid_pricing(self):
        for plan_id in PRICING_PLANS:
            with self.subTest(plan=plan_id):
                result = calculate_price(plan_id)

                self.assertEqual(
                    result["total_price"],
                    result["base_price"] + result["gst_amount"]
                )
                self.assertGreater(result["job_credits"], 0)


class PaymentDocumentTests(TestCase):

    def setUp(self):
        User = get_user_model()

        self.user = User.objects.create_user(
            username="invoice_tester",
            email="invoice@example.com",
            password="test-password-123"
        )

        self.payment = Payment.objects.create(
            user=self.user,
            plan_id="basic",
            plan_name="Basic",
            job_credits=1,
            razorpay_order_id="order_invoice_test",
            razorpay_payment_id="pay_invoice_test",
            amount=58882,
            currency="INR",
            status="captured",
            credits_awarded=True,
        )

    def test_invoice_pdf_is_generated(self):
        pdf = generate_pdf(self.payment, "invoice")
        content = pdf.read()

        self.assertTrue(content.startswith(b"%PDF"))
        self.assertGreater(len(content), 0)

    def test_receipt_pdf_is_generated(self):
        pdf = generate_pdf(self.payment, "receipt")
        content = pdf.read()

        self.assertTrue(content.startswith(b"%PDF"))
        self.assertGreater(len(content), 0)

    def test_documents_reject_uncaptured_payment(self):
        self.payment.status = "created"

        with self.assertRaises(ValueError):
            generate_pdf(self.payment, "invoice")

    def test_invalid_document_type_is_rejected(self):
        with self.assertRaises(ValueError):
            generate_pdf(self.payment, "invalid")


class CreditRefundTests(TestCase):

    def setUp(self):
        User = get_user_model()

        self.user = User.objects.create_user(
            username="credit_tester",
            email="credit@example.com",
            password="test-password-123"
        )

        self.balance = JobCreditBalance.objects.create(
            user=self.user,
            available_credits=0,
            legacy_credits=0,
        )

    def create_tracked_payment(self, credits=5):
        payment = Payment.objects.create(
            user=self.user,
            plan_id="standard",
            plan_name="Standard",
            job_credits=credits,
            razorpay_order_id=f"order_credit_test_{credits}",
            amount=235882,
            currency="INR",
            status="captured",
            credits_awarded=True,
            credit_tracking_enabled=True,
        )

        self.balance.available_credits += credits
        self.balance.save(update_fields=["available_credits"])

        return payment

    def test_consume_legacy_credits_first(self):
        self.balance.available_credits = 3
        self.balance.legacy_credits = 3
        self.balance.save()

        payment = self.create_tracked_payment(credits=5)

        consume_job_credits(self.user, 2)

        self.balance.refresh_from_db()
        payment.refresh_from_db()

        self.assertEqual(self.balance.available_credits, 6)
        self.assertEqual(self.balance.legacy_credits, 1)
        self.assertEqual(payment.credits_consumed, 0)

    def test_partial_consumption_refunds_only_unused_credits(self):
        payment = self.create_tracked_payment(credits=5)

        consume_job_credits(self.user, 2)

        payment.status = "refunded"
        payment.save(update_fields=["status", "updated_at"])

        revoked = refund_payment_credits(payment.pk)

        self.balance.refresh_from_db()
        payment.refresh_from_db()

        self.assertEqual(revoked, 3)
        self.assertEqual(self.balance.available_credits, 0)
        self.assertEqual(payment.credits_consumed, 2)
        self.assertEqual(payment.credits_revoked, 3)

    def test_fully_consumed_credits_are_not_revoked(self):
        payment = self.create_tracked_payment(credits=5)

        consume_job_credits(self.user, 5)

        payment.status = "refunded"
        payment.save(update_fields=["status", "updated_at"])

        revoked = refund_payment_credits(payment.pk)

        self.balance.refresh_from_db()
        payment.refresh_from_db()

        self.assertEqual(revoked, 0)
        self.assertEqual(self.balance.available_credits, 0)
        self.assertEqual(payment.credits_revoked, 0)

    def test_duplicate_refund_does_not_revoke_twice(self):
        payment = self.create_tracked_payment(credits=5)

        payment.status = "refunded"
        payment.save(update_fields=["status", "updated_at"])

        first_refund = refund_payment_credits(payment.pk)
        second_refund = refund_payment_credits(payment.pk)

        self.balance.refresh_from_db()
        payment.refresh_from_db()

        self.assertEqual(first_refund, 5)
        self.assertEqual(second_refund, 0)
        self.assertEqual(self.balance.available_credits, 0)
        self.assertEqual(payment.credits_revoked, 5)

    def test_legacy_payment_credits_are_not_revoked(self):
        legacy_payment = Payment.objects.create(
            user=self.user,
            plan_id="basic",
            plan_name="Basic",
            job_credits=1,
            razorpay_order_id="order_legacy_refund_test",
            amount=58882,
            currency="INR",
            status="refunded",
            credits_awarded=True,
            credit_tracking_enabled=False,
        )

        self.balance.available_credits = 1
        self.balance.legacy_credits = 1
        self.balance.save()

        revoked = refund_payment_credits(legacy_payment.pk)

        self.balance.refresh_from_db()

        self.assertEqual(revoked, 0)
        self.assertEqual(self.balance.available_credits, 1)
        self.assertEqual(self.balance.legacy_credits, 1)

    def test_insufficient_credits_are_rejected(self):
        from django.core.exceptions import ValidationError

        with self.assertRaises(ValidationError):
            consume_job_credits(self.user, 1)
