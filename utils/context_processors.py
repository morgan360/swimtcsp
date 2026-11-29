from datetime import datetime
from typing import Dict

from django.http import HttpRequest
from django.utils import timezone
from django.conf import settings
from datetime import datetime
from typing import Dict
from django.http import HttpRequest
from lessons_bookings.models import Term
from schools.models import ScoSchool
from schools_bookings.models import ScoTerm
from utils.terms_utils import (
    booking_pause_notice,
    get_term_context_data,
    public_booking_paused,
)
from utils.constants import PHASE_DETAILS

def get_term_info(request: HttpRequest) -> Dict[str, str]:
    data = get_term_context_data()

    current_term = data['current_term']
    next_term = data['next_term']
    previous_term = data['previous_term']
    today = data['today']

    def fmt(d):
        return d.strftime('%d %b %Y') if d else None

    start_date = fmt(current_term.start_date) if current_term else None
    end_date = fmt(current_term.end_date) if current_term else None
    rebooking_date = current_term.rebooking_date if current_term else None
    pause_date = current_term.pause_date if current_term else None
    booking_date = current_term.booking_date if current_term else None

    rebooking_date_fmt = fmt(rebooking_date)
    pause_date_fmt = fmt(pause_date)
    booking_date_fmt = fmt(booking_date)

    term_string = current_term.concatenated_term() if current_term else "No current term"
    previous_term_string = previous_term.concatenated_term() if previous_term else "Previous term not found"
    next_term_string = next_term.concatenated_term() if next_term else "Next term not found"

    # 🧠 Determine active modes
    active_modes = []

    # Every date on Term is nullable, and get_current_term() selects on start_date
    # and end_date alone — so a term can be the current one while its rebooking or
    # booking date is still blank. Comparing against None raises, and this runs as
    # a context processor, so it would take down every page on the site rather than
    # just the booking pages. Guard each comparison by the dates it actually uses,
    # the way Term.determine_phase already does.
    #
    # A missing date leaves active_modes empty, which reads as no phase: banners
    # disappear and the cart gate (which admits 'RB' only) refuses. Incomplete
    # dates therefore close booking rather than open it.
    #
    # pause_date is optional. When it is set, rebooking ends there instead of at
    # the booking date and 'PA' fills the gap: public lesson booking is closed
    # while classes are finalised. When it is blank, rebooking runs through to
    # the booking date exactly as it did before.
    if current_term:
        rebooking_ends = pause_date or booking_date
        if rebooking_date and today < rebooking_date:
            active_modes = ['BK']
        elif rebooking_date and rebooking_ends and rebooking_date <= today < rebooking_ends:
            active_modes = ['BK', 'RB']
        elif pause_date and booking_date and pause_date <= today < booking_date:
            # Deliberately not ['BK', 'PA'] — the pause closes booking outright,
            # so no other mode may stay active alongside it.
            active_modes = ['PA']
        elif booking_date and current_term.end_date and booking_date <= today <= current_term.end_date:
            active_modes = ['BN']

    # 📌 Choose dominant phase for backward compatibility (e.g., RB takes priority over BK)
    current_phase_id = (
        'BN' if 'BN' in active_modes else
        'PA' if 'PA' in active_modes else
        'RB' if 'RB' in active_modes else
        'BK' if 'BK' in active_modes else
        None
    )
    # Add these after computing active_modes and current_phase_id
    current_phase_label = PHASE_DETAILS.get(current_phase_id, {}).get('label', 'Unknown')
    # Rebooking ends at the pause when there is one, not at public booking; the
    # banner said "Rebooking until 10 Dec" while rebooking closed on 7 Dec.
    current_phase_end = (
        pause_date_fmt if current_phase_id == 'RB' and pause_date else
        booking_date_fmt if current_phase_id in ['BK', 'RB', 'PA'] else end_date
    )

    next_phase_id = None
    if current_phase_id == 'BK':
        next_phase_id = 'RB'
    elif current_phase_id == 'RB':
        next_phase_id = 'PA' if pause_date else 'BN'
    elif current_phase_id == 'PA':
        next_phase_id = 'BN'

    next_phase_label = PHASE_DETAILS.get(next_phase_id, {}).get('label', '')
    next_phase_start = (
        rebooking_date_fmt if next_phase_id == 'RB'
        else pause_date_fmt if next_phase_id == 'PA'
        else booking_date_fmt if next_phase_id == 'BN'
        else None
    )

    booking_paused = public_booking_paused(request, phase=current_phase_id)

    # Use meta to build display values
    banners = []
    for mode in active_modes:
        meta = PHASE_DETAILS.get(mode, {})
        message = meta.get('description', '').format(
            rebooking_date=rebooking_date_fmt,
            booking_date=booking_date_fmt,
            end_date=end_date
        )
        banners.append({
            'id': mode,
            'label': meta.get('label', 'Unknown'),
            'message': message,
            'bulma_class': meta.get('bulma_class', 'is-light'),
        })

    return {
        'today': today,
        'current_term_id': current_term.id if current_term else None,
        'current_term': term_string,
        'next_term_id': next_term.id if next_term else None,
        'next_term': next_term_string,
        'previous_term_id': previous_term.id if previous_term else None,
        'previous_term': previous_term_string,
        'start_date': start_date,
        'end_date': end_date,
        'rebooking_date': rebooking_date_fmt,
        'pause_date': pause_date_fmt,
        'booking_date': booking_date_fmt,
        'current_phase_id': current_phase_id,
        # Staff keep booking through the pause, so this is per-requester, not
        # just a property of the term.
        'booking_paused': booking_paused,
        'booking_pause_notice': booking_pause_notice(current_term) if booking_paused else None,
        'active_modes': active_modes,
        'banners': banners,
        'next_term_start': fmt(next_term.start_date) if next_term else None,
        'next_term_end': fmt(next_term.end_date) if next_term else None,
        'phase_summary': {
            'current': {
                'id': current_phase_id,
                'label': current_phase_label,
                'until': current_phase_end
            },
            'next': {
                'id': next_phase_id,
                'label': next_phase_label,
                'starts': next_phase_start
            }
        }
    }

def footer_message(request):
    return {
        'FOOTER_MESSAGE': settings.FOOTER_MESSAGE,
        'VERSION': settings.VERSION,
    }


def two_factor(request):
    """Whether two-factor is switched on, for the menu link to it."""
    return {'TCSP_MFA_ON': settings.TCSP_MFA_ON}


def email_confirmation_reminder(request):
    """
    The address a signed-in customer has not confirmed yet, for the reminder
    bar at the top of every page; empty once it is confirmed.

    Accounts from TCSP_EMAIL_VERIFICATION_FROM onwards cannot sign in without
    confirming, so this is for the older ones. Esther chose (2026-10-27) to ask
    them rather than make them: the bar never stops anyone booking. Not shown
    while staff are hijacking a customer, so they are not asked to confirm an
    address that is not theirs.

    Lazy, so the query only runs on pages that render the bar, not on every
    HTMX partial.
    """
    from django.utils.functional import SimpleLazyObject

    from users.adapters import email_confirmed

    session = getattr(request, 'session', {})

    def unconfirmed_email():
        user = getattr(request, 'user', None)
        if not (user and user.is_authenticated and user.email) or session.get('hijack_history'):
            return ''
        return '' if email_confirmed(user) else user.email

    return {
        'UNCONFIRMED_EMAIL': SimpleLazyObject(unconfirmed_email),
        'CONFIRMATION_EMAIL_SENT': session.get('confirmation_email_sent', False),
    }


def term_status_for_active_schools(request):
    today = timezone.now().date()
    terms = ScoTerm.objects.filter(
        school_id__in=ScoTerm.objects.values_list('school_id', flat=True).distinct()
    ).select_related('school')

    school_status = {}

    for term in terms:
        school_id = term.school_id

        if term.start_date <= today <= term.end_date:
            # Active school term
            school_status[school_id] = {
                'school_name': term.school.name,
                'term_status': 'active',
                'term_start_date': term.start_date,
                'term_end_date': term.end_date,
                'term_id': term.id,
                'is_active': term.is_active,
            }
        else:
            future_terms = ScoTerm.objects.filter(
                school_id=school_id, start_date__gt=today
            ).order_by('start_date')
            if future_terms.exists():
                next_term = future_terms.first()
                school_status[school_id] = {
                    'school_name': next_term.school.name,
                    'term_status': 'planned',
                    'term_start_date': next_term.start_date,
                    'term_end_date': next_term.end_date,
                    'term_id': next_term.id,
                    'is_active': next_term.is_active,
                }
            elif school_id not in school_status:
                school_status[school_id] = {
                    'school_name': term.school.name,
                    'term_status': 'not planned',
                    'term_start_date': None,
                    'term_end_date': None,
                    'term_id': None,
                    'is_active': False,
                }

    return {'school_term_status': school_status}


def get_latest_active_school_term(sco_role_number):
    """
    Get the active school term for booking.
    Returns any term marked as active, regardless of dates,
    to allow advance booking for future terms.
    """
    school = ScoSchool.objects.filter(sco_role_num=sco_role_number).first()
    if not school:
        return None
    return ScoTerm.objects.filter(
        school=school,
        is_active=True
    ).order_by('-start_date').first()