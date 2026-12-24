import pytest

from evalkit.core.quotes import quote_found

RESULT = (
    '{"results":[{"id":"EY-121","title":"Laser, for glaucoma","score":0.62,"n":32.0},{"id":"B"}]}'
)


@pytest.mark.parametrize(
    ("quote", "text"),
    [
        ("the FULL time", "Use them for the **full** time."),
        ("24% up on a year-on-year basis", "24% up on a year-on-\\nyear basis"),
        ("“12 hours”", 'fast for "12 hours" before'),
        ("won 11 … in Tarnby", "They won 11 of their 14 games in Tarnby"),
        ("₹893.4 crore", "operating cash \\u20b9893.4 crore"),
        ('{"id":"EY-121","title":"Laser, for glaucoma","n":32.0}', RESULT),
        ('"score": 0.62', RESULT),
        ('\\"score\\":0.62', RESULT),
        ("price is $5", "the price is $5, or $50 for ten"),
        ("5", "from 1.5 to 5."),
        ("1 | 2", "| 1 | 2 |"),
    ],
)
def test_a_quote_is_found_whatever_its_spacing_marks_or_escapes(quote, text):
    assert quote_found(quote, text)


@pytest.mark.parametrize(
    ("quote", "text"),
    [
        ("", "anything"),
        ("**", "anything"),
        ("10 hours", "fast for 12 hours"),
        ("price is $5", "the price is $50"),
        ("total: 120", "total: 12000"),
        ("12", "| 1 | 2 |"),
        ("1 2", "12"),
        ("55,324", "2,55,324"),
        ("612", "612.40"),
        ('"amount":40', '{"amount":400}'),
        ("in Tarnby … won 11", "They won 11 of their 14 games in Tarnby"),
        ('"score":0.7', RESULT),
        ('"id":"B","title":"Laser, for glaucoma"', RESULT),
    ],
)
def test_words_that_are_not_there_are_not_found(quote, text):
    assert not quote_found(quote, text)
