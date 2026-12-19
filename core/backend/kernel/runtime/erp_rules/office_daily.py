"""办公日报便笺正文的拼法（搬迁和日常导入共用）。"""

from html import escape


def office_daily_content(day, group, source_time):
    return escape(" · ".join(value for value in (day, group, source_time) if value))
