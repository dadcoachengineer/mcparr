"""The limits over the journal's rig, and rows as a server writes them."""

from __future__ import annotations

import dataclasses
from pathlib import Path

from mcparr.writes.classes import ActionClass
from mcparr.writes.journal import Entry, Refused, new_attempt
from mcparr.writes.limits import (
    Caps,
    Limit,
    Limits,
    LimitSettings,
    Reason,
    Refusal,
    Subject,
    target_reference,
)
from writes.journal_rig import Rig

STATE = "ab" * 32
SUBJECT = Subject(
    token_id="t_fake",
    tool="fake_set",
    instance="main",
    action_class=ActionClass.LOCAL,
    identity="id-1",
)


def settings(**changes: object) -> LimitSettings:
    """The defaults with no cooldown, so that one target can be changed again and again."""
    values: dict[str, object] = {"cooldown_minutes": None, **changes}
    return LimitSettings(**values)  # type: ignore[arg-type]


def caps(per_hour: int | None, per_day: int | None = None) -> dict[ActionClass, Caps]:
    return dict.fromkeys(ActionClass, Caps(per_hour, per_day))


def entry(subject: Subject, **more: object) -> Entry:
    base = Entry(
        token_id=subject.token_id,
        tier="local",
        tool=subject.tool,
        instance=subject.instance,
        action_class=subject.action_class.value,
        fingerprint=STATE,
        target_ref=target_reference(subject.instance, subject.identity),
        confirmed_by="model-token",
        declared=(),
    )
    return dataclasses.replace(base, **more)  # type: ignore[arg-type]


class Server:
    """A server's journal, lease and limits."""

    def __init__(
        self,
        data_dir: Path,
        chosen: LimitSettings | None = None,
        *,
        rig: Rig | None = None,
        name: str = "server-a",
    ) -> None:
        self.rig = rig or Rig(data_dir, name=name)
        assert self.rig.lease.acquire()
        self.settings = chosen if chosen is not None else settings()
        self.limits = Limits(
            self.rig.db,
            settings=lambda: self.settings,
            health=self.rig.health,
            wall=self.rig.wall,
            monotonic=self.rig.mono,
            disk_free=lambda path: self.rig.free,
        )

    def tick(self, seconds: float) -> None:
        self.rig.advance(seconds)
        assert self.rig.lease.acquire()

    def step_wall(self, seconds: float) -> None:
        """The wall clock alone jumps."""
        self.rig.wall.now += seconds
        assert self.rig.lease.acquire()

    def send(self, subject: Subject = SUBJECT, outcome: str = "", **more: object) -> Refusal | None:
        """A change: recorded, sent once and settled, or refused with nothing sent."""
        subject = dataclasses.replace(subject, attempt=subject.attempt or new_attempt())
        check = self.limits.check(subject)
        try:
            epoch = self.rig.journal.append_sending(
                subject.attempt, entry(subject, **more), self.rig.lease, check=check
            )
        except Refused:
            assert check.refusal is not None
            assert subject.attempt not in self.rig.requests
            return check.refusal
        if self.rig.journal.fence(subject.attempt, self.rig.lease, epoch):
            self.rig.requests.append(subject.attempt)
            if outcome:
                self.rig.journal.settle(subject.attempt, outcome)
        return None

    def record(
        self,
        event: str,
        subject: Subject = SUBJECT,
        reason: Reason | None = None,
        **more: object,
    ) -> None:
        if reason is not None:
            more["detail"] = reason.value
        more.setdefault("confirmed_by", None)
        self.rig.journal.record(
            event, entry(subject, **more), attempt=subject.attempt or new_attempt()
        )

    def refused_by(self, subject: Subject = SUBJECT) -> Limit | None:
        found = self.limits.confirm(subject)
        return None if found is None else found.limit
