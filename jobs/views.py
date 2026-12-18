
import os
import time
import uuid
import logging
import requests
import razorpay
import cloudinary.utils
import json

from django.conf import settings
from django.shortcuts import render, get_object_or_404, redirect
from django.utils import timezone
from django.core.paginator import Paginator
from django.http import HttpResponse, JsonResponse
from django.urls import reverse
from django.core.exceptions import PermissionDenied
from django.contrib.admin.views.decorators import staff_member_required
from django.views.decorators.clickjacking import xframe_options_sameorigin
from django.views.decorators.http import require_POST
from django.contrib.auth.decorators import login_required
from django.db import IntegrityError, transaction
from django.views.decorators.csrf import csrf_exempt

from .models import (
    Job,
    Application,
    WebhookEvent,
    Payment,
    JobCreditBalance,
)

from .pricing import PRICING_PLANS, calculate_price
from .credit_services import (
    award_payment_credits,
    refund_payment_credits,
)
from .payment_emails import schedule_payment_documents

logger = logging.getLogger(__name__)


def home(request):
    jobs = Job.objects.filter(
        is_active=True,
        closing_date__gte=timezone.localdate()
    ).order_by('-created_at')[:5]

    return render(request, 'jobs/home.html', {
        'jobs': jobs
    })


def job_list(request):
    jobs = Job.objects.filter(
        is_active=True,
        closing_date__gte=timezone.localdate()
    ).order_by('-created_at')

    search_query = request.GET.get('q', '')

    if search_query:
        from django.db.models import Q
        jobs = jobs.filter(
            Q(title__icontains=search_query) |
            Q(description__icontains=search_query) |
            Q(location__icontains=search_query)
        )

    location = request.GET.get('location', '')
    if location:
        jobs = jobs.filter(location__icontains=location)

    department = request.GET.get('department', '')
    if department:
        jobs = jobs.filter(department__icontains=department)

    job_type = request.GET.get('job_type', '')
    if job_type:
        jobs = jobs.filter(job_type=job_type)

    paginator = Paginator(jobs, 10)
    page_obj = paginator.get_page(request.GET.get('page'))

    return render(request, 'jobs/job_list.html', {
        'page_obj': page_obj,
        'search_query': search_query,
        'location': location,
        'department': department,
        'job_type': job_type,
    })


def job_detail(request, slug):
    job = get_object_or_404(
        Job,
        slug=slug,
        is_active=True,
        closing_date__gte=timezone.localdate()
    )

    return render(request, 'jobs/job_detail.html', {
        'job': job
    })


def apply_job(request, slug):
    job = get_object_or_404(
        Job,
        slug=slug,
        is_active=True,
        closing_date__gte=timezone.localdate()
    )

    if request.method == 'POST':
        full_name = request.POST.get('full_name')
        email = request.POST.get('email')
        phone = request.POST.get('phone')
        resume = request.FILES.get('resume')
        cover_letter = request.POST.get('cover_letter')

        if not full_name or not email or not phone:
            return render(request, 'jobs/apply_job.html', {
                'job': job,
                'error': 'Please fill in all required fields.'
            })

        if Application.objects.filter(
            job=job,
            email=email
        ).exists():
            return render(request, 'jobs/apply_job.html', {
                'job': job,
                'error': 'You have already applied for this job.'
            })

        if not resume:
            return render(request, 'jobs/apply_job.html', {
                'job': job,
                'error': 'Please upload your resume.'
            })

        allowed_extensions = ['.pdf', '.doc', '.docx']
        file_extension = os.path.splitext(resume.name)[1].lower()

        if file_extension not in allowed_extensions:
            return render(request, 'jobs/apply_job.html', {
                'job': job,
                'error': 'Only PDF, DOC and DOCX files are allowed.'
            })

        if resume.size > 5 * 1024 * 1024:
            return render(request, 'jobs/apply_job.html', {
                'job': job,
                'error': 'Resume size must be below 5 MB.'
            })

        Application.objects.create(
            job=job,
            full_name=full_name,
            email=email,
            phone=phone,
            resume=resume,
            cover_letter=cover_letter
        )

        return redirect('thank_you')

    return render(request, 'jobs/apply_job.html', {
        'job': job
    })


def thank_you(request):
    return render(request, 'jobs/thank_you.html')


@staff_member_required
@xframe_options_sameorigin
def download_resume(request, application_id):
    application = get_object_or_404(
        Application,
        id=application_id
    )

    if not request.user.has_perm('jobs.view_application'):
        raise PermissionDenied

    if not application.resume:
        return redirect('admin:jobs_application_changelist')

    public_id = application.resume.name

    resume_url = cloudinary.utils.private_download_url(
        public_id,
        None,
        resource_type='raw',
        type='authenticated',
        expires_at=int(time.time()) + 300,
        attachment=False,
    )

    try:
        cloudinary_response = requests.get(
            resume_url,
            timeout=30
        )
        cloudinary_response.raise_for_status()

        pdf_content = cloudinary_response.content
        cloudinary_response.close()

        response = HttpResponse(
            pdf_content,
            content_type='application/pdf'
        )

        response['Content-Disposition'] = 'inline; filename="resume.pdf"'
        response['X-Content-Type-Options'] = 'nosniff'

        return response

    except requests.RequestException:
        return HttpResponse(
            'Unable to retrieve the resume. Please try again.',
            status=502
        )


def robots_txt(request):
    sitemap_url = request.build_absolute_uri(
        reverse('django.contrib.sitemaps.views.sitemap')
    )

    content = f"""User-agent: *
Allow: /
Disallow: /admin/
Disallow: /resume/
Disallow: /thank-you/
Disallow: /jobs/*/apply/

Sitemap: {sitemap_url}
"""

    return HttpResponse(content, content_type="text/plain")


def payment_plans(request):
    return render(request, 'jobs/payment.html', {
        'plans': PRICING_PLANS,
    })


@login_required
@require_POST
def create_razorpay_order(request):
    try:
        plan_id = request.POST.get('plan_id')

        if plan_id not in PRICING_PLANS:
            return JsonResponse(
                {'error': 'Invalid pricing plan selected.'},
                status=400
            )

        pricing = calculate_price(plan_id)
        amount = int(pricing['total_price'] * 100)

        if not settings.RAZORPAY_KEY_ID or not settings.RAZORPAY_KEY_SECRET:
            return JsonResponse(
                {'error': 'Payment gateway is not configured yet.'},
                status=503
            )

        client = razorpay.Client(
            auth=(
                settings.RAZORPAY_KEY_ID,
                settings.RAZORPAY_KEY_SECRET
            )
        )

        receipt = f"job_{plan_id}_{uuid.uuid4().hex[:12]}"

        order = client.order.create({
            'amount': amount,
            'currency': 'INR',
            'receipt': receipt,
            'notes': {
                'plan_id': plan_id,
                'plan_name': pricing['plan_name'],
                'job_credits': str(pricing['job_credits']),
                'base_price': str(pricing['base_price']),
                'gst_amount': str(pricing['gst_amount']),
            }
        })

        Payment.objects.create(
            user=request.user,
            plan_id=plan_id,
            plan_name=pricing['plan_name'],
            job_credits=pricing['job_credits'],
            razorpay_order_id=order['id'],
            amount=order['amount'],
            currency=order['currency'],
            status='created',
            credit_tracking_enabled=True,
        )

        return JsonResponse({
            'order_id': order['id'],
            'amount': order['amount'],
            'currency': order['currency'],
            'key_id': settings.RAZORPAY_KEY_ID,
            'plan_name': pricing['plan_name'],
            'base_price': str(pricing['base_price']),
            'gst_amount': str(pricing['gst_amount']),
            'total_price': str(pricing['total_price']),
            'job_credits': pricing['job_credits'],
        })

    except Exception:
        logger.exception("Razorpay order creation failed")

        return JsonResponse(
            {
                'error': 'Unable to create payment order. Please try again.'
            },
            status=500
        )


@login_required
@require_POST
def verify_razorpay_payment(request):
    try:
        order_id = request.POST.get('razorpay_order_id')
        payment_id = request.POST.get('razorpay_payment_id')
        signature = request.POST.get('razorpay_signature')

        if not all([order_id, payment_id, signature]):
            return JsonResponse(
                {'error': 'Missing payment verification details.'},
                status=400
            )

        if not settings.RAZORPAY_KEY_ID or not settings.RAZORPAY_KEY_SECRET:
            return JsonResponse(
                {'error': 'Payment gateway is not configured.'},
                status=503
            )

        try:
            payment_record = Payment.objects.get(
                razorpay_order_id=order_id,
                user=request.user
            )
        except Payment.DoesNotExist:
            return JsonResponse(
                {'error': 'Payment order not found.'},
                status=404
            )

        if (
            payment_record.razorpay_payment_id
            and payment_record.razorpay_payment_id != payment_id
        ):
            return JsonResponse(
                {'error': 'A different payment is already linked to this order.'},
                status=409
            )

        client = razorpay.Client(
            auth=(
                settings.RAZORPAY_KEY_ID,
                settings.RAZORPAY_KEY_SECRET
            )
        )

        client.utility.verify_payment_signature({
            'razorpay_order_id': order_id,
            'razorpay_payment_id': payment_id,
            'razorpay_signature': signature,
        })

        razorpay_payment = client.payment.fetch(payment_id)

        if razorpay_payment.get('order_id') != order_id:
            return JsonResponse(
                {'error': 'Payment does not match the selected order.'},
                status=400
            )

        if (
            razorpay_payment.get('amount') != payment_record.amount
            or razorpay_payment.get('currency') != payment_record.currency
        ):
            return JsonResponse(
                {'error': 'Payment amount or currency does not match the order.'},
                status=400
            )

        razorpay_status = razorpay_payment.get('status')

        if razorpay_status in ['created', 'pending', 'failed']:
            with transaction.atomic():
                payment_record = Payment.objects.select_for_update().get(
                    pk=payment_record.pk
                )

                if payment_record.status not in ['captured', 'refunded']:
                    payment_record.status = (
                        'failed' if razorpay_status == 'failed'
                        else 'created'
                    )

                    if razorpay_status == 'failed':
                        payment_record.failure_reason = (
                            razorpay_payment.get('error_description')
                            or razorpay_payment.get('error_reason')
                            or 'Payment failed.'
                        )

                payment_record.razorpay_payment_id = payment_id
                payment_record.payment_details = {
                    'method': razorpay_payment.get('method', ''),
                    'status': razorpay_status,
                }

                payment_record.save()

            return JsonResponse(
                {
                    'success': False,
                    'payment_status': razorpay_status,
                    'message': 'Payment is not yet captured or has failed.'
                },
                status=409
            )

        if razorpay_status not in ['authorized', 'captured']:
            return JsonResponse(
                {
                    'success': False,
                    'payment_status': razorpay_status,
                    'message': 'Payment status requires further verification.'
                },
                status=409
            )

        with transaction.atomic():
            payment_record = Payment.objects.select_for_update().get(
                pk=payment_record.pk
            )

            if (
                payment_record.razorpay_payment_id
                and payment_record.razorpay_payment_id != payment_id
            ):
                return JsonResponse(
                    {'error': 'A different payment is already linked to this order.'},
                    status=409
                )

            payment_record.razorpay_payment_id = payment_id

            # Never downgrade a captured or refunded payment.
            if payment_record.status not in ['captured', 'refunded']:
                payment_record.status = razorpay_status

            payment_record.payment_details = {
                'method': razorpay_payment.get('method', ''),
                'status': razorpay_status,
            }

            payment_record.save()

            if payment_record.status == 'captured':
                award_payment_credits(payment_record.pk)
                schedule_payment_documents(payment_record.pk)

        return JsonResponse({
            'success': True,
            'payment_status': razorpay_status,
            'message': 'Payment details verified and recorded successfully.'
        })

    except razorpay.errors.SignatureVerificationError:
        return JsonResponse(
            {'success': False, 'error': 'Invalid payment signature.'},
            status=400
        )

    except Exception:
        logger.exception("Razorpay payment verification failed")
        return JsonResponse(
            {'error': 'Unable to verify payment. Please try again.'},
            status=500
        )


@csrf_exempt
@require_POST
def razorpay_webhook(request):
    webhook_secret = settings.RAZORPAY_WEBHOOK_SECRET

    if not webhook_secret:
        return JsonResponse(
            {'error': 'Webhook is not configured.'},
            status=503
        )

    signature = request.headers.get('X-Razorpay-Signature')
    event_id = request.headers.get('X-Razorpay-Event-Id')

    if not signature:
        return JsonResponse(
            {'error': 'Missing webhook signature.'},
            status=400
        )

    if not event_id:
        return JsonResponse(
            {'error': 'Missing webhook event ID.'},
            status=400
        )

    try:
        client = razorpay.Client(
            auth=(
                settings.RAZORPAY_KEY_ID,
                settings.RAZORPAY_KEY_SECRET
            )
        )

        client.utility.verify_webhook_signature(
            request.body.decode('utf-8'),
            signature,
            webhook_secret
        )

    except razorpay.errors.SignatureVerificationError:
        return JsonResponse(
            {'error': 'Invalid webhook signature.'},
            status=400
        )

    except Exception:
        logger.exception("Razorpay webhook verification failed")
        return JsonResponse(
            {'error': 'Unable to verify webhook.'},
            status=500
        )

    try:
        payload = json.loads(request.body)
        event_type = payload.get('event', 'unknown')

    except (json.JSONDecodeError, UnicodeDecodeError):
        return JsonResponse(
            {'error': 'Invalid webhook payload.'},
            status=400
        )

    payload_data = payload.get('payload', {})

    payment_entity = (
        payload_data.get('payment', {}).get('entity', {})
    )

    order_entity = (
        payload_data.get('order', {}).get('entity', {})
    )

    refund_entity = (
        payload_data.get('refund', {}).get('entity', {})
    )

    try:
        with transaction.atomic():

            webhook_event = WebhookEvent.objects.create(
                event_id=event_id,
                event_type=event_type,
                payload=payload
            )

            supported_events = [
                'payment.captured',
                'payment.failed',
                'payment.refunded',
                'refund.processed',
                'order.paid'
            ]

            if event_type in supported_events:

                # Handle refund.processed separately.
                if event_type == 'refund.processed':

                    refund_id = refund_entity.get('id')
                    payment_id = refund_entity.get('payment_id')

                    if not refund_id or not payment_id:
                        raise ValueError(
                            'Missing refund or payment ID.'
                        )

                    if refund_entity.get('status') != 'processed':
                        raise ValueError(
                            'Refund is not confirmed as processed.'
                        )

                    payment_record = Payment.objects.select_for_update().get(
                        razorpay_payment_id=payment_id
                    )

                    if (
                        refund_entity.get('currency')
                        and refund_entity.get('currency')
                        != payment_record.currency
                    ):
                        raise ValueError(
                            'Refund currency does not match the payment.'
                        )

                    if (
                        payment_entity.get('amount')
                        != payment_record.amount
                    ):
                        raise ValueError(
                            'Payment amount does not match the order.'
                        )

                    if (
                        payment_entity.get('currency')
                        != payment_record.currency
                    ):
                        raise ValueError(
                            'Payment currency does not match the order.'
                        )

                    amount_refunded = payment_entity.get(
                        'amount_refunded'
                    )

                    if amount_refunded is None:
                        raise ValueError(
                            'Missing cumulative refunded amount.'
                        )

                    if amount_refunded < 0:
                        raise ValueError(
                            'Invalid refunded amount.'
                        )

                    if amount_refunded > payment_record.amount:
                        raise ValueError(
                            'Refunded amount exceeds the original payment.'
                        )

                    refund_amount = refund_entity.get('amount')

                    if refund_amount is None or refund_amount <= 0:
                        raise ValueError(
                            'Invalid individual refund amount.'
                        )

                    if refund_amount > payment_record.amount:
                        raise ValueError(
                            'Individual refund exceeds the original payment.'
                        )

                    if refund_amount > amount_refunded:
                        raise ValueError(
                            'Individual refund exceeds the cumulative refunded amount.'
                        )

                    # Revoke unused credits only after a full refund.
                    if (
                        amount_refunded >= payment_record.amount
                        and payment_record.status == 'captured'
                    ):
                        payment_record.status = 'refunded'
                        payment_record.failure_reason = ''

                        payment_record.save(
                            update_fields=[
                                'status',
                                'failure_reason',
                                'updated_at'
                            ]
                        )

                        refund_payment_credits(payment_record.pk)

                else:
                    payment_id = payment_entity.get('id')
                    order_id = (
                        payment_entity.get('order_id')
                        or order_entity.get('id')
                    )

                    if not order_id or not payment_id:
                        raise ValueError(
                            'Missing payment or order ID.'
                        )

                    payment_record = Payment.objects.select_for_update().get(
                        razorpay_order_id=order_id
                    )

                    if (
                        payment_record.razorpay_payment_id
                        and payment_record.razorpay_payment_id != payment_id
                    ):
                        raise ValueError(
                            'Payment ID does not match the existing record.'
                        )

                    if payment_entity.get('amount') != payment_record.amount:
                        raise ValueError(
                            'Payment amount does not match the order.'
                        )

                    if (
                        payment_entity.get('currency')
                        != payment_record.currency
                    ):
                        raise ValueError(
                            'Payment currency does not match the order.'
                        )

                    if event_type == 'order.paid':
                        if (
                            order_entity.get('status') != 'paid'
                            or payment_entity.get('status') != 'captured'
                        ):
                            raise ValueError(
                                'Order or payment is not confirmed as paid.'
                            )

                    payment_record.razorpay_payment_id = payment_id

                    if event_type in [
                        'payment.captured',
                        'order.paid'
                    ]:

                        if payment_record.status != 'refunded':
                            payment_record.status = 'captured'
                            payment_record.failure_reason = ''

                            payment_record.save(
                                update_fields=[
                                    'status',
                                    'failure_reason',
                                    'updated_at'
                                ]
                            )

                            award_payment_credits(payment_record.pk)
                            payment_record.refresh_from_db()

                    elif event_type == 'payment.failed':

                        if payment_record.status not in [
                            'captured',
                            'refunded'
                        ]:
                            payment_record.status = 'failed'
                            payment_record.failure_reason = (
                                payment_entity.get('error_description')
                                or payment_entity.get('error_reason')
                                or 'Payment failed.'
                            )

                    elif event_type == 'payment.refunded':

                        amount_refunded = payment_entity.get(
                            'amount_refunded'
                        )

                        if amount_refunded is None:
                            raise ValueError(
                                'Missing cumulative refunded amount.'
                            )

                        if amount_refunded < 0:
                            raise ValueError(
                                'Invalid refunded amount.'
                            )

                        if amount_refunded > payment_record.amount:
                            raise ValueError(
                                'Refunded amount exceeds the original payment.'
                            )

                        if (
                            amount_refunded >= payment_record.amount
                            and payment_record.status == 'captured'
                        ):
                            payment_record.status = 'refunded'
                            payment_record.failure_reason = ''

                            payment_record.save(
                                update_fields=[
                                    'status',
                                    'failure_reason',
                                    'updated_at'
                                ]
                            )

                            refund_payment_credits(payment_record.pk)

                    payment_record.payment_details = {
                        'method': payment_entity.get('method', ''),
                        'status': payment_entity.get('status', ''),
                    }

                    payment_record.save()

                    if event_type in [
                        'payment.captured',
                        'order.paid'
                    ]:
                        if payment_record.status == 'captured':
                            schedule_payment_documents(
                                payment_record.pk
                            )

            webhook_event.processed = True
            webhook_event.save(update_fields=['processed'])

    except IntegrityError:
        return JsonResponse({
            'success': True,
            'message': 'Webhook event already received.'
        })

    except Payment.DoesNotExist:
        logger.warning(
            "Webhook received for an unknown payment or refund."
        )
        return JsonResponse(
            {'error': 'Payment record not found.'},
            status=404
        )

    except ValueError as error:
        logger.warning(
            "Invalid Razorpay webhook event: %s",
            error
        )
        return JsonResponse(
            {'error': 'Webhook payment details are invalid.'},
            status=400
        )

    except Exception:
        logger.exception(
            "Razorpay webhook processing failed"
        )
        return JsonResponse(
            {'error': 'Unable to process webhook.'},
            status=500
        )

    return JsonResponse({
        'success': True,
        'message': 'Webhook event processed successfully.'
    })
