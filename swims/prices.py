"""Public swim prices as people read them, straight from the PriceVariant rows
that checkout charges, so nothing else has to repeat (and go stale on) a price.

Used by the timetable (shown without a login: before Dec 2026 prices appeared
only on the booking page, which needs one) and by SplashBot.
"""
from collections import OrderedDict

from .models import PublicSwimProduct

ORDER = ['Adult', 'Child', 'Student', 'OAP', 'Infant']


def _euro(amount):
    return f"€{amount:.2f}".replace('.00', '')


def price_text(variants):
    """'Adult €7 · Child €4.75 · Student €5.75 · OAP €4 · Under 3s free'."""
    parts = []
    for variant in sorted(variants, key=lambda v: ORDER.index(v.variant) if v.variant in ORDER else 99):
        if variant.price is None:
            continue
        if variant.variant == 'Infant':
            parts.append('Under 3s free' if not variant.price else f"Under 3s {_euro(variant.price)}")
        else:
            parts.append(f"{variant.get_variant_display()} {_euro(variant.price)}")
    return ' · '.join(parts)


def swim_price_list():
    """One row per kind of swim, in timetable order: [{'name', 'prices'}].
    Sessions of one kind normally share prices; one that differs gets its own row,
    named with its day and time."""
    products = (PublicSwimProduct.objects.filter(available=True)
                .select_related('category').prefetch_related('price_variants')
                .order_by('day_of_week', 'start_time'))
    by_kind = OrderedDict()
    for product in products:
        text = price_text(product.price_variants.all())
        if text:
            by_kind.setdefault(product.category.name, OrderedDict()).setdefault(text, []).append(product)
    rows = []
    for name, by_price in by_kind.items():
        for text, products in by_price.items():
            label = name
            if len(by_price) > 1:
                label += ' (' + ', '.join(
                    f"{p.get_day_of_week_display()} {p.start_time:%H:%M}" for p in products) + ')'
            rows.append({'name': label, 'prices': text})
    # The most common swim first: it is what "how much is a swim?" means.
    rows.sort(key=lambda r: not r['name'].startswith('Public Swim'))
    return rows


def swim_price_list_text():
    return '\n'.join(f"- **{r['name']}**: {r['prices']}" for r in swim_price_list())
