"""Typed booking permissions. Semantic authorization is source-cited at runtime."""
from dataclasses import dataclass
import re
from source_rules import TextAuthority, Target


@dataclass(frozen=True)
class BookingContract:
    mode: str
    authority: TextAuthority
    max_options: int | None = None
    option_limit_ids: tuple[str, ...] = ()
    target: Target | None = None


@dataclass(frozen=True)
class HistoricalProjection:
    delivery_id: str
    authority: TextAuthority


def projection_authorized(quote):
    """Validate formula dimensions after the runtime model identifies the authorization."""
    text = quote.lower().replace("_", " ")
    return all(re.search(pattern, text) for pattern in (
        r"\b(?:historical|observed|previous|prior|past|earlier|last)\b",
        r"\b(?:outcomes?|orders?|units?|conversions?|results?|yield)\b",
        r"\b(?:price|spend|budget|dollars?|reservation|quote)\b",
        r"\b(?:floor|whole)\b|round\w*[^.]{0,45}\bdown\b|discard[^.]*fraction"))


def single_option_required(quote):
    return bool(re.search(r"\b(?:at most one|only one|select one|choose one|book one)\b", quote, re.I))


def indivisible_authorized(quote):
    """A spend cap or instruction to book a slot does not make it a whole block."""
    return bool(re.search(
        r"\b(?:no partial (?:blocks?|placements?|reservations?)|"
        r"complete blocks?|indivisible|full[- ]budget alternatives?|"
        r"entire reservations?|whole blocks?)\b", quote, re.I))
