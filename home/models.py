import re

import bleach
from ckeditor.fields import RichTextField
from django.db import models
from django.utils import timezone


# Titles that say nothing; Esther tends to put the real headline as the body's
# first, bold line instead.
GENERIC_TITLES = {"latest news", "news", "notice", "update", "updates", "announcement"}
FIRST_BLOCK = re.compile(r"^\s*<(div|p|h[1-6])\b[^>]*>(.*?)</\1>", re.S | re.I)
NOTICE_TAGS = ["p", "strong", "b", "em", "i", "a", "ul", "ol", "li", "br"]


class Announcement(models.Model):
    """A single notice shown on the home page. Newest active one wins."""

    title = models.CharField(max_length=200)
    body = RichTextField(blank=True, help_text="Optional. One or two sentences.")
    link_url = models.URLField(blank=True, help_text="Optional. Where the button goes.")
    link_text = models.CharField(
        max_length=60, blank=True, help_text="Button label, e.g. 'Book now'."
    )
    is_active = models.BooleanField(
        default=False, help_text="Tick to show on the home page."
    )
    expires_on = models.DateField(
        null=True,
        blank=True,
        help_text=(
            "Optional. Last day the notice is shown — it disappears by itself "
            "the morning after. Leave blank to show until you untick 'Is active'."
        ),
    )
    created = models.DateTimeField(auto_now_add=True)
    updated = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-updated"]
        verbose_name = "Home page notice"

    def __str__(self):
        return self.title

    @property
    def has_expired(self):
        # localdate(), not now().date(): the site runs on Europe/Dublin, so
        # during Irish Summer Time a UTC date would roll the notice over an
        # hour early.
        return self.expires_on is not None and self.expires_on < timezone.localdate()

    def display(self):
        """(headline, body HTML) for the homepage card. The editor's inline
        styles (grey boxes, coloured text) are dropped so the card always looks
        like the site, and email addresses become links. A generic title gives
        way to a short first line of the body."""
        headline, body = self.title, self.body or ""
        first = FIRST_BLOCK.match(body)
        if first and self.title.strip().lower() in GENERIC_TITLES:
            text = bleach.clean(first.group(2), tags=[], strip=True).strip()
            if text and len(text) < 100:
                headline, body = text, body[first.end():]
        body = bleach.clean(body, tags=NOTICE_TAGS, attributes={"a": ["href", "title"]}, strip=True)
        body = bleach.linkify(body, parse_email=True)
        return headline, body.strip()

    @classmethod
    def current(cls):
        # Ticking a second notice active does not untick the first; the most
        # recently updated one simply wins, so there is no hidden side effect
        # on save. A blank expires_on never expires; a set one is the last day
        # shown, inclusive.
        return (
            cls.objects.filter(is_active=True)
            .filter(
                models.Q(expires_on__isnull=True)
                | models.Q(expires_on__gte=timezone.localdate())
            )
            .first()
        )
