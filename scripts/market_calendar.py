"""東証の営業日。土日・祝日・年末年始(12/31〜1/3)は休場。"""
from datetime import date

import jpholiday


def is_open(d: date) -> bool:
    year_end = (d.month, d.day) in ((12, 31), (1, 1), (1, 2), (1, 3))
    return d.weekday() < 5 and not year_end and not jpholiday.is_holiday(d)
