"""
Credit packages on sale — the single place for names, prices and credit amounts.

Card checkout, invoices and the billing page all read from here. A package name
is also its key in CHECKOUTPAGE_PAGE_URLS (settings) and in Stripe metadata, so
give a package a NEW name when its price or credits change: the old name still
points at a hosted page that charges the old price.
"""


def _package(name, price, base, bonus=0, *, support='Email Support', highlighted=False):
    credits = base + bonus
    return {
        'name': name,
        'price': price,                              # USD
        'base_credits': base,
        'bonus_credits': bonus,
        'credits': credits,                          # what the buyer receives
        'credits_display': f'{credits:,}',
        'credits_breakdown': f'{base:,} + {bonus:,} bonus' if bonus else '',
        'per_k': f'${price * 1000 / credits:.3f}',
        'highlighted': highlighted,
        'features': [
            'Pay only for clean DNC numbers',
            'CSV, TXT & XLSX Upload',
            'Downloadable Results',
            support,
        ],
    }


PRICING_TIERS = [
    _package('Basic',    20,    250_000),
    _package('Plus',     35,    450_000, 30_000),
    _package('Pro',      50,    650_000, 50_000, support='Priority Email Support', highlighted=True),
    _package('Business', 100, 1_250_000, 75_000, support='Dedicated Support'),
]

# Packages withdrawn in Dec 2026. Not for sale, but a payment made on one of
# their Checkout Page pages must still grant what the buyer was promised.
LEGACY_TIERS = [
    _package('Starter',      25,    100_000),
    _package('Professional', 65,    250_000),
    _package('Enterprise',   120, 1_000_000),
]


def get_tier(name):
    """A package that is on sale, or None."""
    return next((t for t in PRICING_TIERS if t['name'] == name), None)


def get_paid_tier(name):
    """A package someone may have paid for: on sale or withdrawn."""
    return next((t for t in PRICING_TIERS + LEGACY_TIERS if t['name'] == name), None)


def invoice_note(tier_name, credits) -> str:
    """Invoice line, e.g. 'Plus plan — 450,000 + 30,000 bonus credits'."""
    tier = get_paid_tier(tier_name)
    amount = f'{credits:,}'
    if tier and tier['bonus_credits']:
        quantity, rest = divmod(credits, tier['credits'])
        if quantity and not rest:
            amount = f"{tier['base_credits'] * quantity:,} + {tier['bonus_credits'] * quantity:,} bonus"
    return f'{tier_name} plan — {amount} credits' if tier_name else f'{amount} credits'
