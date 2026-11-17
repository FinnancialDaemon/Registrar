"""The sealed holdout window (plan section 4). Politics (the dates) is stored in predictor.splits; this is mechanism."""
from dataclasses import dataclass
from datetime import date, timedelta


class HoldoutSealed(Exception):
    """A query touches the sealed holdout window and `predictor holdout open --reason TEXT` has not been run."""


@dataclass(frozen=True)
class Seal:
    start: date
    end: date
    opened: bool = False

    @property
    def closed(self) -> bool:
        return not self.opened

    def last_open_day(self) -> date | None:
        """Last date readable while sealed (the day before the window), or None when opened."""
        return None if self.opened else self.start - timedelta(days=1)

    def check(self, t: date, what: str = "query") -> None:
        if self.closed and t >= self.start:
            raise HoldoutSealed(f"{what} reaches {t}, inside the sealed holdout {self.start}..{self.end}; "
                                "run `predictor holdout open --predictor ID --reason TEXT` (once per predictor version)")
