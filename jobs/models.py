
from django.db import models
from django.conf import settings


class Job(models.Model):
    slug = models.SlugField(max_length=220, unique=True, null=True, blank=True)
    title = models.CharField(max_length=200)
    description = models.TextField()
    location = models.CharField(max_length=100)
    department = models.CharField(max_length=100)
    job_type = models.CharField(max_length=50)
    salary = models.CharField(max_length=100, blank=True)
    closing_date = models.DateField()
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return self.title


class Application(models.Model):
    job = models.ForeignKey(
        Job,
        on_delete=models.CASCADE,
        related_name='applications'
    )
    full_name = models.CharField(max_length=150)
    email = models.EmailField()
    phone = models.CharField(max_length=15)
    resume = models.FileField(upload_to='resumes/')
    cover_letter = models.TextField(blank=True)
    applied_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return f"{self.full_name} - {self.job.title}"


class WebhookEvent(models.Model):
    event_id = models.CharField(max_length=255, unique=True)
    event_type = models.CharField(max_length=100)
    payload = models.JSONField(default=dict)
    received_at = models.DateTimeField(auto_now_add=True)
    processed = models.BooleanField(default=False)

    def __str__(self):
        return f"{self.event_type} - {self.event_id}"


class Payment(models.Model):
    STATUS_CHOICES = [
        ('created', 'Created'),
        ('authorized', 'Authorized'),
        ('captured', 'Captured'),
        ('failed', 'Failed'),
        ('refunded', 'Refunded'),
    ]

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name='payments'
    )
    plan_id = models.CharField(max_length=50)
    plan_name = models.CharField(max_length=100)
    job_credits = models.PositiveIntegerField()
    credits_awarded = models.BooleanField(default=False)
    razorpay_order_id = models.CharField(max_length=100, unique=True)
    credits_consumed = models.PositiveIntegerField(default=0)
    credits_revoked = models.PositiveIntegerField(default=0)
    credit_tracking_enabled = models.BooleanField(default=False)
    razorpay_payment_id = models.CharField(
        max_length=100, unique=True, null=True, blank=True
    )
    amount = models.PositiveIntegerField(help_text='Total amount in paise')
    currency = models.CharField(max_length=10, default='INR')
    status = models.CharField(
        max_length=20, choices=STATUS_CHOICES, default='created'
    )
    failure_reason = models.TextField(blank=True)
    payment_details = models.JSONField(default=dict, blank=True)

    invoice_file = models.FileField(
        upload_to='payment_documents/invoices/',
        blank=True,
        null=True
    )

    receipt_file = models.FileField(
        upload_to='payment_documents/receipts/',
        blank=True,
        null=True
    )

    documents_email_sent = models.BooleanField(default=False)

    documents_email_processing = models.BooleanField(default=False)
    documents_email_started_at = models.DateTimeField(
        null=True,
        blank=True
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        return f"{self.plan_name} - {self.razorpay_order_id}"


class JobCreditBalance(models.Model):
    user = models.OneToOneField(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="job_credit_balance"
    )
    available_credits = models.PositiveIntegerField(default=0)
    legacy_credits = models.PositiveIntegerField(default=0)
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        return f"{self.user} - {self.available_credits} credits"
