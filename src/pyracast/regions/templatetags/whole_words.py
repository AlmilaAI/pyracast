from django import template

register = template.Library()


@register.filter
def whole_words(text: str) -> str:
    """Joins the parts of "e-posta", so a narrow heading does not break the line inside it."""
    return text.replace("-", "-\N{WORD JOINER}")
