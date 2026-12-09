from calendar import monthrange
from datetime import date


def add_one_month(value: date) -> date:
    month = value.month % 12 + 1
    year = value.year + int(value.month == 12)
    return date(year, month, min(value.day, monthrange(year, month)[1]))


def next_future_due_date(value: date, today: date) -> date:
    while value <= today:
        value = add_one_month(value)
    return value
