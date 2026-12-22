"""When a flashcard comes back: FSRS-6 with its default parameters at 90%
desired retention, worked out from the card's reviews each time it is asked
for. Nothing here is stored.

The formulas and parameters are open-spaced-repetition's:
https://github.com/open-spaced-repetition/awesome-fsrs/wiki/The-Algorithm
(FSRS-6), as their py-fsrs computes them (fsrs/scheduler.py). Two things are
brain's: again brings the card back in ten minutes, and every other grade in
whole days, a new card's first too, so there are no further learning steps;
and no interval is varied at random, so that every client gets one answer.

A day begins at 04:00 where the owner is, so an evening's reviews end after
midnight and what they put off to the next day is ready in the morning. Days
are counted between those mornings, not in spans of 24 hours.
"""

import math
from dataclasses import dataclass, replace
from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

WEIGHTS = (0.212, 1.2931, 2.3065, 8.2956, 6.4133, 0.8334, 3.0194, 0.001, 1.8722, 0.1666, 0.796, 1.4835, 0.0614,
           0.2629, 1.6483, 0.6014, 1.8729, 0.5425, 0.0912, 0.0658, 0.1542)
DECAY = -WEIGHTS[20]
FACTOR = 0.9 ** (1 / DECAY) - 1
LEAST_STABILITY = 0.001
AGAIN = timedelta(minutes=10)
LONGEST = 36500  # days
DAY_BEGINS = time(4)
UNDO, SUSPEND, BURY = 0, -1, -2


def day_of(at, zone) -> date:
    """The day AT belongs to in ZONE: before 04:00 on the clock, the day before."""
    local = at.astimezone(zone)
    return local.date() - timedelta(days=local.time() < DAY_BEGINS)


def day_start(day, zone):
    """When DAY begins in ZONE, in UTC."""
    return datetime.combine(day, DAY_BEGINS, zone).astimezone(timezone.utc)


def first_difficulty(grade):
    return WEIGHTS[4] - math.exp(WEIGHTS[5] * (grade - 1)) + 1


def remember(memory, grade, days):
    """The card's memory, its stability (the days until recall falls to 90%)
    and difficulty (1 to 10), after a review of GRADE, 1 to 4, DAYS days after
    the review that left MEMORY (None before the first)."""
    w = WEIGHTS
    if memory is None:
        return w[grade - 1], min(max(first_difficulty(grade), 1), 10)
    stability, difficulty = memory
    if days < 1:
        growth = math.exp(w[17] * (grade - 3 + w[18])) * stability ** -w[19]
        after = stability * (growth if grade == 1 else max(growth, 1))
    else:
        forgotten = 1 - (1 + FACTOR * days / stability) ** DECAY
        if grade == 1:
            after = min(w[11] * difficulty ** -w[12] * ((stability + 1) ** w[13] - 1) * math.exp(forgotten * w[14]),
                        stability / math.exp(w[17] * w[18]))
        else:
            after = stability * (1 + math.exp(w[8]) * (11 - difficulty) * stability ** -w[9]
                                 * (math.exp(forgotten * w[10]) - 1) * {2: w[15], 3: 1, 4: w[16]}[grade])
    damped = difficulty - w[6] * (grade - 3) * (10 - difficulty) / 9
    return max(after, LEAST_STABILITY), min(max(w[7] * first_difficulty(4) + (1 - w[7]) * damped, 1), 10)


@dataclass(frozen=True)
class Schedule:
    """Where a card's reviews leave it, for an owner in ZONE. FIRST and LAST
    are the times of its first and last graded reviews, INTERVAL the days the
    last one gave it (0 for again); LAPSES counts the agains of a card in
    review."""

    zone: ZoneInfo
    state: str = "new"  # or learning (graded again last), review
    memory: tuple | None = None
    first: datetime | None = None
    last: datetime | None = None
    interval: int | None = None
    reps: int = 0
    lapses: int = 0
    suspended: bool = False
    buried: datetime | None = None  # when it was

    @property
    def due_day(self):
        """The day a card in review is due."""
        return day_of(self.last, self.zone) + timedelta(days=self.interval)

    @property
    def due(self):
        """When the card returns, its suspension or burial aside; None for a new one."""
        if self.state == "review":
            return day_start(self.due_day, self.zone)
        return self.last and self.last + AGAIN

    def graded(self, grade, at):
        """The schedule after a review of GRADE, 1 to 4, made AT."""
        days = max(0, (day_of(at, self.zone) - day_of(self.last, self.zone)).days) if self.last else 0
        memory = remember(self.memory, grade, days)
        # At 90% retention the interval is the stability.
        interval = 0 if grade == 1 else min(max(round(memory[0]), 1), LONGEST)
        return Schedule(self.zone, "learning" if grade == 1 else "review", memory, self.first or at, at, interval,
                        self.reps + 1, self.lapses + (grade == 1 and self.state == "review"))


def schedule(reviews, zone):
    """The schedule REVIEWS leave a card with: (grade, time) in the order
    brain received them. An undo takes back the last one received and still
    standing, a suspension or a burial too. Those left count in the order
    they were made, for a client that was offline sends its reviews late."""
    standing = []
    for grade, at in reviews:
        if grade != UNDO:
            standing.append((grade, at))
        elif standing:
            standing.pop()
    card = Schedule(zone)
    for grade, at in sorted(standing, key=lambda review: review[1]):
        if grade == SUSPEND:
            card = replace(card, suspended=True)
        elif grade == BURY:
            card = replace(card, buried=at)
        else:
            card = card.graded(grade, at)
    return card
