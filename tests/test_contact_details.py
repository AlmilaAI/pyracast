from __future__ import annotations

import time

import pytest

from pyracast.contact_details import contains_contact_details


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        # Plain text and calendar dates are not contact details.
        ("", False),
        ("Ticaret Masasi 100 MW", False),
        ("2026-12-29", False),
        ("2026.12.29", False),
        ("29-12-2026", False),
        ("29.12.2026", False),
        ("Call again on 2026-12-29 or 29.12.2026 after settlement.", False),
        # Emails: valid and invalid boundaries including multiple @ signs.
        ("desk@example.tr", True),
        ("Mail: trader@hidden.tr,", True),
        ("(user@example.com)", True),
        ("a@@b.c", True),
        ("@a@b.c", True),
        ("@a.b", False),
        ("a@b.", False),
        ("a@.c", False),
        ("a@b@c.", False),
        ("user @ example.com", False),
        ("no-at-sign.example.com", False),
        # Phone spans: valid numbers, whitespace/punctuation, leading/trailing non-digits.
        ("+90 532 123 45 67", True),
        ("+90\u00a0532\u00a0123\u00a045\u00a067", True),
        ("(0532) 123-45-67", True),
        ("05321234567", True),
        ("123 4567", True),
        ("12345678", True),
        ("1234\n5678", True),
        ("  ( - ) 123 4567 ( - )  ", True),
        ("Call on 2026-12-29 at 0532 444 55 66", True),
        ("2026-12-291", True),
        # Phone non-matches: too few digits, too short span, separators only.
        ("  ( - )  ", False),
        ("1234567", False),
        ("123   456", False),
        ("100.5 MW (2026)", False),
        # Unicode decimal digits count; superscripts (non-decimal) do not.
        ("\u0660\u0665\u0663\u0662 \u0661\u0662\u0663 \u0664\u0665 \u0666\u0667", True),
        ("123456\u00b2\u00b2", False),
    ],
)
def test_contains_contact_details_cases(text: str, expected: bool) -> None:
    assert contains_contact_details(text) is expected


@pytest.mark.parametrize(
    ("label", "builder", "expected"),
    [
        ("repeated_at", lambda n: "@" * n + "a", False),
        ("long_email_prefix", lambda n: "a" * n + "@b", False),
        ("short_digit_runs", lambda n: "a123456 " * (n // 8), False),
        ("separator_flood", lambda n: "1" + " -()." * (n // 5) + "2", False),
    ],
)
def test_contains_contact_details_scales_linearly(
    label: str,
    builder: object,
    expected: bool,
) -> None:
    assert callable(builder)
    batch = 8
    # The fastest of several runs: a busy machine only ever adds time.
    fastest: dict[int, float] = {}
    for size in (12_500, 25_000, 50_000):
        payload = str(builder(size))
        assert contains_contact_details(payload) is expected
        samples: list[float] = []
        for _ in range(9):
            started = time.process_time()
            for _ in range(batch):
                result = contains_contact_details(payload)
                assert result is expected
            samples.append(time.process_time() - started)
        fastest[size] = min(samples)

    assert fastest[50_000] / batch < 1.0, (
        f"{label!r} took {fastest[50_000] / batch:.4f}s per call at n=50_000"
    )
    ratio = fastest[50_000] / max(fastest[12_500], 1e-4)
    assert ratio <= 8.0, (
        f"{label!r} 4x CPU ratio {ratio:.2f} exceeded linear bound "
        f"(12.5k={fastest[12_500]:.6f}s, 25k={fastest[25_000]:.6f}s, 50k={fastest[50_000]:.6f}s)"
    )
