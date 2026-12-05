"""One line for the homepage's "Today at the pool" card: what lesson booking is
doing now and what comes next. Same phase rules as Term.determine_phase, but
for a given day, with the dates people need.

A term's rebooking, pause and booking dates are for booking the term after it,
so the line names that next term by the month it starts.
"""
from datetime import timedelta

from django.urls import reverse

from lessons_bookings.models import Term

# How far ahead "Rebooking opens ..." is worth a line on the homepage.
BK_LEAD_DAYS = 14


def _day(d):
    return f"{d:%a} {d.day} {d:%b}"


def lesson_booking_status(today):
    term = (Term.objects.filter(start_date__lte=today, end_date__gte=today)
            .order_by('start_date').first())
    if not term or not term.rebooking_date or not term.booking_date:
        return None
    following = (Term.objects.filter(start_date__gt=today).order_by('start_date').first())
    for_term = f" for the {following.start_date:%B} term" if following else ""

    rebooking_ends = term.pause_date or term.booking_date
    dashboard = reverse('swimling_dashboard:guardian_dashboard')

    if today < term.rebooking_date:
        if (term.rebooking_date - today).days > BK_LEAD_DAYS:
            return None
        return {'kind': 'soon', 'icon': 'fa-calendar-day',
                'text': f"Lessons: rebooking{for_term} opens for current members on "
                        f"{_day(term.rebooking_date)}"}
    if today < rebooking_ends:
        text = (f"Lessons: rebooking{for_term} is open for current members until "
                f"{_day(rebooking_ends - timedelta(days=1))}")
        if term.booking_date >= rebooking_ends:
            text += f" · open to everyone from {_day(term.booking_date)}"
        return {'kind': 'rebooking', 'icon': 'fa-rotate', 'text': text,
                'link_url': dashboard, 'link_text': 'Rebook'}
    if today < term.booking_date:
        return {'kind': 'paused', 'icon': 'fa-circle-pause',
                'text': f"Lessons: classes{for_term} are being finalised · booking opens "
                        f"to everyone on {_day(term.booking_date)}"}
    return {'kind': 'open', 'icon': 'fa-circle-check',
            'text': f"Lessons: booking{for_term} is open to everyone",
            'link_url': reverse('lessons:lesson_list'), 'link_text': 'Book'}
