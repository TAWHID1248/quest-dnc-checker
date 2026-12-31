import uuid
from django.conf import settings
from django.db import models


def _generate_id(prefix, length=8):
    """Generate a prefixed ID like PAY-A1B2C3D4."""
    return f"{prefix}-{uuid.uuid4().hex[:length].upper()}"


class PaymentMethod(models.Model):
    class CardType(models.TextChoices):
        VISA = 'visa', 'Visa'
        MASTERCARD = 'mastercard', 'Mastercard'
        AMEX = 'amex', 'American Express'
        DISCOVER = 'discover', 'Discover'
        OTHER = 'other', 'Other'

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name='payment_methods',
    )
    card_type = models.CharField(max_length=20, choices=CardType.choices, default=CardType.OTHER)
    last4 = models.CharField(max_length=4)
    exp_date = models.CharField(max_length=7, help_text='MM/YYYY')
    is_default = models.BooleanField(default=False)
    stripe_pm_id = models.CharField(max_length=255, unique=True)

    class Meta:
        indexes = [
            models.Index(fields=['user']),
            models.Index(fields=['user', 'is_default']),
        ]
        ordering = ['-is_default', 'id']

    def __str__(self):
        return f"{self.get_card_type_display()} ****{self.last4} ({self.user.email})"

    def save(self, *args, **kwargs):
        # Ensure only one default per user
        if self.is_default:
            PaymentMethod.objects.filter(user=self.user, is_default=True).exclude(pk=self.pk).update(is_default=False)
        super().save(*args, **kwargs)


class CreditTransaction(models.Model):
    class Type(models.TextChoices):
        PURCHASE = 'purchase', 'Purchase'
        USAGE = 'usage', 'Usage'
        REFUND = 'refund', 'Refund'
        ADJUSTMENT = 'adjustment', 'Adjustment'

    transaction_id = models.CharField(max_length=20, unique=True, editable=False)
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name='credit_transactions',
    )
    type = models.CharField(max_length=20, choices=Type.choices)
    amount = models.DecimalField(max_digits=10, decimal_places=2, help_text='Credits added (positive) or consumed (negative)')
    price = models.DecimalField(max_digits=10, decimal_places=2, default=0, help_text='USD amount paid, if applicable')
    payment_method = models.ForeignKey(
        PaymentMethod,
        on_delete=models.SET_NULL,
        null=True, blank=True,
        related_name='transactions',
    )
    scrub_job = models.ForeignKey(
        'scrubber.ScrubJob',
        on_delete=models.SET_NULL,
        null=True, blank=True,
        related_name='credit_transactions',
    )
    service = models.CharField(max_length=20, blank=True, help_text='Service charged for: dnc, whatsapp, airbnb')
    note = models.CharField(max_length=255, blank=True, help_text='Why the balance changed')
    balance_after = models.DecimalField(
        max_digits=10, decimal_places=2, null=True, blank=True,
        help_text='Available balance after this entry (empty for entries before Dec 2026)',
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        indexes = [
            models.Index(fields=['user']),
            models.Index(fields=['user', 'type']),
            models.Index(fields=['created_at']),
            models.Index(fields=['transaction_id']),
        ]
        ordering = ['-created_at']

    def __str__(self):
        return f"{self.transaction_id} — {self.get_type_display()} {self.amount} credits ({self.user.email})"

    def save(self, *args, **kwargs):
        if not self.transaction_id:
            self.transaction_id = _generate_id('TXN')
        super().save(*args, **kwargs)


class CreditHold(models.Model):
    """
    Credits reserved for a running job. Only billing/credits.py writes these.

    The held amount is already subtracted from `user.credits`; it is charged
    (all or part) when the job finishes, or returned if it fails.
    """

    class Status(models.TextChoices):
        ACTIVE = 'active', 'Active'
        SETTLED = 'settled', 'Settled'
        RELEASED = 'released', 'Released'

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name='credit_holds',
    )
    reference = models.CharField(max_length=64, unique=True, help_text='Job this hold belongs to, e.g. SCR-1A2B3C4D')
    service = models.CharField(max_length=20)
    amount = models.DecimalField(max_digits=10, decimal_places=2, help_text='Credits reserved')
    charged = models.DecimalField(max_digits=10, decimal_places=2, default=0, help_text='Credits actually charged')
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.ACTIVE)
    scrub_job = models.ForeignKey(
        'scrubber.ScrubJob',
        on_delete=models.SET_NULL,
        null=True, blank=True,
        related_name='credit_holds',
    )
    created_at = models.DateTimeField(auto_now_add=True)
    closed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        indexes = [models.Index(fields=['user', 'status'])]
        ordering = ['-created_at']

    def __str__(self):
        return f"{self.reference} — {self.amount} credits ({self.get_status_display()})"


class Invoice(models.Model):
    """Invoice issued to a user when credits are added (card purchase or admin grant)."""

    invoice_number = models.CharField(max_length=20, unique=True, editable=False)
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name='invoices',
    )
    transaction = models.OneToOneField(
        CreditTransaction,
        on_delete=models.SET_NULL,
        null=True, blank=True,
        related_name='invoice',
    )
    payment = models.OneToOneField(
        'Payment',
        on_delete=models.SET_NULL,
        null=True, blank=True,
        related_name='invoice',
        help_text='Card payment this invoice was issued for (empty for admin credit grants)',
    )
    credits = models.DecimalField(max_digits=10, decimal_places=2, help_text='Credits granted')
    amount = models.DecimalField(max_digits=10, decimal_places=2, default=0, help_text='USD amount billed, if applicable')
    issued_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True, blank=True,
        related_name='invoices_issued',
    )
    notes = models.CharField(max_length=255, blank=True)
    email_sent = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        indexes = [
            models.Index(fields=['user']),
            models.Index(fields=['created_at']),
            models.Index(fields=['invoice_number']),
        ]
        ordering = ['-created_at']

    def __str__(self):
        return f"{self.invoice_number} — {self.credits} credits (${self.amount}) for {self.user.email}"

    def save(self, *args, **kwargs):
        if not self.invoice_number:
            self.invoice_number = _generate_id('INV')
        super().save(*args, **kwargs)

    @property
    def is_paid_purchase(self):
        return self.amount > 0

    @property
    def description(self):
        """Line-item text shown on the PDF and the invoice list."""
        if self.notes:
            return self.notes
        if self.is_paid_purchase:
            return 'CheckDNC credits'
        return 'Credits added by CheckDNC support'

    @property
    def pdf_filename(self):
        return f"CheckDNC-Invoice-{self.invoice_number}.pdf"


class Payment(models.Model):
    class Status(models.TextChoices):
        PENDING = 'pending', 'Pending'
        COMPLETED = 'completed', 'Completed'
        FAILED = 'failed', 'Failed'
        REFUNDED = 'refunded', 'Refunded'

    class Provider(models.TextChoices):
        STRIPE = 'stripe', 'Stripe'
        CHECKOUT_PAGE = 'checkoutpage', 'Checkout Page'
        CRYPTO = 'crypto', 'Crypto (NOWPayments)'
        PAYPAL = 'paypal', 'PayPal'
        MANUAL = 'manual', 'Manual'

    payment_id = models.CharField(max_length=20, unique=True, editable=False)
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name='payments',
    )
    amount = models.DecimalField(max_digits=10, decimal_places=2, help_text='Amount in USD')
    credits = models.DecimalField(max_digits=10, decimal_places=2, help_text='Credits purchased')
    method = models.ForeignKey(
        PaymentMethod,
        on_delete=models.SET_NULL,
        null=True, blank=True,
        related_name='payments',
    )
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.PENDING)
    # PAYPAL is a legacy provider (integration removed Aug 2026).
    provider = models.CharField(max_length=20, choices=Provider.choices, default=Provider.STRIPE)
    stripe_pi_id = models.CharField(max_length=255, blank=True, help_text='Stripe PaymentIntent ID')
    stripe_session_id = models.CharField(
        max_length=255, unique=True, null=True, blank=True,
        help_text='Stripe Checkout Session ID (idempotency key for credit grants)',
    )
    checkoutpage_payment_id = models.CharField(
        max_length=64, unique=True, null=True, blank=True,
        help_text='Checkout Page payment ID (idempotency key for credit grants)',
    )
    crypto_order_id = models.CharField(
        max_length=20, unique=True, null=True, blank=True,
        help_text='CryptoOrder ID (idempotency key for credit grants)',
    )
    paypal_order_id = models.CharField(
        max_length=255, unique=True, null=True, blank=True,
        help_text='Legacy PayPal Order ID (PayPal removed Aug 2026)',
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        indexes = [
            models.Index(fields=['user']),
            models.Index(fields=['user', 'status']),
            models.Index(fields=['created_at']),
            models.Index(fields=['payment_id']),
            models.Index(fields=['stripe_pi_id']),
        ]
        ordering = ['-created_at']

    def __str__(self):
        return f"{self.payment_id} — ${self.amount} / {self.credits} credits ({self.get_status_display()})"

    @property
    def provider_ref(self):
        """The provider-side reference to show staff (whichever one this payment has)."""
        return self.checkoutpage_payment_id or self.crypto_order_id or self.paypal_order_id or self.stripe_pi_id or ''

    def save(self, *args, **kwargs):
        if not self.payment_id:
            self.payment_id = _generate_id('PAY')
        super().save(*args, **kwargs)


def _crypto_order_id():
    return _generate_id('CRY', 12)


class CryptoOrder(models.Model):
    """A package being bought with crypto. Only billing/crypto.py changes it."""

    class Status(models.TextChoices):
        PENDING = 'pending', 'Waiting for payment'
        CONFIRMING = 'confirming', 'Confirming'
        PAID = 'paid', 'Paid'
        REVIEW = 'review', 'Needs review'
        FAILED = 'failed', 'Expired or failed'
        CLOSED = 'closed', 'Closed by admin'

    order_id = models.CharField(max_length=20, unique=True, editable=False, default=_crypto_order_id)
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name='crypto_orders')
    # Copied from the package, so a later price change does not affect open orders.
    tier_name = models.CharField(max_length=50)
    price = models.DecimalField(max_digits=10, decimal_places=2, help_text='USD')
    credits = models.PositiveIntegerField()
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.PENDING)
    review_reason = models.TextField(blank=True)
    invoice_id = models.CharField(max_length=32, blank=True, help_text='NOWPayments invoice ID')
    invoice_url = models.URLField(max_length=500, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-created_at']
        indexes = [models.Index(fields=['user', 'status'])]

    def __str__(self):
        return f'{self.order_id} — {self.tier_name} ${self.price} ({self.get_status_display()})'


class CryptoPayment(models.Model):
    """One NOWPayments payment on an order's invoice, as last seen through their API."""
    order = models.ForeignKey(CryptoOrder, on_delete=models.CASCADE, related_name='payments')
    np_payment_id = models.CharField(max_length=32, unique=True)
    parent_payment_id = models.CharField(max_length=32, blank=True, help_text='Set on repeated / wrong-coin deposits')
    status = models.CharField(max_length=20)
    pay_currency = models.CharField(max_length=32, blank=True)
    pay_amount = models.DecimalField(max_digits=40, decimal_places=18, default=0)
    actually_paid = models.DecimalField(max_digits=40, decimal_places=18, default=0)
    created_at = models.DateTimeField(auto_now_add=True)
    checked_at = models.DateTimeField()

    class Meta:
        ordering = ['created_at']

    def __str__(self):
        return f'{self.np_payment_id} ({self.status})'
