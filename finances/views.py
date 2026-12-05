import logging
import re
from collections import defaultdict
from decimal import Decimal

logger = logging.getLogger('finances')

from django.db import IntegrityError, transaction
from django.db.models import F, Q, Sum, Count
from django.db.models.functions import TruncDay, TruncWeek, TruncMonth, TruncYear
from django.utils.timezone import now, timedelta
from django.shortcuts import render
from django.utils.safestring import mark_safe
from django.contrib.admin.views.decorators import staff_member_required
from django.http import JsonResponse, HttpResponse
from django.utils.timezone import localtime, make_aware
import datetime

from finances import google_performance, google_reviews, mailchimp_stats
from swims_orders.models import Order  # ✅ your Order model
from lessons_orders.models import Order as LessonOrder
from schools_orders.models import Order as SchoolOrder

ORDER_MODELS = {
    'lesson': (LessonOrder, 'Lesson'),
    'swim': (Order, 'Swim'),
    'school': (SchoolOrder, 'School'),
}


@staff_member_required
def transactions_data(request):
    """
    Return JSON for DataTables with optional period filter
    """
    data = []
    orders = Order.objects.select_related("user", "product")

    # Check filter
    period = request.GET.get("period")
    today = localtime(now()).date()

    if period == "today":
        start = make_aware(datetime.datetime.combine(today, datetime.time.min))
        orders = orders.filter(created__gte=start)
    elif period == "week":
        week_start = today - timedelta(days=today.weekday())
        start = make_aware(datetime.datetime.combine(week_start, datetime.time.min))
        orders = orders.filter(created__gte=start)
    elif period == "month":
        month_start = today.replace(day=1)
        start = make_aware(datetime.datetime.combine(month_start, datetime.time.min))
        orders = orders.filter(created__gte=start)

    orders = orders.order_by("-created")[:500]

    for o in orders:
        data.append({
            "date": localtime(o.created).strftime("%Y-%m-%d %H:%M"),
            "guardian": getattr(o.user, "email", str(o.user)),
            "amount": float(o.amount),
            "product": o.product.name if o.product else "",
            "status": "Paid" if o.paid else "Unpaid",
        })

    return JsonResponse({"data": data})


@staff_member_required
def dashboard(request):
    today = localtime(now()).date()
    week_start = today - timedelta(days=today.weekday())
    month_start = today.replace(day=1)

    # Create datetime ranges in the correct timezone
    start_of_today = make_aware(datetime.datetime.combine(today, datetime.time.min))
    start_of_week = make_aware(datetime.datetime.combine(week_start, datetime.time.min))
    start_of_month = make_aware(datetime.datetime.combine(month_start, datetime.time.min))

    qs = Order.objects.filter(paid=True)

    today_rev = qs.filter(created__gte=start_of_today).aggregate(Sum("amount"))["amount__sum"] or 0
    week_rev = qs.filter(created__gte=start_of_week).aggregate(Sum("amount"))["amount__sum"] or 0
    month_rev = qs.filter(created__gte=start_of_month).aggregate(Sum("amount"))["amount__sum"] or 0

    context = {
        "today_rev": today_rev,
        "week_rev": week_rev,
        "month_rev": month_rev,
    }
    return render(request, "finances/dashboard.html", context)


# ---------------------------------------------------------------------------
# Combined Revenue Report
# ---------------------------------------------------------------------------

TRUNC_MAP = {
    'day': TruncDay,
    'week': TruncWeek,
    'month': TruncMonth,
    'year': TruncYear,
}


def _aggregate_orders(model, trunc_fn, year, month=None):
    """Aggregate paid orders for a single Order model by period."""
    qs = model.objects.filter(paid=True, created__year=year)
    if month:
        qs = qs.filter(created__month=month)
    return (
        qs.annotate(period=trunc_fn('created'))
        .values('period')
        .annotate(total=Sum('amount'), count=Count('id'))
        .order_by('period')
    )


def _build_revenue_data(granularity, year, month=None):
    """Build combined revenue rows from all three order types."""
    trunc_fn = TRUNC_MAP.get(granularity, TruncMonth)

    combined = defaultdict(lambda: {
        'lessons': Decimal('0'), 'swims': Decimal('0'), 'schools': Decimal('0'),
        'lessons_count': 0, 'swims_count': 0, 'schools_count': 0,
    })

    for row in _aggregate_orders(LessonOrder, trunc_fn, year, month):
        combined[row['period']]['lessons'] = row['total'] or Decimal('0')
        combined[row['period']]['lessons_count'] = row['count']

    for row in _aggregate_orders(Order, trunc_fn, year, month):
        combined[row['period']]['swims'] = row['total'] or Decimal('0')
        combined[row['period']]['swims_count'] = row['count']

    for row in _aggregate_orders(SchoolOrder, trunc_fn, year, month):
        combined[row['period']]['schools'] = row['total'] or Decimal('0')
        combined[row['period']]['schools_count'] = row['count']

    rows = []
    for period in sorted(combined.keys(), reverse=True):
        d = combined[period]
        total = d['lessons'] + d['swims'] + d['schools']
        total_count = d['lessons_count'] + d['swims_count'] + d['schools_count']
        rows.append({
            'period': period,
            'lessons': d['lessons'],
            'swims': d['swims'],
            'schools': d['schools'],
            'total': total,
            'count': total_count,
        })

    summary = {
        'lessons_total': sum(r['lessons'] for r in rows),
        'swims_total': sum(r['swims'] for r in rows),
        'schools_total': sum(r['schools'] for r in rows),
        'grand_total': sum(r['total'] for r in rows),
        'order_count': sum(r['count'] for r in rows),
    }
    return rows, summary


def _format_period_label(period, granularity):
    """Format a period datetime for display."""
    if granularity == 'day':
        return period.strftime('%a %d %b')
    elif granularity == 'week':
        return f"W{period.isocalendar()[1]} ({period.strftime('%d %b')})"
    elif granularity == 'month':
        return period.strftime('%b %Y')
    else:
        return period.strftime('%Y')


def _get_available_years():
    """Return list of years that have any paid orders."""
    years = set()
    for model in [LessonOrder, Order, SchoolOrder]:
        qs = model.objects.filter(paid=True).dates('created', 'year')
        years.update(d.year for d in qs)
    return sorted(years, reverse=True) if years else [localtime(now()).year]


@staff_member_required
def revenue_report(request, template_name='finances/revenue_report.html'):
    """Main revenue report page."""
    available_years = _get_available_years()
    year = int(request.GET.get('year', localtime(now()).year))
    granularity = request.GET.get('granularity', 'month')
    month = request.GET.get('month', '')
    month = int(month) if month else None

    rows, summary = _build_revenue_data(granularity, year, month)

    # Format period labels
    for row in rows:
        row['label'] = _format_period_label(row['period'], granularity)

    today = localtime(now()).date()
    yesterday = today - timedelta(days=1)

    context = {
        'rows': rows,
        'summary': summary,
        'granularity': granularity,
        'year': year,
        'month': month or '',
        'available_years': available_years,
        'months': [
            (i, datetime.date(2000, i, 1).strftime('%B')) for i in range(1, 13)
        ],
        'today': today.isoformat(),
        'yesterday': yesterday.isoformat(),
    }
    return render(request, template_name, context)


@staff_member_required
def revenue_report_table(request):
    """HTMX partial: just the table + summary cards."""
    year = int(request.GET.get('year', localtime(now()).year))
    granularity = request.GET.get('granularity', 'month')
    month = request.GET.get('month', '')
    month = int(month) if month else None

    rows, summary = _build_revenue_data(granularity, year, month)
    for row in rows:
        row['label'] = _format_period_label(row['period'], granularity)

    context = {
        'rows': rows,
        'summary': summary,
        'granularity': granularity,
        'year': year,
        'month': month or '',
    }
    return render(request, 'finances/partials/revenue_table.html', context)


@staff_member_required
def revenue_chart_data(request):
    """JSON endpoint for Chart.js."""
    year = int(request.GET.get('year', localtime(now()).year))
    granularity = request.GET.get('granularity', 'month')
    month = request.GET.get('month', '')
    month = int(month) if month else None

    rows, summary = _build_revenue_data(granularity, year, month)

    # Chart needs chronological order (oldest first)
    chart_rows = list(reversed(rows))
    labels = [_format_period_label(r['period'], granularity) for r in chart_rows]
    datasets = {
        'lessons': [float(r['lessons']) for r in chart_rows],
        'swims': [float(r['swims']) for r in chart_rows],
        'schools': [float(r['schools']) for r in chart_rows],
        'total': [float(r['total']) for r in chart_rows],
    }

    return JsonResponse({
        'labels': labels,
        'datasets': datasets,
        'summary': {k: float(v) for k, v in summary.items()},
    })


@staff_member_required
def revenue_daily_orders(request):
    """HTMX partial: list individual orders for a specific date."""
    if not request.user.is_staff:
        return HttpResponse('Unauthorized', status=403)

    date_str = request.GET.get('date', '')
    try:
        target_date = datetime.datetime.strptime(date_str, '%Y-%m-%d').date()
    except (ValueError, TypeError):
        target_date = localtime(now()).date()

    orders = []
    for type_key, (model, type_label) in ORDER_MODELS.items():
        qs = model.objects.filter(
            paid=True,
            created__date=target_date,
        ).select_related('user').order_by('-created')
        for o in qs:
            orders.append({
                'type_label': type_label,
                'order_id': o.id,
                'created': o.created,
                'user_email': getattr(o.user, 'email', '—'),
                'amount': o.amount,
            })

    orders.sort(key=lambda x: x['created'], reverse=True)
    total = sum(o['amount'] for o in orders)

    context = {
        'orders': orders,
        'target_date': target_date,
        'total': total,
        'order_count': len(orders),
    }
    return render(request, 'finances/partials/revenue_daily_orders.html', context)


@staff_member_required
def revenue_export_csv(request):
    """Export revenue report as CSV."""
    import csv

    year = int(request.GET.get('year', localtime(now()).year))
    granularity = request.GET.get('granularity', 'month')
    month = request.GET.get('month', '')
    month = int(month) if month else None

    rows, summary = _build_revenue_data(granularity, year, month)

    response = HttpResponse(content_type='text/csv')
    response['Content-Disposition'] = f'attachment; filename="revenue_{granularity}_{year}.csv"'

    writer = csv.writer(response)
    writer.writerow(['Period', 'Lessons', 'Swims', 'Schools', 'Total', 'Orders'])
    for row in rows:
        writer.writerow([
            _format_period_label(row['period'], granularity),
            row['lessons'], row['swims'], row['schools'],
            row['total'], row['count'],
        ])
    writer.writerow([])
    writer.writerow([
        'TOTALS', summary['lessons_total'], summary['swims_total'],
        summary['schools_total'], summary['grand_total'], summary['order_count'],
    ])
    return response


# ---------------------------------------------------------------------------
# BOIPA Reconciliation
# ---------------------------------------------------------------------------

def _classify_orders(start_date, end_date, order_type_filter='all'):
    """Cross-reference paid orders with BOIPA payment notifications."""
    results = []

    models_to_check = ORDER_MODELS.items()
    if order_type_filter != 'all' and order_type_filter in ORDER_MODELS:
        models_to_check = [(order_type_filter, ORDER_MODELS[order_type_filter])]

    for type_key, (model, type_label) in models_to_check:
        orders = (
            model.objects.filter(paid=True, created__date__gte=start_date, created__date__lte=end_date)
            .prefetch_related('notifications')
            .select_related('user')
            .order_by('-created')
        )

        for order in orders:
            notifications = list(order.notifications.all())
            tx_id = getattr(order, 'txId', '') or ''

            if not tx_id:
                category = 'no_txid'
                notif_amount = None
                difference = None
            elif not notifications and not getattr(order, 'boipa_reconciled', False):
                category = 'missing_notification'
                notif_amount = None
                difference = None
            elif not notifications and getattr(order, 'boipa_reconciled', False):
                # Verified via API but no notification record saved (verified before fix)
                category = 'matched'
                notif_amount = order.amount
                difference = Decimal('0')
            else:
                # Find the best notification (prefer CAPTURED status)
                captured = [n for n in notifications if (n.status or '').upper() == 'CAPTURED']
                best = captured[0] if captured else notifications[0]
                notif_amount = best.amount

                if notif_amount is not None and notif_amount == order.amount:
                    category = 'matched'
                    difference = Decimal('0')
                else:
                    category = 'mismatched'
                    difference = (order.amount - notif_amount) if notif_amount is not None else None

            results.append({
                'order_id': order.id,
                'order_type': type_key,
                'type_label': type_label,
                'created': order.created,
                'user_email': getattr(order.user, 'email', '—'),
                'order_amount': order.amount,
                'notif_amount': notif_amount,
                'difference': difference,
                'category': category,
                'tx_id': tx_id,
                'reconciled': getattr(order, 'boipa_reconciled', False),
                'notification_count': len(notifications),
            })

    # Sort by date descending
    results.sort(key=lambda r: r['created'], reverse=True)

    # Summary
    summary = {
        'matched': {'count': 0, 'amount': Decimal('0')},
        'mismatched': {'count': 0, 'amount': Decimal('0')},
        'missing_notification': {'count': 0, 'amount': Decimal('0')},
        'no_txid': {'count': 0, 'amount': Decimal('0')},
    }
    for r in results:
        cat = r['category']
        summary[cat]['count'] += 1
        summary[cat]['amount'] += r['order_amount']

    return results, summary


def _parse_reconciliation_params(request):
    """Extract common filter params from request."""
    today = localtime(now()).date()
    start_date = request.GET.get('start_date', '')
    end_date = request.GET.get('end_date', '')

    try:
        start_date = datetime.date.fromisoformat(start_date)
    except (ValueError, TypeError):
        start_date = today - datetime.timedelta(days=30)

    try:
        end_date = datetime.date.fromisoformat(end_date)
    except (ValueError, TypeError):
        end_date = today

    order_type = request.GET.get('order_type', 'all')
    category = request.GET.get('category', 'problems')

    return start_date, end_date, order_type, category


@staff_member_required
def reconciliation_dashboard(request, template_name='finances/reconciliation.html'):
    """Main reconciliation page."""
    start_date, end_date, order_type, category = _parse_reconciliation_params(request)

    results, summary = _classify_orders(start_date, end_date, order_type)

    # Filter by category
    if category == 'problems':
        filtered = [r for r in results if r['category'] != 'matched']
    elif category != 'all':
        filtered = [r for r in results if r['category'] == category]
    else:
        filtered = results

    context = {
        'results': filtered,
        'summary': summary,
        'start_date': start_date.isoformat(),
        'end_date': end_date.isoformat(),
        'order_type': order_type,
        'category': category,
        'total_orders': len(results),
    }
    return render(request, template_name, context)


@staff_member_required
def reconciliation_table(request):
    """HTMX partial for reconciliation table."""
    start_date, end_date, order_type, category = _parse_reconciliation_params(request)

    results, summary = _classify_orders(start_date, end_date, order_type)

    if category == 'problems':
        filtered = [r for r in results if r['category'] != 'matched']
    elif category != 'all':
        filtered = [r for r in results if r['category'] == category]
    else:
        filtered = results

    context = {
        'results': filtered,
        'summary': summary,
        'total_orders': len(results),
    }
    return render(request, 'finances/partials/reconciliation_table.html', context)


def reconciliation_verify(request, order_type, order_id):
    """Verify a single order with BOIPA API and return updated row."""
    # Manual auth check instead of @staff_member_required to avoid redirect in HTMX
    if not request.user.is_authenticated or not request.user.is_staff:
        return HttpResponse(
            '<td colspan="10" class="px-4 py-2 text-center text-red-600">Authentication required. Please refresh the page.</td>',
            status=200,
        )

    if request.method != 'POST':
        return HttpResponse('Method not allowed', status=405)

    model_info = ORDER_MODELS.get(order_type)
    if not model_info:
        return HttpResponse('Invalid order type', status=400)

    model, type_label = model_info
    try:
        order = model.objects.prefetch_related('notifications').select_related('user').get(id=order_id)
    except model.DoesNotExist:
        return HttpResponse('Order not found', status=404)

    tx_id = getattr(order, 'txId', '') or ''
    verified = False
    verify_error = None
    boipa_amount = None
    if tx_id:
        try:
            from boipa.utils import get_boipa_transaction_details
            details = get_boipa_transaction_details(tx_id)
            if details:
                verified = details['captured']
                boipa_amount = details.get('amount')
                order.boipa_reconciled = verified
                order.save(update_fields=['boipa_reconciled'])

                # Save a notification record so the data persists on reload
                if boipa_amount is not None:
                    from boipa.models import (
                        SwimOrderPaymentNotification,
                        LessonOrderPaymentNotification,
                        SchoolOrderPaymentNotification,
                    )
                    notif_model_map = {
                        'swim': SwimOrderPaymentNotification,
                        'lesson': LessonOrderPaymentNotification,
                        'school': SchoolOrderPaymentNotification,
                    }
                    NotifModel = notif_model_map.get(order_type)
                    if NotifModel and not NotifModel.objects.filter(order=order, txId=tx_id).exists():
                        try:
                            NotifModel.objects.create(
                                order=order,
                                txId=tx_id,
                                merchantTxId='',
                                amount=boipa_amount,
                                currency=details.get('currency', 'EUR'),
                                status=details.get('status', 'CAPTURED'),
                                errorMessage='Created from API verification',
                            )
                        except Exception as e:
                            logger.warning(f"Failed to save notification from verify: {e}")
            else:
                verify_error = 'No response from BOIPA API'
        except Exception as e:
            verify_error = str(e)

    # Rebuild classification for this single order
    # Use BOIPA API amount if available, otherwise fall back to notifications
    notifications = list(order.notifications.all())
    if not tx_id:
        cat = 'no_txid'
        notif_amount = None
        difference = None
    else:
        # Prefer the amount from BOIPA API (just verified), then notifications
        if boipa_amount is not None:
            notif_amount = boipa_amount
        elif notifications:
            captured = [n for n in notifications if (n.status or '').upper() == 'CAPTURED']
            best = captured[0] if captured else notifications[0]
            notif_amount = best.amount
        else:
            notif_amount = None

        if notif_amount is not None and notif_amount == order.amount:
            cat = 'matched'
            difference = Decimal('0')
        elif notif_amount is not None:
            cat = 'mismatched'
            difference = order.amount - notif_amount
        else:
            cat = 'missing_notification'
            difference = None

    row = {
        'order_id': order.id,
        'order_type': order_type,
        'type_label': type_label,
        'created': order.created,
        'user_email': getattr(order.user, 'email', '—'),
        'order_amount': order.amount,
        'notif_amount': notif_amount,
        'difference': difference,
        'category': cat,
        'tx_id': tx_id,
        'reconciled': order.boipa_reconciled,
        'verify_error': verify_error,
        'notification_count': len(notifications),
    }
    return render(request, 'finances/partials/reconciliation_row.html', {'row': row})


def reconciliation_details(request, order_type, order_id):
    """HTMX partial: return notification details for an order."""
    if not request.user.is_staff:
        return HttpResponse('<span class="text-xs text-red-500">Unauthorized</span>', status=403)
    model_info = ORDER_MODELS.get(order_type)
    if not model_info:
        return HttpResponse('Invalid order type', status=400)

    model, type_label = model_info
    try:
        order = model.objects.prefetch_related('notifications').get(id=order_id)
    except model.DoesNotExist:
        return HttpResponse('Order not found', status=404)

    notifications = list(order.notifications.all().order_by('-id'))

    context = {
        'order': order,
        'order_type': order_type,
        'type_label': type_label,
        'notifications': notifications,
    }
    return render(request, 'finances/partials/reconciliation_details.html', context)


@staff_member_required
def reconciliation_export_csv(request):
    """Export reconciliation results as CSV."""
    import csv

    start_date, end_date, order_type, category = _parse_reconciliation_params(request)
    results, summary = _classify_orders(start_date, end_date, order_type)

    if category == 'problems':
        filtered = [r for r in results if r['category'] != 'matched']
    elif category != 'all':
        filtered = [r for r in results if r['category'] == category]
    else:
        filtered = results

    response = HttpResponse(content_type='text/csv')
    response['Content-Disposition'] = f'attachment; filename="reconciliation_{start_date}_{end_date}.csv"'

    writer = csv.writer(response)
    writer.writerow(['Type', 'Order #', 'Date', 'User', 'Order Amount', 'BOIPA Amount', 'Difference', 'Category', 'TxId', 'Reconciled'])
    for r in filtered:
        writer.writerow([
            r['type_label'], r['order_id'],
            localtime(r['created']).strftime('%Y-%m-%d %H:%M'),
            r['user_email'], r['order_amount'],
            r['notif_amount'] or '—',
            r['difference'] if r['difference'] is not None else '—',
            r['category'], r['tx_id'],
            'Yes' if r['reconciled'] else 'No',
        ])
    return response

# ---------------------------------------------------------------------------
# Lesson enrollments
# ---------------------------------------------------------------------------

def _fill_pct(enrolled, places):
    """Whole-number fill percentage, or None when the lesson has no capacity set."""
    if not places:
        return None
    return round(enrolled * 100 / places)


def _enrollment_terms():
    """Last, this and next term — whichever of them exist.

    Between terms there is no current term, and the next one may not have been
    created yet, so the list can hold anywhere from zero to three entries.
    """
    from lessons_bookings.models import Term

    candidates = [
        ('Last term', Term.get_previous_term()),
        ('This term', Term.get_current_term()),
        ('Next term', Term.get_next_term()),
    ]
    return [(label, term) for label, term in candidates if term]


@staff_member_required
def lesson_enrollments(request, template_name='admin/financeadmin/lesson_enrollments.html'):
    """Enrollment totals per term, and how full each lesson is in each term."""
    from lessons.models import Product
    from lessons_bookings.models import LessonEnrollment

    terms = _enrollment_terms()
    term_ids = [term.id for _, term in terms]

    counts = defaultdict(int)  # (lesson_id, term_id) -> enrolled
    for row in (LessonEnrollment.objects.filter(term_id__in=term_ids)
                .values('lesson_id', 'term_id').annotate(n=Count('id'))):
        counts[(row['lesson_id'], row['term_id'])] = row['n']

    # Active lessons, plus any since-retired lesson that still had swimmers in
    # one of these terms — otherwise last term's numbers would not add up.
    enrolled_lesson_ids = {lesson_id for lesson_id, _ in counts}
    lessons = (Product.objects.filter(active=True) | Product.objects.filter(id__in=enrolled_lesson_ids))
    lessons = lessons.select_related('category').distinct().order_by('day_of_week', 'start_time', 'category__name')

    rows = []
    totals = {term.id: {'enrolled': 0, 'places': 0} for _, term in terms}
    for lesson in lessons:
        cells = []
        for _, term in terms:
            enrolled = counts[(lesson.id, term.id)]
            # A lesson counts towards a term's capacity if it was running then:
            # it is active, or it has swimmers in that term.
            running = lesson.active or enrolled > 0
            places = lesson.num_places or 0
            if running:
                totals[term.id]['enrolled'] += enrolled
                totals[term.id]['places'] += places
            pct = _fill_pct(enrolled, places) if running else None
            cells.append({
                'enrolled': enrolled,
                'places': lesson.num_places,
                'running': running,
                'pct': pct,
                'bar_width': min(pct or 0, 100),
            })
        rows.append({
            'lesson': lesson,
            'category': lesson.category.short_name or lesson.category.name,
            'day': lesson.get_day_of_week_display(),
            'time': lesson.start_time.strftime('%H:%M') if lesson.start_time else '',
            'active': lesson.active,
            'cells': cells,
        })

    term_summaries = []
    for label, term in terms:
        t = totals[term.id]
        term_summaries.append({
            'label': label,
            'term': term,
            'enrolled': t['enrolled'],
            'places': t['places'],
            'pct': _fill_pct(t['enrolled'], t['places']),
        })

    chart_data = {
        'labels': [f"{s['label']} ({s['term'].start_date:%d %b} – {s['term'].end_date:%d %b %Y})"
                   if s['term'].start_date and s['term'].end_date else s['label']
                   for s in term_summaries],
        'enrolled': [s['enrolled'] for s in term_summaries],
        'places': [s['places'] for s in term_summaries],
    }

    context = {
        'term_summaries': term_summaries,
        'rows': rows,
        'chart_data': chart_data,
    }
    return render(request, template_name, context)


# ---------------------------------------------------------------------------
# Daily activity
# ---------------------------------------------------------------------------

def _activity_periods(today=None):
    """(label, start, end) for today, yesterday and this week (Monday to today), in local time."""
    today = today or localtime(now()).date()

    def start_of(day):
        return make_aware(datetime.datetime.combine(day, datetime.time.min))

    tomorrow = today + timedelta(days=1)
    return [
        ('Today', start_of(today), start_of(tomorrow)),
        ('Yesterday', start_of(today - timedelta(days=1)), start_of(today)),
        ('This week', start_of(today - timedelta(days=today.weekday())), start_of(tomorrow)),
    ]


def _period_counts(queryset, periods, field='created', distinct=None):
    """How many rows fall in each period, or how many distinct ``distinct`` values."""
    values = []
    for _, start, end in periods:
        qs = queryset.filter(**{f'{field}__gte': start, f'{field}__lt': end})
        values.append(qs.values(distinct).distinct().count() if distinct else qs.count())
    return values


def _paid_orders(model, periods):
    """([order count], [revenue]) per period for one order model."""
    # A refund leaves paid=True, so it is excluded by status.
    qs = model.objects.filter(paid=True).exclude(payment_status='refunded')
    orders, revenue = [], []
    for _, start, end in periods:
        agg = qs.filter(created__gte=start, created__lt=end).aggregate(n=Count('id'), total=Sum('amount'))
        orders.append(agg['n'])
        revenue.append(agg['total'] or Decimal('0'))
    return orders, revenue


def _checkout_funnel(start, end):
    """Customers who reached the payment page between ``start`` and ``end``, and how it ended.

    Checkout creates the order and then sends the customer to BOIPA, so an order is
    a visit to the payment page. Counted in people, not orders: an unpaid attempt and
    a successful retry is one finished checkout, and also counts as a retry. Declines
    are not split out: BOIPA does not report them back, so they would always read 0.
    Orders for €0 (fully couponed) never reach BOIPA and are left out, as are orders
    staff placed for a customer.
    """
    started, finished, unpaid = set(), set(), set()
    for model, _ in ORDER_MODELS.values():
        orders = model.objects.filter(created__gte=start, created__lt=end, amount__gt=0,
                                      user__is_staff=False)
        started.update(orders.values_list('user_id', flat=True))
        finished.update(orders.filter(paid=True).values_list('user_id', flat=True))
        unpaid.update(orders.filter(paid=False).values_list('user_id', flat=True))
    return {'started': len(started), 'finished': len(finished),
            'retried': len(finished & unpaid), 'left': len(started - finished)}


@staff_member_required
def activity_report(request, template_name='admin/financeadmin/activity_report.html'):
    """What happened on the site today, yesterday and this week."""
    from django.contrib.auth import get_user_model
    from custom_admins.financeadmin import finance_admin_site
    from lessons_bookings.models import LessonEnrollment
    from schools_bookings.models import ScoEnrollment
    from users.models import ActiveDay, LoginEvent

    User = get_user_model()
    periods = _activity_periods()

    def counts(queryset, field='created', distinct=None):
        return _period_counts(queryset, periods, field, distinct)

    def row(label, values, money=False, hint=''):
        return {'label': label, 'values': values, 'money': money, 'hint': hint}

    order_rows = {key: _paid_orders(model, periods) for key, (model, _) in ORDER_MODELS.items()}

    def total(index):
        return [sum(col) for col in zip(*(order_rows[key][index] for key in order_rows))]

    logins = LoginEvent.objects.all()
    active = ActiveDay.objects.all()
    staff_changes = {'changed_by__is_staff': True}
    sections = [
        ('🏊 Public swims', [
            row('Paid orders', order_rows['swim'][0]),
            row('Revenue', order_rows['swim'][1], money=True),
            row('Check-ins', counts(Order.objects.all(), field='checked_in_at')),
        ]),
        ('📚 Lessons', [
            row('Paid orders', order_rows['lesson'][0]),
            row('Revenue', order_rows['lesson'][1], money=True),
            row('New enrollments', counts(LessonEnrollment.objects.all())),
        ]),
        ('🏫 Schools', [
            row('Paid orders', order_rows['school'][0]),
            row('Revenue', order_rows['school'][1], money=True),
            row('New enrollments', counts(ScoEnrollment.objects.all())),
        ]),
        ('💶 All orders', [
            row('Paid orders', total(0)),
            row('Revenue', total(1), money=True, hint='Refunded orders are left out'),
        ]),
        ('👪 Customers', [
            row('Active customers', counts(active.filter(user__is_staff=False), field='date', distinct='user'),
                hint='Used the site while logged in'),
            row('Logins', counts(logins.filter(user__is_staff=False))),
            row('Customers who logged in', counts(logins.filter(user__is_staff=False), distinct='user')),
            row('New sign-ups', counts(User.objects.filter(is_staff=False), field='date_joined')),
        ]),
        ('🧑‍💼 Staff', [
            row('Active staff', counts(active.filter(user__is_staff=True), field='date', distinct='user'),
                hint='Used the site while logged in'),
            row('Logins', counts(logins.filter(user__is_staff=True))),
            row('Staff who logged in', counts(logins.filter(user__is_staff=True), distinct='user')),
            row('Lesson enrollments changed', counts(LessonEnrollment.objects.filter(**staff_changes), field='updated'),
                hint='Added, moved or edited by a staff member'),
            row('School enrollments changed', counts(ScoEnrollment.objects.filter(**staff_changes), field='updated')),
        ]),
    ]

    first_login = LoginEvent.objects.order_by('created').values_list('created', flat=True).first()
    first_active = ActiveDay.objects.order_by('date').values_list('date', flat=True).first()
    context = {
        **finance_admin_site.each_context(request),
        'title': 'Daily Activity',
        'periods': periods,
        'sections': sections,
        'logins_since': first_login,
        'active_since': first_active,
    }
    return render(request, template_name, context)


# ---------------------------------------------------------------------------
# Live dashboard
# ---------------------------------------------------------------------------

DASHBOARD_DAYS = 14
NEARLY_FULL_PCT = 90
RECENT_CHAT_QUESTIONS = 8

# ChatbotQuery.response_type, in the order the chart stacks them.
CHAT_TYPES = {
    'FAQ': 'FAQ answer',
    'FAQ_HEDGED': 'FAQ, unsure',
    'GPT': 'AI model',
    'BLOCKED': 'Blocked',
}

# What chat questions are about, by keyword: the first topic whose words appear
# wins, so the specific topics come before the catch-all "when/today" one.
# Keywords match at the start of a word, so "book" also catches "booking".
CHAT_TOPICS = [
    ('Prices & discounts', ('price', 'cost', 'how much', 'fee', 'euro', 'discount', 'student', 'oap',
                            'senior', 'half price', 'rate', 'pay', 'cheap', 'free')),
    ('Masters, aqua & other classes', ('master', 'aqua', 'lifeguard', 'life guard', 'party', 'parties',
                                       'club', 'coached', 'intens', 'training', 'team')),
    ('Pool, facilities & what to bring', ('locker', 'shower', 'changing', 'water', 'warm', 'heat', 'facilit',
                                          'parking', 'towel', 'goggle', 'trunks', 'baby', 'toilet', 'hair',
                                          'hat', 'swim cap', 'wear', 'bring', 'length', 'width',
                                          'busy', 'busiest')),
    ('Booking & changes', ('book', 'rebook', 'cancel', 'change', 'wait list', 'waiting list', 'waitlist',
                           'register', 'sign up', 'sign my', 'enrol', 'order', 'refund', 'login', 'log in',
                           'account', 'pause', 'holiday', 'member')),
    ('Lesson levels & ages', ('level', 'beginner', 'improver', 'prover', 'stage', 'year old', 'age', 'kids',
                              'child', 'adult', 'learn', 'difference')),
    ('Swim times & opening', ('time', 'today', 'tomorrow', 'tonight', 'open', 'closed', 'timetable',
                              'schedule', 'when', 'available', 'availability', 'walk in', 'monday',
                              'tuesday', 'wednesday', 'thursday', 'friday', 'saturday', 'sunday', 'weekend',
                              'christmas', 'term', 'session')),
]
CHAT_TOPIC_PATTERNS = [
    (name, re.compile(r'\b(?:' + '|'.join(re.escape(word) for word in words) + ')', re.IGNORECASE))
    for name, words in CHAT_TOPICS
]
TOP_CHAT_TOPICS = 3


def _chat_topic(message):
    for name, pattern in CHAT_TOPIC_PATTERNS:
        if pattern.search(message):
            return name
    return None


def _chat_summary(chats):
    """All-time totals and the most common topics. Blocked messages are left out of the topics."""
    from collections import Counter

    types = dict(chats.values_list('response_type').annotate(n=Count('id')))
    total = sum(types.values())
    if not total:
        return None
    messages = chats.exclude(response_type='BLOCKED').values_list('message', flat=True)
    topics = Counter(_chat_topic(message) for message in messages)
    asked = sum(topics.values()) or 1
    unsorted = topics.pop(None, 0)
    faq = types.get('FAQ', 0) + types.get('FAQ_HEDGED', 0)
    top = topics.most_common(TOP_CHAT_TOPICS)
    return {
        'total': total,
        'since': chats.order_by('timestamp').values_list('timestamp', flat=True).first(),
        'faq_pct': round(faq * 100 / total),
        # The bar is scaled to the most common topic, so the three are easy to compare.
        'top': [{'name': name, 'count': n, 'pct': round(n * 100 / asked), 'bar': round(n * 100 / top[0][1])}
                for name, n in top],
        'unsorted_pct': round(unsorted * 100 / asked),
    }


CHAT_RATING_DAYS = 30
RECENT_UNHELPFUL = 5


def _chat_ratings(chats, today):
    """Visitors' thumbs up and down, or None if no answer has ever been rated.

    The breakdown covers the last CHAT_RATING_DAYS, split by where the answer
    came from, since a poor FAQ answer is fixed by editing the FAQ and a poor AI
    answer usually by adding one. 'lifetime' is the running total since ratings
    began, so the card still shows something in a quiet month.
    """
    from chatbot.helpers.gpt import render_model_markdown
    from chatbot.models import ChatbotQuery

    ever_rated = chats.filter(rating__isnull=False)
    first_rated = ever_rated.order_by('rated_at').values_list('rated_at', flat=True).first()
    if first_rated is None:
        return None
    since = make_aware(datetime.datetime.combine(today - timedelta(days=CHAT_RATING_DAYS - 1), datetime.time.min))
    rated = ever_rated.filter(rated_at__gte=since)

    def counts(qs):
        helpful = qs.filter(rating=ChatbotQuery.HELPFUL).count()
        unhelpful = qs.filter(rating=ChatbotQuery.UNHELPFUL).count()
        total = helpful + unhelpful
        return {'helpful': helpful, 'unhelpful': unhelpful,
                'pct': round(helpful * 100 / total) if total else None}

    unhelpful = rated.filter(rating=ChatbotQuery.UNHELPFUL).order_by('-rated_at')[:RECENT_UNHELPFUL]
    return {
        'days': CHAT_RATING_DAYS,
        'lifetime': counts(ever_rated),
        'lifetime_since': first_rated,
        'all': counts(rated),
        'faq': counts(rated.filter(response_type__in=['FAQ', 'FAQ_HEDGED'])),
        'ai': counts(rated.filter(response_type='GPT')),
        'unhelpful': [{'when': chat.rated_at, 'kind': CHAT_TYPES.get(chat.response_type, chat.response_type),
                       'type': chat.response_type, 'message': chat.message,
                       # Rendered so the template's striptags drops markdown as well as HTML.
                       'response': render_model_markdown(chat.response)}
                      for chat in unhelpful],
    }


def _term_fill(term):
    """How full a term's lessons are, overall and per category.

    Uses the Lesson Enrollments report's rule: a lesson is running in a term if
    it is active or has swimmers in it, and only running lessons count places.
    """
    from lessons.models import Product
    from lessons_bookings.models import LessonEnrollment

    counts = dict(LessonEnrollment.objects.filter(term=term)
                  .values_list('lesson_id').annotate(n=Count('id')))
    lessons = (Product.objects.filter(active=True) | Product.objects.filter(id__in=list(counts)))
    lessons = lessons.select_related('category').distinct()

    enrolled_total = places_total = full = nearly_full = 0
    categories = defaultdict(lambda: {'enrolled': 0, 'places': 0})
    for lesson in lessons:
        enrolled = counts.get(lesson.id, 0)
        if not (lesson.active or enrolled):
            continue
        places = lesson.num_places or 0
        enrolled_total += enrolled
        places_total += places
        category = categories[lesson.category.short_name or lesson.category.name]
        category['enrolled'] += enrolled
        category['places'] += places
        pct = _fill_pct(enrolled, places)
        if pct is not None and pct >= 100:
            full += 1
        elif pct is not None and pct >= NEARLY_FULL_PCT:
            nearly_full += 1

    by_category = sorted(
        ({'name': name, **c, 'pct': _fill_pct(c['enrolled'], c['places'])}
         for name, c in categories.items() if c['places']),
        key=lambda c: -c['pct'],
    )
    return {
        'enrolled': enrolled_total,
        'places': places_total,
        'pct': _fill_pct(enrolled_total, places_total),
        'categories': by_category,
        'full': full,
        'nearly_full': nearly_full,
    }


def _daily_series(queryset, field, days, amount=None):
    """Per local day over ``days``: row counts, or the sum of ``amount``."""
    start = make_aware(datetime.datetime.combine(days[0], datetime.time.min))
    totals = defaultdict(int)
    columns = [field, amount] if amount else [field]
    for row in queryset.filter(**{f'{field}__gte': start}).values_list(*columns):
        day = localtime(row[0]).date()
        totals[day] += (row[1] or 0) if amount else 1
    return [totals[day] for day in days]


DIAL_ARC_LENGTH = 282.74  # the dial's semicircle: pi * radius 90


def _dial(title, value, maximum, caption, empty='No data yet', target=None, target_label=''):
    """One half-circle gauge. The needle stops at full; the label shows the real %.

    ``target`` is a percentage to mark on the ring, e.g. last term's fill.
    """
    pct = _fill_pct(value, maximum)
    shown = min(pct or 0, 100)
    if pct is None:
        level = 'none'
    elif pct >= NEARLY_FULL_PCT:
        level = 'high'
    elif pct >= 50:
        level = 'mid'
    else:
        level = 'low'
    return {
        'title': title,
        'value': value,
        'max': maximum,
        'pct': pct,
        'level': level,
        'angle': round(-90 + 1.8 * shown, 1),
        'arc': round(DIAL_ARC_LENGTH * shown / 100, 2),
        'caption': caption,
        'empty': empty,
        'target': target,
        'target_label': target_label,
        'target_angle': None if target is None else round(-90 + 1.8 * min(target, 100), 1),
    }


# What each dial counts, shown from the "i" beside its title.
DIAL_INFO = {
    'term': 'Class places taken this term, out of every place in the classes that are running. '
            'Counts places, not children: a swimmer in two classes fills two places.',
    'next_term': 'Class places already booked for next term, by rebooking or a new booking. '
                 'Counts places, so a swimmer booked into two classes counts twice.',
    'rebooked': 'This term’s swimmers who already have at least one place next term. Counts each child once, '
                'so it can be a little lower than places booked. Newcomers are not counted here.',
    'schools': 'Swimmers enrolled in school classes for the school terms running today, out of the places '
               'on those classes.',
    'checkouts': 'Families who reached the payment page this week and went on to pay. A family counts once, '
                 'however many tries it took. Orders staff placed and orders for €0 are left out.',
    'swims': 'Places paid for in today’s public swim sessions, out of the places on offer today. '
             'Refunded orders are left out.',
    'attendance': 'Swimmers marked present or late today, out of everyone on a register opened today. '
                  'Swimmers not yet marked count against it.',
    'staff_2fa': 'Active staff accounts that have an authenticator app set up for two-factor sign-in.',
    'guardian_2fa': 'Current customer accounts with a swimmer that have an authenticator app set up. '
                    'Archived accounts (no activity for 3 years, or never used since the move from the old '
                    'website) are left out.',
    'guardian_email': 'Current customer accounts with a swimmer whose email address is confirmed, by our email '
                      'link or by signing in with Google. Archived accounts are left out.',
}


def _live_dials(today):
    """The dashboard's dials, keyed so a page can show just some of them.

    Each is a dial, or None when it does not apply (no current or next term).
    Also returns the current term and its fill, which the dashboard reuses.
    """
    from anseo.models import AttendanceEntry
    from lessons_bookings.models import LessonEnrollment, Term
    from swims.models import PublicSwimProduct
    from swims_orders.models import OrderItem as SwimOrderItem

    today_period, _, week_period = _activity_periods(today)
    live = {'term': None, 'next_term': None, 'rebooked': None, 'schools': None}
    live_next_fill = None

    current_term = Term.get_current_term()
    this_fill = _term_fill(current_term) if current_term else None
    if this_fill:
        # Marked with last term's fill. Its places are counted the same way, so a
        # lesson added since counts against last term too.
        previous_term = Term.get_previous_term()
        last_pct = _term_fill(previous_term)['pct'] if previous_term else None
        live['term'] = _dial('This term’s lessons', this_fill['enrolled'], this_fill['places'],
                             'places filled', target=last_pct,
                             target_label=f'Last term: {last_pct}%' if last_pct is not None else '')

    swim_places = (PublicSwimProduct.objects.filter(available=True, day_of_week=today.weekday())
                   .aggregate(n=Sum('num_places'))['n'] or 0)
    swimmers_booked = (SwimOrderItem.objects.filter(order__paid=True, order__booking=today)
                       .exclude(order__payment_status='refunded')
                       .aggregate(n=Sum('quantity'))['n'] or 0)
    live['swims'] = _dial('Today’s public swims', swimmers_booked, swim_places,
                          'swim places paid for', empty='No public swims today')

    # Swimmers left as Not Marked count too, so a half-done register shows.
    on_today = AttendanceEntry.objects.filter(roll__window_start__gte=today_period[1],
                                              roll__window_start__lt=today_period[2])
    attended = on_today.filter(status__in=[AttendanceEntry.PRESENT, AttendanceEntry.LATE]).count()
    unmarked = on_today.filter(status=AttendanceEntry.UNKNOWN).count()
    live['attendance'] = _dial('Swimmers’ attendance today', attended, on_today.count(),
                               f'present or late · {unmarked} not marked',
                               empty='No registers marked yet today')

    next_term = Term.get_next_term()
    if next_term:
        next_fill = live_next_fill = _term_fill(next_term)
        live['next_term'] = _dial('Next term booked', next_fill['enrolled'], next_fill['places'],
                                  f'places booked · starts {next_term.start_date.day} {next_term.start_date:%b}')
        if current_term:
            # Rebooked: this term's swimmers who already have a place next term,
            # whichever class it is in. Counted in swimmers, not places.
            here = LessonEnrollment.objects.filter(term=current_term).order_by()
            rebooked = (LessonEnrollment.objects.filter(term=next_term, swimling_id__in=here.values('swimling_id'))
                        .order_by().values('swimling_id').distinct().count())
            live['rebooked'] = _dial('Rebooked for next term', rebooked,
                                     here.values('swimling_id').distinct().count(),
                                     'swimmers from this term have a place next term')

    # Schools: places in the school terms running today, counted as lessons are —
    # a class counts if it is active for one of those schools or has swimmers in it.
    from schools.models import ScoLessons
    from schools_bookings.models import ScoEnrollment, ScoTerm

    school_terms = ScoTerm.objects.filter(start_date__lte=today, end_date__gte=today)
    school_ids = [school_id for school_id in school_terms.values_list('school_id', flat=True) if school_id]
    if school_terms.exists():
        in_class = dict(ScoEnrollment.objects.filter(term__in=school_terms).order_by()
                        .values_list('lesson_id').annotate(n=Count('id')))
        school_places = (ScoLessons.objects.filter(Q(active=True, school_id__in=school_ids) | Q(id__in=list(in_class)))
                         .aggregate(n=Sum('num_places'))['n'] or 0)
        live['schools'] = _dial('School places filled', sum(in_class.values()), school_places,
                                'places in school terms running now', empty='No places set on school classes')

    # Two-factor: an authenticator app counts; recovery codes alone come with one anyway.
    from allauth.mfa.models import Authenticator
    from django.contrib.auth import get_user_model

    active = get_user_model().objects.filter(is_active=True)
    with_app = set(Authenticator.objects.filter(type=Authenticator.Type.TOTP).values_list('user_id', flat=True))
    staff_ids = set(active.filter(is_staff=True).values_list('id', flat=True))
    # Archived families (users.retention: 3 years quiet, or never used since the
    # WordPress import) still have active logins but will not set anything up,
    # so counting them would only drag the dials down. Shown, not hidden.
    with_swimmer = active.filter(is_staff=False, swimling__isnull=False)
    guardian_ids = set(with_swimmer.filter(archived_at__isnull=True).values_list('id', flat=True))
    archived_count = with_swimmer.filter(archived_at__isnull=False).values('id').distinct().count()
    guardian_caption = 'current accounts with a swimmer'
    if archived_count:
        guardian_caption += f' · {archived_count:,} archived not counted'
    live['staff_2fa'] = _dial('Staff with 2FA', len(staff_ids & with_app), len(staff_ids),
                              'active staff accounts')
    live['guardian_2fa'] = _dial('Guardians with 2FA', len(guardian_ids & with_app), len(guardian_ids),
                                 guardian_caption, empty='No guardian accounts')

    # Confirmed email, counted as users.adapters.email_confirmed counts it: a verified
    # address, or Google having verified the same one (recorded only once they next
    # load a page, so counted here from Google's own data too).
    from allauth.account.models import EmailAddress
    from allauth.socialaccount.models import SocialAccount
    from users.adapters import google_verified_email

    confirmed = set(EmailAddress.objects.filter(user_id__in=guardian_ids, verified=True,
                                                email__iexact=F('user__email'))
                    .values_list('user_id', flat=True))
    for account in SocialAccount.objects.filter(user_id__in=guardian_ids, provider='google').select_related('user'):
        if google_verified_email(account) == account.user.email.lower():
            confirmed.add(account.user_id)
    live['guardian_email'] = _dial('Guardians with confirmed email', len(confirmed), len(guardian_ids),
                                   guardian_caption, empty='No guardian accounts')

    funnel = _checkout_funnel(week_period[1], week_period[2])
    live['checkouts'] = _dial('Checkouts finished this week', funnel['finished'], funnel['started'],
                              f"families who reached payment · {funnel['retried']} needed more than "
                              f"one try · {funnel['left']} left", empty='No checkouts yet this week')

    for key, info in DIAL_INFO.items():
        if live.get(key):
            live[key]['info'] = info
    live.update(current_term=current_term, this_fill=this_fill, next_fill=live_next_fill)
    return live


def _taught_lessons(term, lesson_ids):
    """Which of these lessons have an instructor for the term.

    Instructors are assigned through either model; see instructors.utils.
    """
    from instructors.models import InstructorAssignment
    from lessons_bookings.models import LessonAssignment

    taught = set(InstructorAssignment.objects.filter(term=term, lesson_id__in=lesson_ids)
                 .values_list('lesson_id', flat=True))
    taught |= set(LessonAssignment.objects.filter(term=term, lessons__in=lesson_ids)
                  .values_list('lessons', flat=True))
    return taught


def _unstaffed_week(today):
    """Classes with swimmers but no instructor over the next seven days.

    Days the pool is closed for lessons are left out. A week can straddle two
    terms, so each day is read from the term it falls in.
    """
    from lessons.models import Product
    from lessons_bookings.models import LessonEnrollment, Term
    from timetable.closures import closure_for, closures_between

    days = [today + timedelta(days=n) for n in range(7)]
    closures = closures_between(days[0], days[-1])
    unstaffed_by_term = {}
    for term in Term.objects.filter(start_date__lte=days[-1], end_date__gte=days[0]):
        swimmers = dict(LessonEnrollment.objects.filter(term=term).order_by()
                        .values_list('lesson_id').annotate(n=Count('id')))
        lessons = (Product.objects.filter(id__in=set(swimmers) - _taught_lessons(term, swimmers))
                   .select_related('category').order_by('start_time'))
        unstaffed_by_term[term] = [(lesson, swimmers[lesson.id]) for lesson in lessons]

    rows = []
    for day in days:
        if closure_for('lesson', day, closures):
            continue
        for term, lessons in unstaffed_by_term.items():
            if not (term.start_date <= day <= term.end_date):
                continue
            rows += [{'day': day, 'start': lesson.start_time, 'end': lesson.end_time,
                      'name': lesson.category.name, 'swimmers': count}
                     for lesson, count in lessons if lesson.day_of_week == day.weekday()]
            break
    return rows


def _whats_on(today):
    """Today's timetable in brief: public swims, lessons and school classes.

    Read from the timetable alone. Nothing records closures or bank holidays, so on
    a day the pool is shut the usual classes still show; the page says "as timetabled".
    """
    from django.urls import reverse
    from lessons.models import Product
    from lessons_bookings.models import LessonEnrollment, Term
    from schools.models import ScoLessons
    from schools_bookings.models import ScoEnrollment, ScoTerm
    from swims.models import PublicSwimProduct
    from swims_orders.models import OrderItem as SwimOrderItem

    weekday = today.weekday()

    # Paid swimmers per session, counted as the swims dial counts them.
    booked = dict(SwimOrderItem.objects.filter(order__paid=True, order__booking=today)
                  .exclude(order__payment_status='refunded')
                  .order_by().values_list('order__product_id').annotate(n=Sum('quantity')))
    swims = [
        {'start': swim.start_time, 'end': swim.end_time, 'name': swim.category.name,
         'booked': booked.get(swim.id, 0), 'places': swim.num_places or 0}
        for swim in (PublicSwimProduct.objects.filter(available=True, day_of_week=weekday)
                     .select_related('category').order_by('start_time'))
    ]

    # Lessons: one line, as there are a couple of dozen classes on a weekday.
    lessons = None
    term = Term.get_current_term()
    if term:
        swimmers = dict(LessonEnrollment.objects.filter(term=term, lesson__day_of_week=weekday)
                        .order_by().values_list('lesson_id').annotate(n=Count('id')))
        if swimmers:
            times = Product.objects.filter(id__in=swimmers).values_list('start_time', 'end_time')
            taught = _taught_lessons(term, swimmers)
            unstaffed = (Product.objects.filter(id__in=set(swimmers) - taught)
                         .select_related('category').order_by('start_time'))
            lessons = {
                'classes': len(swimmers),
                'swimmers': sum(swimmers.values()),
                'start': min(start for start, _ in times),
                'end': max(end for _, end in times),
                'unstaffed': [{'start': lesson.start_time, 'end': lesson.end_time,
                               'name': lesson.category.name,
                               'swimmers': swimmers[lesson.id]} for lesson in unstaffed],
                'url': f"{reverse('dashboard:admin_lessons_list')}?day={weekday}",
            }

    # School classes with swimmers in a term that is running today.
    school_terms = ScoTerm.objects.filter(start_date__lte=today, end_date__gte=today)
    school_swimmers = dict(ScoEnrollment.objects.filter(term__in=school_terms, lesson__day_of_week=weekday)
                           .order_by().values_list('lesson_id').annotate(n=Count('id')))
    schools = [
        {'start': lesson.start_time, 'end': lesson.end_time,
         'name': lesson.school.name if lesson.school else str(lesson.category),
         'swimmers': school_swimmers[lesson.id]}
        for lesson in (ScoLessons.objects.filter(id__in=school_swimmers)
                       .select_related('school', 'category').order_by('start_time'))
    ]

    return {'swims': swims, 'lessons': lessons, 'schools': schools, 'no_term': term is None,
            'empty': not (swims or lessons or schools)}


def _marked_class_days(since):
    """(lesson id, class date) for every class with something marked since a date.

    The tablet dates a roll when it is marked, so anseo.views.class_day gives a
    catch-up back to the class it is for.
    """
    from anseo.models import AttendanceEntry
    from anseo.views import class_day

    rolls = (AttendanceEntry.objects.exclude(status=AttendanceEntry.UNKNOWN)
             # A range rather than __date, which needs MySQL's time zone tables.
             .filter(roll__window_start__gte=make_aware(datetime.datetime.combine(since, datetime.time.min)))
             .values_list('roll__product_id', 'roll__product__day_of_week', 'roll__window_start')
             .distinct())
    return {(lesson_id, class_day(localtime(start).date(), day_of_week))
            for lesson_id, day_of_week, start in rolls}


def _lessons_on(term, day):
    """The classes with swimmers on a day of a term, in start-time order."""
    from lessons_bookings.models import LessonEnrollment

    return list(LessonEnrollment.objects.filter(term=term, lesson__day_of_week=day.weekday())
                .values('lesson_id', 'lesson__name', 'lesson__start_time')
                .annotate(swimmers=Count('id')).order_by('lesson__start_time', 'lesson__name'))


def _lesson_instructors(term):
    """Instructor names by lesson id for a term."""
    from lessons_bookings.models import LessonAssignment

    instructors = defaultdict(list)
    for assignment in LessonAssignment.objects.filter(term=term).select_related('instructor').prefetch_related('lessons'):
        for lesson in assignment.lessons.all():
            instructors[lesson.id].append(assignment.instructor.get_full_name())
    return instructors


def _unrecorded_registers(today, current_time, weeks_back=0):
    """Classes that have run in a week with nothing marked on their register.

    Leaves out classes on a closed day and ones that haven't started yet.
    """
    from lessons_bookings.models import Term
    from timetable.closures import closure_for, closures_between

    monday = today - timedelta(days=today.weekday() + 7 * weeks_back)
    sunday = monday + timedelta(days=6)
    closures = closures_between(monday, sunday)
    marked = _marked_class_days(monday)
    rows, due = [], 0
    for offset in range(7):
        day = monday + timedelta(days=offset)
        term = Term.objects.filter(start_date__lte=day, end_date__gte=day).first()
        if day > today or not term or closure_for('lesson', day, closures):
            continue
        lessons = _lessons_on(term, day)
        if day == today:
            lessons = [row for row in lessons
                       if not row['lesson__start_time'] or row['lesson__start_time'] <= current_time]
        due += len(lessons)
        instructors = _lesson_instructors(term)
        rows += [{'day': day, 'time': row['lesson__start_time'], 'name': row['lesson__name'],
                  'swimmers': row['swimmers'], 'instructors': ', '.join(instructors[row['lesson_id']]),
                  'lesson_id': row['lesson_id'], 'term_id': term.id}
                 for row in lessons if (row['lesson_id'], day) not in marked]
    return {'rows': rows, 'due': due, 'monday': monday, 'sunday': sunday}


def _register_grid(today, current_time, include_last_week=True):
    """This week's classes, and optionally last week's, as boxes filled in once a register is taken.

    Each box is taken, missed or later (hasn't started). Only taken and missed
    count, and a closed day has its label instead of boxes.
    """
    from django.urls import reverse
    from lessons_bookings.models import Term
    from timetable.closures import CLOSURE_LABELS, closure_for, closures_between

    this_monday = today - timedelta(days=today.weekday())
    last_monday = this_monday - timedelta(days=7)
    closures = closures_between(last_monday, this_monday + timedelta(days=6))
    marked = _marked_class_days(last_monday)
    instructors_by_term = {}

    periods = [('This week', this_monday)]
    if include_last_week:
        periods.append(('Last week', last_monday))

    weeks = []
    for title, monday in periods:
        days = []
        taken = due = 0
        for offset in range(7):
            day = monday + timedelta(days=offset)
            term = Term.objects.filter(start_date__lte=day, end_date__gte=day).first()
            lessons = _lessons_on(term, day) if term else []
            if not lessons:
                continue
            closure = closure_for('lesson', day, closures)
            if closure:
                days.append({'date': day, 'closed': CLOSURE_LABELS[closure.affects], 'boxes': []})
                continue
            if term.id not in instructors_by_term:
                instructors_by_term[term.id] = _lesson_instructors(term)
            boxes = []
            for row in lessons:
                start = row['lesson__start_time']
                if (row['lesson_id'], day) in marked:
                    state = 'taken'
                elif day > today or (day == today and start and start > current_time):
                    state = 'later'
                else:
                    state = 'missed'
                taken += state == 'taken'
                due += state != 'later'
                boxes.append({
                    'lesson_id': row['lesson_id'],
                    'name': row['lesson__name'],
                    'instructors': ', '.join(instructors_by_term[term.id][row['lesson_id']]),
                    'state': state,
                    # A future class has no register to open yet.
                    'url': reverse('anseo:phone_roll', args=[row['lesson_id'], day.isoformat()])
                    if day <= today else None,
                })
            days.append({'date': day, 'closed': None, 'boxes': boxes})
        weeks.append({'title': title, 'monday': monday, 'days': days, 'taken': taken, 'due': due})
    return weeks


def _term_attendance(term):
    """How well attended a term's classes are, from the registers taken so far."""
    from anseo.models import AttendanceEntry

    totals = (AttendanceEntry.objects.exclude(status=AttendanceEntry.UNKNOWN).filter(roll__term=term)
              .aggregate(marked=Count('id'), registers=Count('roll', distinct=True),
                         attended=Count('id', filter=Q(status__in=[AttendanceEntry.PRESENT, AttendanceEntry.LATE]))))
    if not totals['marked']:
        return {'registers': 0}
    return {
        'registers': totals['registers'],
        'pct': round(totals['attended'] / totals['marked'] * 100),
        'per_class': round(totals['attended'] / totals['registers'], 1),
    }


@staff_member_required
def unrecorded_registers(request, template_name='admin/financeadmin/unrecorded_registers.html'):
    """Classes with no register taken, this week or last week."""
    from custom_admins.financeadmin import finance_admin_site

    current = localtime(now())
    last_week = request.GET.get('week') == 'last'
    context = {
        **finance_admin_site.each_context(request),
        'title': 'Unrecorded registers',
        'last_week': last_week,
        **_unrecorded_registers(current.date(), current.time(), weeks_back=1 if last_week else 0),
    }
    return render(request, template_name, context)


SECURITY_INCIDENTS_SHOWN = 10

# Which section of the Live Dashboard each dial (by key) and tile (by label) is in.
DASHBOARD_SECTIONS = [
    ('enrolments', 'Enrolments', ('term', 'next_term', 'rebooked', 'schools', 'checkouts'),
     ('New enrolments', 'Joined waiting list', 'New customers', 'New guardians')),
    ('security', 'Security', ('staff_2fa', 'guardian_2fa', 'guardian_email'),
     ('Customers logged in', 'Chat messages refused', 'Attackers blocked')),
    ('operations', 'Operations', ('swims', 'attendance'),
     ('Swim check-ins', 'Timetable views', 'Homepage views', 'Book clicks', 'Calendar views', 'FAQ views')),
    ('admin', 'Admin', (),
     ('Customers active', 'Managers active', 'Other staff active', 'AI chat questions', 'Live Dashboard opens')),
    ('finance', 'Finance', (), ('Revenue', 'Paid orders')),
    ('reviews', 'Google reviews', (), ('New Google reviews',)),  # only when set up
]


def _coupon_totals(week_period):
    """Coupon money for the dashboard: totals only, never codes or names.

    Unused counts single-use fixed coupons, the only kind with a balance that
    goes down. A multi-use coupon keeps its balance however often it is used, and
    a percentage has no euro value until it is spent, so neither has a remaining
    value to add up.
    """
    from coupons.models import Coupon, CouponRedemption

    current = now()
    with_balance = Coupon.objects.filter(discount_type='fixed', multi_use=False, balance_remaining__gt=0)

    def unused(coupons):
        totals = coupons.aggregate(value=Sum('balance_remaining'), count=Count('id'))
        return {'value': totals['value'] or Decimal('0'), 'count': totals['count']}

    # An unpaid order's redemption is not confirmed, and hasn't spent anything.
    redeemed = CouponRedemption.objects.filter(confirmed=True)

    def used(redemptions):
        totals = redemptions.aggregate(value=Sum('redeemed_amount'), count=Count('id'))
        return {'value': totals['value'] or Decimal('0'), 'count': totals['count']}

    return {
        'unused': unused(with_balance.filter(active=True, valid_from__lte=current, valid_to__gte=current)),
        'expired': unused(with_balance.filter(valid_to__lt=current)),
        'used_week': used(redeemed.filter(redeemed_at__gte=week_period[1], redeemed_at__lt=week_period[2])),
        'used_all': used(redeemed),
        'multi_use': Coupon.objects.filter(multi_use=True, active=True, valid_to__gte=current).count(),
    }


UNPAID_DAYS = 7


def _money_attention(today):
    """Money that may need someone to look at it: counts and euro, never names.

    Unpaid orders are checkouts started in the last week and still not paid a day
    later. Unmatched are paid orders the Reconciliation page lists as problems,
    less the ones for €0.
    Refunds have no date of their own, so they are counted by when the order was placed.
    """
    current = now()
    since = today - timedelta(days=DASHBOARD_DAYS - 1)
    since_start = make_aware(datetime.datetime.combine(since, datetime.time.min))

    def total(querysets):
        totals = [qs.aggregate(value=Sum('amount'), count=Count('id')) for qs in querysets]
        return {'value': sum((t['value'] or Decimal('0') for t in totals), Decimal('0')),
                'count': sum(t['count'] for t in totals)}

    models = [model for model, _ in ORDER_MODELS.values()]
    # An order for €0 (fully couponed) never goes to BOIPA, so it has nothing to match.
    results, _ = _classify_orders(since, today)
    problems = [r['order_amount'] for r in results if r['category'] != 'matched' and r['order_amount']]
    return {
        'unpaid': total(model.objects.filter(paid=False, amount__gt=0,
                                             created__gte=current - timedelta(days=UNPAID_DAYS),
                                             created__lt=current - timedelta(days=1)) for model in models),
        'unmatched': {'value': sum(problems, Decimal('0')), 'count': len(problems)},
        'refunded': total(model.objects.filter(paid=True, payment_status='refunded', created__gte=since_start)
                          for model in models),
        'since': since,
    }


def _phase_now(term, today):
    """Where lesson booking stands today, and the next date that changes it."""
    from utils.constants import PHASE_DETAILS

    if not term:
        return None
    milestones = [(term.rebooking_date, 'rebooking opens'), (term.pause_date, 'booking pauses'),
                  (term.booking_date, 'booking opens to all'), (term.end_date, 'term ends')]
    upcoming = sorted((day, what) for day, what in milestones if day and day > today)
    phase = {'label': PHASE_DETAILS.get(term.determine_phase(), {}).get('label', 'No booking phase'), 'next': None}
    if upcoming:
        day, what = upcoming[0]
        phase.update(next=what, next_date=day, days=(day - today).days)
    return phase


def _fill_level(pct):
    """The colour band a fill percentage falls in, as the dials use: low, mid or high."""
    return 'high' if pct >= NEARLY_FULL_PCT else 'mid' if pct >= 50 else 'low'


def _level_boxes(this_fill, next_fill, term, today):
    """Ready each level of this term's fill for its box on the dashboard.

    Adds the box's height and colour, how many are waiting, and, once rebooking
    has opened, the same level's fill next term to compare it with.
    """
    waiting = _waiting_by_level()
    rebooking_open = bool(next_fill and term.rebooking_date and today >= term.rebooking_date)
    next_levels = {c['name']: c for c in next_fill['categories']} if rebooking_open else {}
    for category in this_fill['categories']:
        category.update(waiting=waiting.get(category['name'], 0), bar=min(category['pct'], 100),
                        level=_fill_level(category['pct']))
        coming = next_levels.get(category['name'])
        if coming:
            category['next'] = {'enrolled': coming['enrolled'], 'places': coming['places'], 'pct': coming['pct'],
                                'bar': min(coming['pct'], 100), 'level': _fill_level(coming['pct'])}
    this_fill['compares_next'] = rebooking_open


def _waiting_by_level():
    """Swimmers waiting now per level, named as _term_fill names its levels."""
    from waiting_list.models import WaitingList

    waiting = defaultdict(int)
    for short_name, name, count in (WaitingList.objects.filter(completed=False).order_by()
                                    .values_list('product__category__short_name', 'product__category__name')
                                    .annotate(n=Count('id'))):
        waiting[short_name or name] += count
    return waiting


STUCK_FROM_TERMS = 3   # the table's first row
STUCK_TOP_TERMS = 5    # its last row: this many terms or more


def _stuck_by_terms(term):
    """How many of a term's swimmers have been at one level for 3, 4 and 5+ terms running."""
    from django.urls import reverse
    from dashboard.views import STAGNANT_TERMS, stagnant_runs

    if not term:
        return None
    lengths = [len(run) for run in stagnant_runs(term, minimum=STUCK_FROM_TERMS).values()]
    counts = defaultdict(int)
    for length in lengths:
        counts[min(length, STUCK_TOP_TERMS)] += 1
    rows = [{'terms': f'{n} terms' if n < STUCK_TOP_TERMS else f'{n} terms or more', 'count': counts[n]}
            for n in range(STUCK_FROM_TERMS, STUCK_TOP_TERMS + 1)]
    longest = max(lengths, default=0)
    return {'rows': rows, 'longest': longest, 'longest_count': lengths.count(longest),
            'listed_from': STAGNANT_TERMS, 'url': reverse('dashboard:swimling_stagnation')}


def _chat_budget():
    """Paid AI model calls so far against the site-wide caps (chatbot.helpers.budget)."""
    from chatbot.helpers import budget

    hour_cap, day_cap = budget._limits()
    today = budget.spent_today()
    return {'today': today, 'day_cap': day_cap, 'hour': budget.spent_this_hour(), 'hour_cap': hour_cap,
            'bar': min(_fill_pct(today, day_cap) or 0, 100)}


@staff_member_required
def _count_dashboard_open(request, today):
    """Add one to today's Live Dashboard count for whoever is looking.

    Not while hijacking a user: that's someone else's session, not a real open.
    """
    from finances.models import DashboardOpen

    user = request.user
    if request.method != 'GET' or not user.is_authenticated or getattr(user, 'is_hijacked', False):
        return
    if DashboardOpen.objects.filter(user=user, date=today).update(count=F('count') + 1):
        return
    try:
        with transaction.atomic():
            DashboardOpen.objects.create(user=user, date=today, count=1)
    except IntegrityError:  # another request made today's row first
        DashboardOpen.objects.filter(user=user, date=today).update(count=F('count') + 1)


def _dashboard_opens(periods):
    """The Live Dashboard opens tile: totals per period, and who opened it this week."""
    from finances.models import DashboardOpen

    # Periods run midnight to midnight local time, so their dates are the days they cover.
    totals = [DashboardOpen.objects.filter(date__gte=start.date(), date__lt=end.date())
              .aggregate(n=Sum('count'))['n'] or 0 for _, start, end in periods]
    _, week_start, week_end = periods[-1]
    people = (DashboardOpen.objects.filter(date__gte=week_start.date(), date__lt=week_end.date())
              .values('user__first_name', 'user__email').annotate(n=Sum('count')).order_by('-n', 'user__first_name'))
    who = ' · '.join(f"{p['user__first_name'] or p['user__email'].split('@')[0]} {p['n']}" for p in people)
    return totals, (f'This week: {who}' if who else 'Nobody yet this week')


def _dashboard_opens_info():
    """The Live Dashboard opens tile's "i": when counting began, and what counts."""
    from finances.models import DashboardOpen

    first = DashboardOpen.objects.order_by('date').values_list('date', flat=True).first()
    since = f"Counted from {first:%-d %B %Y}; earlier opens weren't recorded." if first else ''
    return f'{since} Every load of this page counts, refreshes included.'.strip()


def live_dashboard(request, template_name='admin/financeadmin/dashboard.html'):
    """Live numbers for today and this week, as dials, tiles and charts."""
    from django.contrib.auth import get_user_model
    from django.urls import reverse
    from anseo.models import AttendanceEntry
    from chatbot.helpers.gpt import render_model_markdown
    from chatbot.models import ChatbotQuery
    from custom_admins.financeadmin import finance_admin_site
    from custom_admins.panels import settings_site
    from lessons_bookings.models import LessonEnrollment, Term
    from schools_bookings.models import ScoEnrollment
    from swims.models import PublicSwimProduct
    from swims_orders.models import OrderItem as SwimOrderItem
    from timetable.year import year_flags
    from users.models import ActiveDay, LoginEvent
    from waiting_list.models import WaitingList

    User = get_user_model()
    today = localtime(now()).date()
    today_period, _, week_period = _activity_periods(today)
    periods = [today_period, week_period]  # tiles show today and this week
    _count_dashboard_open(request, today)  # first, so this visit counts in its own tile
    opens, opens_by = _dashboard_opens(periods)

    # --- Dials -------------------------------------------------------------
    live = _live_dials(today)
    current_term, this_fill = live['current_term'], live['this_fill']
    dials = [live[key] for key in ('term', 'checkouts', 'swims', 'attendance', 'next_term', 'rebooked', 'schools',
                                   'staff_2fa', 'guardian_2fa', 'guardian_email') if live[key]]
    if this_fill:
        _level_boxes(this_fill, live['next_fill'], current_term, today)

    # --- Tiles -------------------------------------------------------------
    order_rows = [_paid_orders(model, periods) for model, _ in ORDER_MODELS.values()]
    customers = {'user__is_staff': False}
    staff = {'user__is_staff': True}
    managers = {'user__is_staff': True, 'user__groups__name': 'Manager'}

    def tile(label, values, money=False, hint='', info=''):
        return {'label': label, 'today': values[0], 'week': values[1], 'money': money, 'hint': hint, 'info': info}

    tiles = [
        tile('Revenue', [sum(col) for col in zip(*(r[1] for r in order_rows))], money=True,
             hint='Refunds left out'),
        tile('Paid orders', [sum(col) for col in zip(*(r[0] for r in order_rows))]),
        tile('New customers', _period_counts(User.objects.filter(is_staff=False), periods, 'date_joined')),
        tile('New guardians', _period_counts(User.objects.filter(is_staff=False, swimling__isnull=False).distinct(),
                                             periods, 'date_joined'),
             hint='New customers who have added a swimmer'),
        tile('Customers logged in', _period_counts(LoginEvent.objects.filter(**customers), periods,
                                                   distinct='user')),
        tile('Customers active', _period_counts(ActiveDay.objects.filter(**customers), periods, 'date',
                                                distinct='user'), hint='Used the site while logged in'),
        tile('Managers active', _period_counts(ActiveDay.objects.filter(**managers), periods, 'date',
                                               distinct='user'), hint='Used the site while logged in'),
        tile('Other staff active', _period_counts(ActiveDay.objects.filter(**staff).exclude(**managers), periods,
                                                  'date', distinct='user')),
        tile('New enrolments', [a + b for a, b in zip(
            _period_counts(LessonEnrollment.objects.all(), periods),
            _period_counts(ScoEnrollment.objects.all(), periods))], hint='Lessons and schools'),
        tile('Swim check-ins', _period_counts(Order.objects.all(), periods, 'checked_in_at')),
        tile('Joined waiting list', _period_counts(WaitingList.objects.all(), periods, 'created_at'),
             hint=f'{WaitingList.objects.filter(completed=False).count()} waiting now'),
        tile('Live Dashboard opens', opens, hint=opens_by, info=_dashboard_opens_info()),
    ]

    # Timetable use (timetable.visits): counts per day, staff and bots left out.
    from timetable.models import PageVisit
    from timetable.visits import visit_totals

    def visits(*pages):
        return [visit_totals(pages, localtime(start).date(), localtime(end).date()) for _, start, end in periods]

    week_start, week_end = localtime(week_period[1]).date(), localtime(week_period[2]).date()
    tabs = {page: visit_totals([page], week_start, week_end)
            for page in (PageVisit.TAB_SWIMS, PageVisit.TAB_LESSONS, PageVisit.TAB_CALENDAR)}
    tiles += [
        tile('Timetable views', visits(PageVisit.TIMETABLE),
             hint=(f"Tabs this week: {tabs[PageVisit.TAB_SWIMS]} swims, {tabs[PageVisit.TAB_LESSONS]} lessons, "
                   f"{tabs[PageVisit.TAB_CALENDAR]} calendar")),
        tile('Homepage views', visits(PageVisit.HOME), hint='With the "Today at the pool" card'),
        tile('Book clicks', visits(PageVisit.BOOK_TIMETABLE, PageVisit.BOOK_HOME),
             hint=(f"This week: {visit_totals([PageVisit.BOOK_TIMETABLE], week_start, week_end)} from the "
                   f"timetable, {visit_totals([PageVisit.BOOK_HOME], week_start, week_end)} from the homepage")),
        tile('Calendar views', visits(PageVisit.TAB_CALENDAR), hint="The timetable's 12-month calendar tab"),
        tile('FAQ views', visits(PageVisit.FAQ_SWIMS, PageVisit.FAQ_LESSONS),
             hint=(f"This week: {visit_totals([PageVisit.FAQ_SWIMS], week_start, week_end)} public swims, "
                   f"{visit_totals([PageVisit.FAQ_LESSONS], week_start, week_end)} lessons. "
                   "FAQ pop-ups on the timetable")),
    ]

    chats = ChatbotQuery.objects.all()
    week_chats =dict(chats.filter(timestamp__gte=week_period[1], timestamp__lt=week_period[2])
                      .values_list('response_type').annotate(n=Count('id')))
    tiles.append(tile(
        'AI chat questions', _period_counts(chats, periods, 'timestamp'),
        hint=(f"This week: {week_chats.get('GPT', 0)} by the AI model, "
              f"{week_chats.get('FAQ', 0) + week_chats.get('FAQ_HEDGED', 0)} from the FAQ"),
    ))
    from security.models import SecurityIncident

    tiles += [
        tile('Chat messages refused', _period_counts(chats.filter(response_type='BLOCKED'), periods, 'timestamp'),
             hint='Abusive messages the chatbot turned down'),
        tile('Attackers blocked', _period_counts(SecurityIncident.objects.filter(kind__in=SecurityIncident.BLOCKS),
                                                 periods, 'created'),
             hint='Scanners, form spam and chat abuse'),
    ]
    chat_summary = _chat_summary(chats)
    recent_chats = [
        {
            'when': chat.timestamp,
            'kind': CHAT_TYPES.get(chat.response_type, chat.response_type),
            'type': chat.response_type,
            # Blocked messages are abusive by definition; the full text is in the admin.
            'message': '' if chat.response_type == 'BLOCKED' else chat.message,
            # Stored as markdown (model) or HTML (FAQ); rendered and sanitised like the chat widget.
            'response': mark_safe(render_model_markdown(chat.response)) if chat.response else '',
            'lessons': chat.source == 'public_lesson',
            'customer': bool(chat.user_id),
            'rating': chat.rating,
        }
        for chat in chats.order_by('-timestamp')[:RECENT_CHAT_QUESTIONS]
    ]
    chat_ratings = _chat_ratings(chats, today)

    # --- Charts ------------------------------------------------------------
    days = [today - timedelta(days=n) for n in range(DASHBOARD_DAYS - 1, -1, -1)]
    logins = LoginEvent.objects.all()
    chart_data = {
        'days': [f'{day:%a} {day.day}' for day in days],
        'customer_logins': _daily_series(logins.filter(**customers), 'created', days),
        'staff_logins': _daily_series(logins.filter(**staff), 'created', days),
        'signups': _daily_series(User.objects.filter(is_staff=False), 'date_joined', days),
        'revenue': {
            label: [float(v) for v in _daily_series(
                model.objects.filter(paid=True).exclude(payment_status='refunded'), 'created', days, 'amount')]
            for model, label in ORDER_MODELS.values()
        },
        'chats': {
            label: _daily_series(chats.filter(response_type=key), 'timestamp', days)
            for key, label in CHAT_TYPES.items()
        },
    }

    # Google reviews: only once the Places API key and place are set up.
    google = google_reviews.latest_snapshot()
    if google:
        tiles.append(tile('New Google reviews', google_reviews.new_review_counts(periods),
                          hint=f'{google.rating or "–"}★ from {google.review_count} reviews'))

    tiles_by_label = {t['label']: t for t in tiles}
    sections = {
        key: {'key': key, 'title': title, 'dials': [live[d] for d in dial_keys if live[d]],
              'tiles': [tiles_by_label[label] for label in tile_labels]}
        for key, title, dial_keys, tile_labels in DASHBOARD_SECTIONS
        if key != 'reviews' or google
    }

    def link(label, name):
        return {'label': label, 'url': reverse(name)}

    # Not everyone who can open this page can open the coupons or the incident
    # list (Full-Timers can't), so only offer the links that will work for them.
    coupons_url = (reverse('finance:coupons_coupon_changelist')
                   if request.user.has_perm('coupons.view_coupon') else None)
    sections['operations']['register_grid'] = _register_grid(today, localtime(now()).time())
    sections['operations']['term_attendance'] = _term_attendance(current_term) if current_term else None
    sections['enrolments']['links'] = [link('Lesson Enrollments', 'finance:lesson_enrollments')]
    sections['operations']['links'] = [link('Classes with unrecorded registers', 'finance:unrecorded_registers')]
    sections['finance']['links'] = [link('Revenue report', 'finance:revenue_report'),
                                    link('Reconciliation', 'finance:reconciliation'),
                                    *([{'label': 'All coupons', 'url': coupons_url}] if coupons_url else []),
                                    link('Daily Activity', 'finance:activity_report')]
    # Newsletter: Mailchimp's own figures, cached for a few hours (finances.mailchimp_stats).
    newsletter = mailchimp_stats.summary()
    if newsletter:
        # Just above Finance, in the jump links as on the page.
        ordered = {}
        for key, section in sections.items():
            if key == 'finance':
                ordered['newsletter'] = {'key': 'newsletter', 'title': 'Newsletter', 'dials': [], 'tiles': []}
            ordered[key] = section
        sections = ordered
    if google and google.maps_url:
        sections['reviews']['links'] = [{'label': 'All reviews on Google', 'url': google.maps_url}]
    if settings_site.has_permission(request) and request.user.has_perm('security.view_securityincident'):
        sections['security']['links'] = [link('All incidents', 'settings:security_securityincident_changelist')]

    context = {
        **finance_admin_site.each_context(request),
        'title': 'Live Dashboard',
        'today': today,
        'week_start': week_period[1],
        'dials': dials,
        'whats_on': _whats_on(today),
        'year_strip': year_flags(today),
        'tiles': tiles,
        'sections': sections,
        'incidents': SecurityIncident.objects.all()[:SECURITY_INCIDENTS_SHOWN],
        'coupons': _coupon_totals(week_period),
        'coupons_url': coupons_url,
        'money': _money_attention(today),
        'phase': _phase_now(current_term, today),
        'chat_budget': _chat_budget(),
        'unstaffed_week': _unstaffed_week(today),
        'unstaffed_url': reverse('dashboard:admin_lessons_list'),
        'stuck': _stuck_by_terms(current_term),
        'term': current_term,
        'term_fill': this_fill,
        'recent_chats': recent_chats,
        'chat_summary': chat_summary,
        'chat_ratings': chat_ratings,
        # The chat log lives in Settings, which Full-Timers cannot open.
        'chat_log_url': (reverse('settings:chatbot_chatbotquery_changelist')
                         if settings_site.has_permission(request) else None),
        'chart_data': chart_data,
        'google_reviews': google,
        # How people find the pool on Google: needs the Business Profile sign-in too.
        'google_performance': google_performance.summary() if google else None,
        'newsletter': newsletter,
        'newsletter_opted_in': mailchimp_stats.opted_in_on_site() if newsletter else 0,
    }
    return render(request, template_name, context)
