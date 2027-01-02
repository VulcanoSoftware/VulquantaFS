import datetime

FIRST_DAY_OF_EPOCH = datetime.datetime(
    1970, 1, 1, 0, 0, 0, tzinfo=datetime.timezone.utc
)


def ts(dt: datetime.datetime) -> int:
    # Whole numbers only: as a fraction, some milliseconds come out one less.
    return int(dt.replace(microsecond=0).timestamp()) * 1000 + dt.microsecond // 1000
