from django.contrib import admin
from django.db import transaction

from .crypto import grant
from .models import (
    CreditHold, CreditTransaction, CryptoOrder, CryptoPayment, Invoice, Payment, PaymentMethod,
)


@admin.register(PaymentMethod)
class PaymentMethodAdmin(admin.ModelAdmin):
    list_display = ('user', 'card_type', 'last4', 'exp_date', 'is_default', 'stripe_pm_id')
    list_filter = ('card_type', 'is_default')
    search_fields = ('user__email', 'last4', 'stripe_pm_id')


@admin.register(CreditTransaction)
class CreditTransactionAdmin(admin.ModelAdmin):
    list_display = ('transaction_id', 'user', 'type', 'service', 'amount', 'balance_after', 'price', 'scrub_job', 'note', 'created_at')
    list_filter = ('type', 'service', 'created_at')
    search_fields = ('transaction_id', 'user__email')
    readonly_fields = ('transaction_id', 'created_at')
    ordering = ('-created_at',)


@admin.register(CreditHold)
class CreditHoldAdmin(admin.ModelAdmin):
    """Read-only: holds are only changed by billing/credits.py."""
    list_display = ('reference', 'user', 'service', 'amount', 'charged', 'status', 'created_at', 'closed_at')
    list_filter = ('status', 'service', 'created_at')
    search_fields = ('reference', 'user__email')
    ordering = ('-created_at',)

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(Invoice)
class InvoiceAdmin(admin.ModelAdmin):
    list_display = ('invoice_number', 'user', 'credits', 'amount', 'payment', 'issued_by', 'email_sent', 'created_at')
    list_filter = ('email_sent', 'created_at')
    search_fields = ('invoice_number', 'user__email', 'payment__payment_id')
    readonly_fields = ('invoice_number', 'created_at')
    raw_id_fields = ('user', 'transaction', 'payment', 'issued_by')
    ordering = ('-created_at',)


@admin.register(Payment)
class PaymentAdmin(admin.ModelAdmin):
    list_display = ('payment_id', 'user', 'amount', 'credits', 'status', 'provider', 'paypal_order_id', 'created_at')
    list_filter = ('status', 'provider', 'created_at')
    search_fields = ('payment_id', 'user__email', 'stripe_pi_id', 'paypal_order_id', 'checkoutpage_payment_id', 'crypto_order_id')
    readonly_fields = ('payment_id', 'created_at')
    ordering = ('-created_at',)


class CryptoPaymentInline(admin.TabularInline):
    model = CryptoPayment
    extra = 0
    can_delete = False

    def has_add_permission(self, request, obj=None):
        return False

    def has_change_permission(self, request, obj=None):
        return False


@admin.register(CryptoOrder)
class CryptoOrderAdmin(admin.ModelAdmin):
    """Read-only apart from the two actions, which settle orders that need review."""
    list_display = ('order_id', 'user', 'tier_name', 'price', 'credits', 'status', 'review_reason', 'created_at')
    list_filter = ('status', 'created_at')
    search_fields = ('order_id', 'invoice_id', 'user__email', 'payments__np_payment_id')
    inlines = [CryptoPaymentInline]
    actions = ['approve', 'close']

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False

    def has_resolve_permission(self, request):
        return request.user.has_perm('billing.change_cryptoorder')

    def _resolve(self, request, queryset, apply, done):
        count = 0
        for pk in queryset.values_list('pk', flat=True):
            with transaction.atomic():
                order = CryptoOrder.objects.select_for_update().get(pk=pk)
                if order.status == CryptoOrder.Status.REVIEW:
                    apply(order)
                    self.log_change(request, order, done)
                    count += 1
        self.message_user(request, f'{count} order(s): {done}. Orders that did not need review were skipped.')

    @admin.action(description='Approve: add the full package credits', permissions=['resolve'])
    def approve(self, request, queryset):
        self._resolve(request, queryset, grant, 'approved, full credits added')

    @admin.action(description='Close without adding credits (refunded or handled by hand)', permissions=['resolve'])
    def close(self, request, queryset):
        def apply(order):
            order.status = CryptoOrder.Status.CLOSED
            order.save(update_fields=['status', 'updated_at'])
        self._resolve(request, queryset, apply, 'closed without credits')
