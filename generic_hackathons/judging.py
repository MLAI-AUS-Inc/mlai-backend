"""Judging rules for live pitches: criteria, score checks and the ranking.

Organisers edit each event's criteria. A judge scores every criterion from MIN_SCORE to
MAX_SCORE; each criterion is then weighted to its `points`, so a team's weighted total is
out of the sum of the points (50 with the defaults). Scores are stored per judge and team as
{criterion id (as a string): whole number}.
"""

import hashlib
import secrets

MIN_SCORE = 0
MAX_SCORE = 5
MAX_CRITERIA = 10
MAX_POINTS = 100
MAX_COMMENT = 2000

# The semi-final rubric: (label, what to assess, maximum points after weighting).
DEFAULT_CRITERIA = [
    ('Innovation', 'Does the approach meaningfully improve on current alternatives?', 5),
    ('Usefulness', 'Does it address a real user need and a material problem?', 10),
    ('Viability', 'Is it scalable, cost-effective and easy to adopt?', 10),
    ('Technical', 'What has been built, and is the technical vision feasible?', 10),
    ('Business', 'Could it be implemented and attract support or funding?', 10),
    ('Sustainability', 'Will it reduce long-term environmental impact and endure?', 5),
]


def criterion_key(criterion):
    return str(criterion.id)


def criteria_payload(criteria):
    return [
        {
            'id': c.id,
            'key': criterion_key(c),
            'label': c.label,
            'help': c.help,
            'points': c.points,
            'min': MIN_SCORE,
            'max': MAX_SCORE,
        }
        for c in criteria
    ]


def max_total(criteria):
    return sum(c.points for c in criteria)


def _whole(value):
    if isinstance(value, bool):
        return None
    if isinstance(value, str) and value.strip().isdigit():
        return int(value.strip())
    if isinstance(value, float) and value.is_integer():
        return int(value)
    return value if isinstance(value, int) else None


def clean_scores(raw, criteria):
    """Return ({key: int}, None) when every criterion has a whole number in range, else (None, error)."""
    if not criteria:
        return None, 'Organisers have not set any judging criteria yet.'
    if not isinstance(raw, dict):
        return None, 'Send a score for every criterion.'
    cleaned = {}
    for c in criteria:
        key = criterion_key(c)
        value = _whole(raw.get(key))
        if value is None or not MIN_SCORE <= value <= MAX_SCORE:
            return None, f'Score {c.label} from {MIN_SCORE} to {MAX_SCORE}.'
        cleaned[key] = value
    return cleaned, None


def _value(scores, key):
    value = (scores or {}).get(key)
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def weighted(scores, criteria):
    """One judge's weighted total over the criteria they scored, rounded to 2 places."""
    return round(sum(
        _value(scores, criterion_key(c)) * c.points / MAX_SCORE
        for c in criteria
        if _value(scores, criterion_key(c)) is not None
    ), 2)


def is_complete(scores, criteria):
    return all(_value(scores, criterion_key(c)) is not None for c in criteria)


def summarise(score_rows, criteria):
    """Average raw score per criterion over the judges who scored it, and the weighted total.

    Recused cards are left out. Only current criteria count, so a removed criterion drops out
    and a newly added one counts once judges score it.
    """
    rows = [row for row in score_rows if not row.get('recused')]
    averages, total = {}, 0.0
    for c in criteria:
        key = criterion_key(c)
        values = [_value(row['scores'], key) for row in rows if _value(row['scores'], key) is not None]
        averages[key] = round(sum(values) / len(values), 2) if values else None
        if values:
            total += (sum(values) / len(values)) * c.points / MAX_SCORE
    judged = [row for row in rows if any(_value(row['scores'], criterion_key(c)) is not None for c in criteria)]
    return {
        'judge_count': len(judged),
        'complete_count': sum(1 for row in judged if is_complete(row['scores'], criteria)),
        'recused_count': len(score_rows) - len(rows),
        'average_total': round(total, 2) if judged else None,
        'averages': averages,
    }


def rank(rows):
    """Sort team summaries best first; unscored teams go last. Ties share a rank."""
    ordered = sorted(
        rows,
        key=lambda row: (
            row['average_total'] is None,
            -(row['average_total'] or 0),
            -row['judge_count'],
            (row.get('team_name') or '').lower(),
        ),
    )
    previous, position = None, 0
    for index, row in enumerate(ordered, start=1):
        if row['average_total'] is None:
            row['rank'] = None
            continue
        if row['average_total'] != previous:
            position, previous = index, row['average_total']
        row['rank'] = position
    return ordered


LINK_HEADER = 'HTTP_X_JUDGE_LINK'
MAX_LINK_TOKEN = 200


def new_link_token():
    """A fresh judging-link secret (256 bits). Only its hash is stored."""
    return secrets.token_urlsafe(32)


def hash_link_token(token):
    return hashlib.sha256(token.encode('utf-8')).hexdigest()
