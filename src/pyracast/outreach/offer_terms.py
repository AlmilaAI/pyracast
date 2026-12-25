"""What the offer's PDF says beside its values: one line of a template for each paragraph.
Changed words of terms or acceptance get files and a version of their own; an offer keeps the ones
it was sent with."""

from django.template.loader import render_to_string

from pyracast.outreach.offer_document import OfferDocument

TERMS_VERSION = "2027-01"


def paragraphs(template: str, offer: OfferDocument) -> list[str]:
    return render_to_string(f"offer/{template}.txt", {"offer": offer}).strip().splitlines()


def headed(template: str, offer: OfferDocument) -> list[tuple[str, str]]:
    lines = (line.partition("|") for line in paragraphs(template, offer))
    return [(heading, text) for heading, _, text in lines]
