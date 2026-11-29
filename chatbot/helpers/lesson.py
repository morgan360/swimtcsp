import logging
from datetime import timedelta

from lessons.models import Product

from utils.context_processors import get_term_info

logger = logging.getLogger(__name__)


def format_booking_phase():
    """Which booking window is open right now, and what opens next.

    "How do I rebook?" is one of the most common questions, and the useful part
    of the answer is whether rebooking is open *today* — not a term date the
    customer has to interpret. The site already works this out for its own
    banners; the bots were only ever given raw dates.

    get_term_info takes a request purely to satisfy the context-processor
    signature and never reads it.
    """
    try:
        summary = get_term_info(None).get("phase_summary") or {}
    except Exception as exc:
        logger.error("Booking phase unavailable: %s", exc)
        return ""

    current, following = summary.get("current") or {}, summary.get("next") or {}

    # Between terms there is no phase, but the site still returns a "current"
    # entry labelled Unknown with an empty "next". Rendering those verbatim put
    # "Booking stage right now: **Unknown**" into the prompt, so a phase is only
    # included when it is genuinely identified.
    if not current.get("id") or current.get("label") in (None, "", "Unknown"):
        return ""

    lines = [
        f"- Booking stage right now: **{current['label']}**"
        + (f", until **{current['until']}**" if current.get("until") else "")
    ]
    if following.get("label"):
        lines.append(
            f"- Next stage: **{following['label']}**"
            + (f", opening **{following['starts']}**" if following.get("starts") else "")
        )
    return "\n".join(lines)


def _day(d):
    return d.strftime("%d %b %Y")


def format_term_dates(current_term, next_term):
    """The lesson term dates, labelled with the term each one is for.

    A term's rebooking, pause and booking dates are when booking for the term
    *after* it opens: term 61 (Oct-Dec) holds the dates for booking January.
    The bot used to get them headed "Current lesson term", so it told parents
    booking for a term opened when that term was almost over; and it got the
    next term's own dates as "Next lesson term", which are really for the term
    after that. Only the current term's dates are about booking anything a
    customer can book now, so the next term's are left out.

    The steps follow how the cart picks a term (shopping_cart.views): before
    rebooking, bookings are for the current term; during rebooking and the
    pause, swimmers already in a class this term rebook into the next one;
    from public booking, everyone books the next term.
    """
    if not current_term:
        if next_term and next_term.start_date and next_term.end_date:
            return (f"Next lesson term: {_day(next_term.start_date)} to {_day(next_term.end_date)}. "
                    "There is no lesson term running today.")
        return ""

    lines = []
    if current_term.start_date and current_term.end_date:
        lines.append(f"Current lesson term: {_day(current_term.start_date)} to {_day(current_term.end_date)}.")
    if current_term.assessment_date:
        lines.append(f"- Swimmer assessments in this term: {_day(current_term.assessment_date)}")

    rebooking, pause, booking = current_term.rebooking_date, current_term.pause_date, current_term.booking_date
    if not (rebooking or booking):
        lines.append("Booking dates for the next term have not been set yet.")
        return "\n".join(lines)

    if next_term and next_term.start_date and next_term.end_date:
        heading = f"Booking for the NEXT lesson term ({_day(next_term.start_date)} to {_day(next_term.end_date)})"
    else:
        heading = "Booking for the NEXT lesson term"
    lines.append(f"\n{heading}. These dates are for booking the next term, not the current one:")
    if rebooking:
        lines.append(f"- Until {_day(rebooking)}: lessons booked are for the current term.")
        ends = pause or booking
        until = f" to {_day(ends - timedelta(days=1))}" if ends else ""
        lines.append(f"- Rebooking, {_day(rebooking)}{until}: swimmers already in a class this term "
                     "rebook their place for the next term from the Swimling Dashboard. "
                     "New swimmers cannot book the next term yet.")
    if pause and booking:
        lines.append(f"- Booking paused, {_day(pause)} to {_day(booking - timedelta(days=1))}: "
                     "online lesson booking is closed while classes are arranged.")
    if booking:
        lines.append(f"- Public booking, from {_day(booking)}: anyone, including new swimmers, "
                     "can book the next term.")
    return "\n".join(lines)


def get_active_lessons():
    return Product.objects.filter(active=True).order_by("day_of_week", "start_time")

# How Product.get_price_for_term charges, in words. Without it the bot could
# only quote a full-term price to someone joining mid-term, who pays less.
PRICING_NOTE = (
    "- Prices are per swimmer. Booking after a term has started, you pay only for "
    "the lessons left in the term, at the per-lesson price, and never more than "
    "the full-term price."
)


def _euro(amount):
    return f"€{amount:.0f}" if amount == amount.to_integral_value() else f"€{amount:.2f}"


def _price(lesson):
    """'€12 a lesson, €132 a full term', or '' when the class has no price set."""
    parts = []
    if lesson.weekly_price:
        parts.append(f"{_euro(lesson.weekly_price)} a lesson")
    if lesson.price:
        parts.append(f"{_euro(lesson.price)} a full term")
    return ", ".join(parts)


def format_lesson_summary(lessons):
    """One line per level: the days it runs, its times and its price.

    The chat on every page of the site is the swims bot, so most lesson
    questions arrive there, and it was given no lessons at all: asked "Price
    for lessons?", it could only say it didn't know. A line per class (over 150)
    would swamp its prompt, so it gets this summary instead.
    """
    levels = {}
    for lesson in lessons:
        level = levels.setdefault(lesson.category.name, {
            'days': set(), 'starts': [], 'ends': [], 'weekly': set(), 'term': set()})
        level['days'].add(lesson.day_of_week)
        level['starts'].append(lesson.start_time)
        level['ends'].append(lesson.end_time)
        if lesson.weekly_price:
            level['weekly'].add(lesson.weekly_price)
        if lesson.price:
            level['term'].add(lesson.price)

    def span(values):
        low, high = min(values), max(values)
        return _euro(low) if low == high else f"{_euro(low)}–{_euro(high)}"

    lines = []
    for name, level in sorted(levels.items()):
        days = ", ".join(dict(Product.DAY_CHOICES)[day][:3] for day in sorted(level['days']))
        prices = []
        if level['weekly']:
            prices.append(f"{span(level['weekly'])} a lesson")
        if level['term']:
            prices.append(f"{span(level['term'])} a full term")
        lines.append(
            f"- **{name}**: {days}, {min(level['starts']).strftime('%H:%M')}–"
            f"{max(level['ends']).strftime('%H:%M')}"
            + (f" · {', '.join(prices)}" if prices else "")
        )
    return "\n".join(lines + [PRICING_NOTE]) if lines else ""
