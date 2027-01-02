"""What an action supplies: two functions and some data (:class:`ActionSpec`), and what the first
of them returns (:class:`Plan`).

An :class:`ActionSpec` that would be weaker than its class or effects allow is refused when it is
built. The registry of actions (:class:`mcparr.tools.registry.ActionRegistry`) checks the rest.
"""

from __future__ import annotations

import re
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from enum import Enum
from typing import TYPE_CHECKING, Any, Final, NoReturn, Protocol, Self

from pydantic import BaseModel

from mcparr.outbound.client import Response, ServiceClient
from mcparr.outbound.rules import ArgValue, RequestRule, Scalar
from mcparr.safety.masker import Literal
from mcparr.writes.classes import (
    PERSON_EFFECTS,
    ActionClass,
    Audience,
    Confirmer,
    Effect,
    PersonReason,
    Privacy,
    default_confirmer,
)

if TYPE_CHECKING:
    from mcparr.tools.registry import ToolInput
    from mcparr.writes.settings import Restarts, Tags

WRITE_METHODS: Final = frozenset({"POST", "PUT", "PATCH", "DELETE"})


class ActionSpecError(ValueError):
    """An action's spec is not allowed."""


def _literals(found: object) -> tuple[Literal, ...]:
    if type(found) is not tuple or not all(type(one) is Literal for one in found):
        raise TypeError("declared values are a tuple of the masker's Literal")
    return found


class PlanRefused(Exception):
    """An action's ``plan`` will not preview this change, and nothing may be sent for it.
    ``code`` is a short word for why. ``message`` is a fixed sentence of MCParr's own, which may
    be shown to the caller: no text of the app goes into either. ``declared`` is as
    :attr:`Plan.declared`, for what was read before the refusal. ``names`` are a few names as the
    app gives them (the profiles that there are): the answer lists them after ``message``,
    masked and fenced as the app's text. The journal does not get them. ``passing`` says that
    what stands in the way goes by itself and nothing failed (someone is watching): after a yes
    it counts neither as a failure of the tool nor toward a pause."""

    def __init__(
        self,
        code: str,
        message: str,
        *,
        declared: tuple[Literal, ...] = (),
        names: tuple[str, ...] = (),
        passing: bool = False,
    ) -> None:
        super().__init__(message)
        self.code: Final = code
        self.message: Final = message
        self.passing: Final = passing
        self.declared: Final = _literals(declared)
        if type(names) is not tuple or not all(type(name) is str for name in names):
            raise TypeError("names are a tuple of texts")
        self.names: Final = names


type ChangeValue = Scalar | tuple[Scalar, ...]


@dataclass(frozen=True)
class Change:
    """One field an action would change."""

    field: str
    old: ChangeValue
    new: ChangeValue


@dataclass(frozen=True)
class Target:
    """What an action changes: an identity that stays the same when the app is restored, the
    app's title for it and the end of its path. The last two are the app's text."""

    identity: str
    title: str
    path_tail: str = ""


class Raw:
    """An object as an app sent it, kept in memory to be sent back. It is left out of ``repr``
    and cannot be pickled or written as JSON; :meth:`get` is the one way to read it."""

    __slots__ = ("_value",)

    def __init__(self, value: object) -> None:
        self._value = value

    def get(self) -> object:
        return self._value

    def __repr__(self) -> str:
        return "<raw object, not shown>"

    def __copy__(self) -> Self:
        return self

    def __deepcopy__(self, memo: dict[int, Any]) -> Self:
        return self

    def __reduce__(self) -> NoReturn:
        raise TypeError("a raw object is not pickled")


def stated(old: object, new: object) -> bool:
    """A list of what moves (tags to add), with nothing before it: it is said as "field: values",
    not as a change from one value to another. It reads the kind of the two values alone, so
    masked values are told apart as the raw ones are."""
    return old is None and isinstance(new, list | tuple)


class _ReadOnly(dict[object, object]):
    """A dict that refuses every change. Still a dict, so that it is written, copied and compared
    as one."""

    def _refuse(self, *args: object, **kwargs: object) -> NoReturn:
        raise TypeError("a plan's facts are read-only")

    __setitem__ = __delitem__ = __ior__ = _refuse
    clear = pop = popitem = setdefault = update = _refuse

    def __reduce__(self) -> tuple[type[_ReadOnly], tuple[dict[object, object]]]:
        return _ReadOnly, (dict(self),)


def _read_only(value: object, depth: int = 0) -> object:
    """``value`` with each mapping in it as a read-only copy and each list as a tuple.
    Past the depth that a fingerprint takes, as it is: such a plan is refused where it is written.
    """
    if depth > 16:
        return value
    if isinstance(value, Mapping):
        return _ReadOnly({key: _read_only(one, depth + 1) for key, one in value.items()})
    if type(value) is list or type(value) is tuple:
        return tuple(_read_only(one, depth + 1) for one in value)
    return value


@dataclass(frozen=True)
class Plan:
    """What an action would do, read from the app. ``facts`` is what a later plan must find
    unchanged. It is read-only all the way down: a copy is kept, with each list as a tuple.

    ``person_reasons`` says why a person has to confirm this change. ``privacy`` is for an action
    on a torrent alone, and anything but ``PUBLIC``, None included, needs a person. ``items`` are
    the app's titles of the several things one change takes (episodes, albums), each shown to
    whoever confirms. All three are part of what a later plan must find unchanged.

    ``declared`` are the values this call read and knows to be sensitive (a tracker's passkeys, a
    person's name), each with its category. MCParr masks them in every text of the call: what the
    assistant or the person reads as the service's masking settings say (a credential always),
    what MCParr writes down whatever they say. It is masked before anything is cut. It is not a
    part of the fingerprint, is never stored or logged, and ``repr`` leaves it out. A value that
    would end up in the request is the action's to refuse."""

    target: Target
    changes: tuple[Change, ...]
    facts: Mapping[str, object]
    no_change: bool = False
    raw: Raw | None = field(default=None, repr=False, compare=False)
    person_reasons: frozenset[PersonReason] = frozenset()
    privacy: Privacy | None = None
    items: tuple[str, ...] = ()
    parts: tuple[str, ...] = ()
    """One identity for each thing the change takes, where it can take several: more than one
    needs a person, and each waits by itself after the change, or a question about it."""
    unasked_notes: tuple[str, ...] = ()
    """Sentences of MCParr's own for the answer of a change that was sent without a question,
    where nobody saw a preview. No text of the app goes in."""
    declared: tuple[Literal, ...] = field(default=(), repr=False, compare=False)
    named: tuple[tuple[str, str, str], ...] = ()
    """How a question names each thing the change takes, where a name has two parts: the item's
    own name, MCParr's words between the two, and its parent's name (empty for none). Each name is
    masked and then cut by itself, so that a long parent's name cuts nothing off the item's: in
    the question, and in the list of items of a preview and an answer."""
    label: tuple[str, str, str] | None = None
    """How a change of one thing is named for people, as :attr:`named` does it: the thing's own
    name, MCParr's words, and another name of the app's (or nothing). Where it is set, it is
    shown in place of the target's title. It is not a part of what a later plan must find
    unchanged, so a name that could not be read the second time asks nobody twice."""
    before_send: tuple[str, ...] = ()
    """Sentences of MCParr's own that hold before the send and may not after it (how many other
    tags stay): the preview and the question say them, no later answer and no row of the journal
    does. No text of the app goes in."""

    def __post_init__(self) -> None:
        _literals(self.declared)
        object.__setattr__(self, "facts", _read_only(self.facts))
        if type(self.before_send) is not tuple or not all(
            type(one) is str for one in self.before_send
        ):
            raise TypeError("before_send is a tuple of texts")
        if type(self.person_reasons) is not frozenset or not all(
            type(reason) is PersonReason for reason in self.person_reasons
        ):
            raise TypeError("a plan's reasons are a frozenset of PersonReason")
        if self.privacy is not None and type(self.privacy) is not Privacy:
            raise TypeError("a plan's privacy is a Privacy or None")
        if type(self.items) is not tuple or not all(type(item) is str for item in self.items):
            raise TypeError("a plan's items are a tuple of titles")
        if type(self.parts) is not tuple or not all(
            type(part) is str and part for part in self.parts
        ):
            raise TypeError("a plan's parts are a tuple of identities")
        if type(self.unasked_notes) is not tuple or not all(
            type(one) is str for one in self.unasked_notes
        ):
            raise TypeError("unasked_notes is a tuple of texts")
        if type(self.named) is not tuple or not all(
            type(one) is tuple and len(one) == 3 and all(type(text) is str for text in one)
            for one in self.named
        ):
            raise TypeError("a plan's named things are triples of texts")
        if self.label is not None and not (
            type(self.label) is tuple
            and len(self.label) == 3
            and all(type(text) is str for text in self.label)
        ):
            raise TypeError("a plan's label is a triple of texts")
        if self.raw is not None and not isinstance(self.raw, Raw):
            raise TypeError("a plan's raw object is wrapped in Raw")
        if self.no_change and self.changes:
            raise ValueError("a plan with no change lists none")


@dataclass(frozen=True, kw_only=True)
class ExpectedRequest:
    """The one request a plan may send: the write rule, its path and query arguments, and its
    exact body, keys in the order they are sent. A
    :class:`~mcparr.writes.wclient.WriteClient` that holds one sends nothing else."""

    rule: str
    path: Mapping[str, ArgValue] = field(default_factory=dict)
    query: Mapping[str, Scalar] = field(default_factory=dict)
    body: Mapping[str, object] | None = None
    wait: float | None = None
    """Seconds to wait for the answer, for an app that answers only once the work is done (a
    container's restart). None for the usual times. It is not a part of the request."""


def person_reasons(action: ActionSpec, plan: Plan) -> frozenset[PersonReason]:
    """Every reason a person has to confirm ``plan``'s change: what the plan gives, declared or
    not, that it takes more than one thing, and for an action on a torrent the tracker's, unless
    the plan says it is public."""
    found = set(plan.person_reasons)
    if len(plan.parts) > 1 or (action.items_capped and len(plan.items) > 1):
        found.add(PersonReason.MANY)
    if action.targets_torrent and plan.privacy is not Privacy.PUBLIC:
        private = plan.privacy is Privacy.PRIVATE
        found.add(PersonReason.PRIVATE_TRACKER if private else PersonReason.UNKNOWN_TRACKER)
    return frozenset(found)


def person_effects(action: ActionSpec) -> frozenset[Effect]:
    """The effects of ``action`` for which a person confirms, whatever the settings say. The
    search of an action marked ``at_once`` is the one the owner can let run."""
    found = action.effects & PERSON_EFFECTS
    return found - {Effect.SEARCH} if action.at_once else found


class OwnerSetting(Enum):
    """A setting of the owner's that a plan can read."""

    TAGS = "tags"
    RESTARTS = "restarts"


# How the refusal of a restart while its media server plays begins: no note of a pause follows it.
PLAYING_BEGINS: Final = "Its media server is playing "


@dataclass(frozen=True)
class MediaServer:
    """The media server the owner tied a container to. ``kind`` is None where MCParr has no
    media server of the tie's name, ``client`` is None where it cannot be read for that or
    because the instance is disabled."""

    kind: str | None = None
    client: ServiceClient | None = None


class Outcome(Enum):
    APPLIED = "applied"
    APPLIED_UNVERIFIED = "applied_unverified"
    """Sent, and the read back failed."""
    FAILED = "failed"
    DRIFT = "drift"
    """Read back, and not as planned."""
    UNKNOWN = "unknown"
    """It cannot be told whether the app got or did it."""


@dataclass(frozen=True)
class ApplyResult:
    """How ``apply`` ended. An apply whose send raised ``WriteUnknown`` (the answer was lost) reads
    back once and returns what it found, and never sends again. The outcome then stays unknown
    unless ``proven`` says otherwise."""

    outcome: Outcome
    observed: tuple[Change, ...] = ()
    """What the read back read, each as the thing, what was asked, and what was found. An answer
    states as read only what is here. ``APPLIED``: each thing it read and found as asked; with
    none, the answer says only that the change was found as asked. ``DRIFT``: each that is not as
    asked. ``UNKNOWN``: each thing the change names that was read, as asked or not."""
    proven: bool = False
    """The read back shows that this change did it, so the outcome (applied or drift) holds also
    where the answer to the send was lost. That the app is as asked does not show it: someone else
    may have done it. It never outweighs a refusal."""
    notes: tuple[str, ...] = ()
    """Sentences of MCParr's own about what the read back shows, added to the answer. No text of
    the app goes in."""
    keep_notes: bool = False
    """The Journal keeps the notes too, beside how the change ended."""
    declared: tuple[Literal, ...] = field(default=(), repr=False, compare=False)
    """As :attr:`Plan.declared`, for what the read back read."""

    def __post_init__(self) -> None:
        _literals(self.declared)


@dataclass(frozen=True, kw_only=True)
class OutcomeWords:
    """How the answer of an action begins, by how the send ended, where "the change was made" and
    "read back" would claim more than the app shows. Each is a sentence of MCParr's own;
    ``{app}`` is the app's name and ``{status}`` the HTTP status, if there is one.
    ``drift_detail`` is what the journal's row says where the app says it did not do it.
    ``unclear``, where given, is said instead of ``unknown`` where the app did answer and
    ``apply`` could not tell from the answer what was done."""

    applied: str
    unverified: str
    drift: str
    unknown: str
    refused: str
    drift_detail: str
    unclear: str | None = None


# The most of an item's name and of its parent's, where a plan names them apart: 25 of both fit the
# question and the answer kept for a repeat, with every sentence a search can add.
MAX_ITEM_CHARS: Final = 50
MAX_PARENT_CHARS: Final = 30


class WriteRuleLike(Protocol):
    """What this module asks of a write rule: a name and a method that writes. It is not a
    :class:`~mcparr.outbound.rules.RequestRule`, which is a rule for reading."""

    @property
    def name(self) -> str: ...

    @property
    def method(self) -> str: ...


class WriteSender(Protocol):
    """Sends a request of one of the action's write rules to one instance."""

    async def send(
        self,
        rule_name: str,
        *,
        path: Mapping[str, ArgValue] | None = None,
        query: Mapping[str, Scalar] | None = None,
        body: Mapping[str, object] | None = None,
    ) -> Response: ...


class PlanContext(Protocol):
    """What ``plan`` can reach: nothing that writes."""

    def instances(self, kind: str) -> list[str]: ...

    def friendly_names(self, kind: str) -> dict[str, str]: ...

    def client(self, instance: str) -> ServiceClient:
        """A guarded client that holds the action's ``plan_reads`` and no other rule."""
        ...

    def options(self, instance: str) -> BaseModel: ...

    def tags(self, instance: str) -> Tags:
        """The owner's tag settings, the same for every instance. Where ``protected`` is None,
        it cannot be read and every tag is protected."""
        ...

    def restarts(self, instance: str) -> Restarts:
        """Which containers of ``instance`` the owner lets an action restart."""
        ...

    def other_instances(self, kind: str) -> list[str]:
        """The enabled instances of another kind that the action's ``other_reads`` names."""
        ...

    def other_client(self, instance: str) -> ServiceClient:
        """A guarded client of one of :meth:`other_instances`, with that kind's reads alone."""
        ...

    def media_server(self, container: str) -> MediaServer:
        """The media server the owner tied ``container`` to, on the previewed instance: the
        owner's tie alone says which. Its client holds the action's ``media_reads`` of its kind
        and no other rule. For a container that is tied, which ``restarts`` says."""
        ...


class ApplyContext(PlanContext, Protocol):
    """What ``apply`` can reach: what ``plan`` can, to read back, and a sender of the action's
    write rules. At ``apply``, ``instances`` gives exactly the previewed instance and no other: a
    plan names no instance, so this is how ``apply`` knows where to send and read back."""

    def writer(self, instance: str) -> WriteSender: ...


type PlanFn = Callable[[PlanContext, Any], Awaitable[Plan]]
type ApplyFn = Callable[[ApplyContext, Plan], Awaitable[ApplyResult]]
type ExpectedFn = Callable[[Plan], ExpectedRequest]
type MeaningFn = Callable[[Plan], str]
# What a field of a change is called: a name of MCParr's own.
FIELD_NAME: Final = re.compile(r"[A-Za-z][A-Za-z0-9_.]{0,63}")


class Arrival(Enum):
    """What a look at an app says of a request it was sent, before the next one of its group."""

    ARRIVED = "arrived"
    WAITING = "waiting"
    FAILED = "failed"
    BLIND = "blind"
    """Nothing stored will show when the app is done with it."""


Watch = Callable[["PlanContext"], Awaitable[Arrival]]


@dataclass(frozen=True, kw_only=True)
class SendsEach:
    """For an action whose one change takes several requests, one for each thing, sent in order
    after one yes. Each goes by a client of its own, pinned to its own request, with a row of the
    journal of its own. The first that does not end as planned stops the rest; nothing is sent
    twice."""

    split: Callable[[Plan], tuple[Plan, ...]]
    """The plan of each thing of a plan of several, in the order they are sent. ``expected`` and
    ``apply`` are given one of these, never the plan of several."""
    skips: frozenset[str]
    """The refusal codes of ``apply`` that say this one thing is no longer as it was asked about:
    it is left unsent and named, and the next one goes on."""
    done: str
    """What a thing is once its request ended as planned, MCParr's word: "approved"."""
    wanted: Callable[[ToolInput], int]
    """How many things a call names, from its arguments alone: a call larger than a limit is
    refused before anything is read for it."""
    group: Callable[[Plan], str | None]
    """The name of what a thing's request touches after the app has answered, or None. Things of
    one name are not sent until the app is seen to be done with the one before."""
    watch: Callable[[PlanContext, Plan], Awaitable[Watch]]
    """Reads, right before a thing is sent that another of its group follows, what will show that
    the app is done with it, and gives the look to take until then."""
    held: Mapping[Arrival, str]
    """Why a thing was not sent, for each end of the wait but ``ARRIVED``, without a full stop."""


@dataclass(frozen=True, kw_only=True)
class ActionSpec:
    """One action. ``confirmer`` is None where the class decides (:attr:`confirmed_by`);
    ``owner_may_delegate`` lets the owner give a change that a person confirms to the assistant;
    with ``at_once``, which is set by hand and never derived, the owner's other choice is that it
    runs without a question, in one call (:mod:`mcparr.writes.confirm`);
    ``audience`` names who is told by an action that notifies. ``expected`` says from a plan
    alone the request it may send, and raises where the plan holds no clear one; it reads nothing
    else. A client sends nothing by a :class:`~mcparr.writes.wrules.WriteRule` without it.

    ``meaning`` says in one plain sentence what the plan's change means, shown with its preview
    and its answer. It is MCParr's own words: it takes no text from the plan.

    ``plan_reasons`` names the reasons the plan can give for a person, so that the description,
    the instructions and the settings page can say so before there is a plan. A plan that gives
    another one still needs a person. An action on a torrent need not name the tracker's two:
    see :attr:`may_ask`.

    ``own_words`` says that the action's ``phrase``, ``meaning`` and its plans' ``before_send``
    hold no text from an app, also none that a plan read: a value the call declared is then not
    looked for in them, where hiding it would hide MCParr's words and so tell the value.

    ``phrase`` begins the question to a person with what a yes does, as "Stop monitoring", for
    the plan's direction: a fixed phrase of MCParr's, never a value from the plan. Without one the
    question begins with ``title``.

    ``unknown_statuses`` are the statuses that the app can answer with after it did some or all of
    the change: the outcome is then unknown, never "refused". The apply catches that
    ``WriteRefused`` and reads back once, as after a lost answer. ``refusal_notes`` is a sentence
    of MCParr's own, by the status of such an answer or of a refusal, added to the answer.
    ``items_word`` is what a plan's ``items`` are called where they are shown ("items",
    "details"). ``meaning_names_audience`` says that ``meaning`` already says who is told, so the
    question does not say it again."""

    name: str
    title: str
    description: str
    service: str
    cls: ActionClass
    effects: frozenset[Effect]
    input_model: type[ToolInput]
    plan: PlanFn
    apply: ApplyFn
    plan_reads: tuple[str, ...]
    write_rules: tuple[WriteRuleLike, ...]
    targets_torrent: bool
    confirmer: Confirmer | None = None
    owner_may_delegate: bool = False
    at_once: bool = False
    audience: Audience | None = None
    idempotent: bool = False
    expected: ExpectedFn | None = None
    meaning: MeaningFn | None = None
    phrase: MeaningFn | None = None
    own_words: bool = False
    plan_reasons: frozenset[PersonReason] = frozenset()
    items_word: str = "items"
    refusal_notes: Mapping[int, str] = field(default_factory=dict)
    unknown_statuses: frozenset[int] = frozenset()
    owner_settings: frozenset[OwnerSetting] = frozenset()
    """The owner's settings the action reads. It gets no other, and the settings page shows the
    lists only of those a shipped action names."""
    tag_form: Callable[[str], str] | None = None
    """What the action makes of an allowed tag before it compares it, where that is not the tag as
    written."""
    meaning_names_audience: bool = False
    sends_each: SendsEach | None = None
    items_capped: bool = False
    """The plan's ``items`` are the things the change changes (episodes, albums), so the owner's
    ``limits.bulk_max`` caps their number. False where they only describe one thing."""
    outcome_words: OutcomeWords | None = None
    """Where set, the answer says how the send ended in these words, and neither what was read
    back nor what the change means."""
    media_reads: Mapping[str, tuple[str, ...]] = field(default_factory=dict)
    """The reads of the media server the owner tied a container to: GET rules by the server's
    kind. The plan reaches them by ``PlanContext.media_server`` alone."""
    other_reads: Mapping[str, tuple[str, ...]] = field(default_factory=dict)
    """The reads of another kind of app that the plan makes: GET rules by the kind. The plan
    reaches them by ``PlanContext.other_instances`` and ``other_client`` alone."""
    input_schema: Mapping[str, Any] = field(init=False, repr=False)

    @property
    def app(self) -> str:
        """The app's name as a person writes it."""
        return "qBittorrent" if self.service == "qbittorrent" else self.service.capitalize()

    @property
    def confirmed_by(self) -> Confirmer:
        return self.confirmer if self.confirmer is not None else default_confirmer(self.cls)

    @property
    def may_ask(self) -> frozenset[PersonReason]:
        """The reasons a plan of this action can give for a person."""
        found = self.plan_reasons
        if self.items_capped:
            found = found | {PersonReason.MANY}
        if not self.targets_torrent:
            return found
        return found | {PersonReason.PRIVATE_TRACKER, PersonReason.UNKNOWN_TRACKER}

    def __post_init__(self) -> None:
        self._check_values()
        self._check_confirmer()
        self._check_write_rules()
        object.__setattr__(self, "input_schema", self.input_model.model_json_schema())

    def _refuse(self, why: str) -> NoReturn:
        raise ActionSpecError(f"{self.name}: {why}")

    def _check_values(self) -> None:
        if not isinstance(self.cls, ActionClass):
            self._refuse("not an action class")
        if type(self.effects) is not frozenset or not all(
            isinstance(effect, Effect) for effect in self.effects
        ):
            self._refuse("effects are a frozenset of Effect")
        if self.confirmer is not None and not isinstance(self.confirmer, Confirmer):
            self._refuse("not a confirmer")
        if self.audience is not None and not isinstance(self.audience, Audience):
            self._refuse("not an audience")
        if not isinstance(self.targets_torrent, bool):
            self._refuse("targets_torrent is true or false")
        if type(self.plan_reasons) is not frozenset or not all(
            isinstance(reason, PersonReason) for reason in self.plan_reasons
        ):
            self._refuse("plan_reasons are a frozenset of PersonReason")
        if type(self.own_words) is not bool:
            self._refuse("own_words is true or false")
        if type(self.items_capped) is not bool:
            self._refuse("items_capped is true or false")
        if type(self.items_word) is not str or not re.fullmatch(r"[a-z]{1,20}", self.items_word):
            self._refuse("items_word is one short word")
        # 401, 403 and 405 say that the request was not let in or not taken: nothing was done.
        if type(self.unknown_statuses) is not frozenset or not all(
            type(status) is int and 400 <= status < 500 and status not in (401, 403, 405)
            for status in self.unknown_statuses
        ):
            self._refuse("unknown_statuses are a frozenset of 4xx, but 401, 403 and 405")
        if not all(
            type(status) is int and 400 <= status < 500 and type(note) is str and note
            for status, note in self.refusal_notes.items()
        ):
            self._refuse("refusal_notes are sentences by the status of a refusal")
        if type(self.owner_settings) is not frozenset or not all(
            isinstance(setting, OwnerSetting) for setting in self.owner_settings
        ):
            self._refuse("owner_settings are a frozenset of OwnerSetting")
        if type(self.meaning_names_audience) is not bool or (
            self.meaning_names_audience
            and (self.meaning is None or Effect.NOTIFY not in self.effects)
        ):
            self._refuse("meaning_names_audience is for a meaning that says who is told")
        # Exact types: a generator is used up by the first check that reads it, and a list, or a
        # subclass of tuple or str, can change after the checks.
        if type(self.plan_reads) is not tuple or not all(
            type(name) is str for name in self.plan_reads
        ):
            self._refuse("plan_reads is a tuple of rule names")
        for reads in (self.media_reads, self.other_reads):
            if not isinstance(reads, Mapping) or not all(
                type(kind) is str and type(names) is tuple and all(type(n) is str for n in names)
                for kind, names in reads.items()
            ):
                self._refuse("media_reads and other_reads are tuples of rule names, by kind")
        if self.sends_each is not None and (
            self.confirmed_by is not Confirmer.PERSON or not self.items_capped
        ):
            self._refuse("sends_each needs a person for a list, and items_capped")
        if type(self.write_rules) is not tuple:
            self._refuse("write_rules is a tuple")

    def _check_confirmer(self) -> None:
        notifies = Effect.NOTIFY in self.effects
        if self.audience is not None and not notifies:
            self._refuse("an audience is named only with the NOTIFY effect")
        if not isinstance(self.owner_may_delegate, bool):
            self._refuse("owner_may_delegate is true or false")
        self._check_at_once()
        if self.owner_may_delegate:
            self._check_delegable()
        if self.confirmed_by is Confirmer.PERSON:
            return
        if self.cls is ActionClass.DESTRUCTIVE:
            self._refuse("a destructive action is confirmed by a person")
        if Effect.DATA_LOSS in self.effects:
            self._refuse("an action that can lose data is confirmed by a person")
        # Only the app's own channels, which the owner set up, leave the model to confirm.
        if notifies and self.audience is not Audience.APP_CHANNELS:
            self._refuse("an action that tells other people is confirmed by a person")

    def _check_delegable(self) -> None:
        if self.confirmed_by is not Confirmer.PERSON:
            self._refuse("only an action that a person confirms can be delegated")
        if self.cls is ActionClass.DESTRUCTIVE:
            self._refuse("a destructive action cannot be delegated")
        # An action marked at_once may tell the person who asked: _check_at_once has seen to it.
        if person_effects(self) or (Effect.NOTIFY in self.effects and not self.at_once):
            self._refuse("an action with an effect that needs a person cannot be delegated")

    def _check_at_once(self) -> None:
        """What an action that may run without a question has to be."""
        if type(self.at_once) is not bool:
            self._refuse("at_once is true or false")
        if not self.at_once:
            return
        allowed = {Effect.SEARCH, Effect.NOTIFY, Effect.PROVIDER}
        if self.cls is not ActionClass.INDEXER:
            self._refuse("at_once is for an action of the indexer class")
        if self.confirmer is not Confirmer.PERSON or self.owner_may_delegate is not True:
            self._refuse("at_once needs confirmer PERSON and owner_may_delegate")
        if Effect.SEARCH not in self.effects or not self.effects <= allowed:
            self._refuse("at_once is for a search: SEARCH, and NOTIFY or PROVIDER beside it")
        if Effect.NOTIFY in self.effects and self.audience is not Audience.REQUESTER:
            self._refuse("at_once may tell the person who asked and nobody else")
        if self.targets_torrent:
            self._refuse("at_once is for no action on a torrent")

    def _check_write_rules(self) -> None:
        for rule in self.write_rules:
            if isinstance(rule, RequestRule):
                self._refuse(f"{rule.name} is a rule for reading, not a write rule")
            if rule.method not in WRITE_METHODS:
                self._refuse(f"{rule.name} is not POST, PUT, PATCH or DELETE")
        names = [rule.name for rule in self.write_rules]
        if len(names) != len(set(names)):
            self._refuse("two write rules have one name")
