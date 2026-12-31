"""The three actions each of Sonarr, Radarr and Lidarr has alike: the quality profile of an item,
the tags of an item, and a new tag. Each is built for one app from its :class:`~.arr.ArrApp`; the
app's own file cites the source of its requests.
"""

from __future__ import annotations

import re
from typing import Annotated, Any, Final

from pydantic import Field

from mcparr.kinds.common import InstanceName
from mcparr.outbound.rules import BodyKind
from mcparr.tools.registry import ToolInput
from mcparr.writes.actions import arr
from mcparr.writes.actions.arr import ArrApp, Seen
from mcparr.writes.classes import ActionClass, ArgKind, Confirmer
from mcparr.writes.settings import TAG_NOT_ALLOWED, unread_tags
from mcparr.writes.spec import (
    ActionSpec,
    ApplyContext,
    ApplyResult,
    Change,
    ExpectedRequest,
    OwnerSetting,
    Plan,
    PlanContext,
    PlanRefused,
    Target,
)
from mcparr.writes.wrules import IdList, Numbers, Text, WholeNumber, WriteRule, _means_every

MAX_TAGS: Final = 10
MAX_LABEL: Final = 64
LABEL: Final = "[a-z0-9-]+"
# Sonarr and Lidarr take any label, one with a comma or a space too.
ANY_LABEL: Final = "(?s).+"

# The arguments every action of these apps ends with.
DryRun = Annotated[bool, Field(description="true to preview alone, without a code")]
ConfirmToken = Annotated[
    str | None,
    Field(
        pattern=r"^[A-Za-z0-9_-]{1,128}$",
        max_length=128,
        description="The code from the preview of this same change. Leave it out to preview",
    ),
]
Instance = Annotated[
    InstanceName | None,
    Field(description="The instance to change; may be left out when there is one"),
]
Id = Annotated[int, Field(ge=1, le=arr.MAX_ID)]
ProfileName = Annotated[str, ArgKind.ACTED]
Labels = Annotated[
    list[Annotated[str, ArgKind.ACTED, Field(min_length=1, max_length=MAX_LABEL)]],
    Field(min_length=1, max_length=MAX_TAGS),
]


class CreateTagInput(ToolInput):
    instance: Instance = None
    label: Annotated[str, ArgKind.ACTED] = Field(
        max_length=MAX_LABEL,
        pattern=f"^{LABEL}$",
        description="The new tag's label: lower case a-z, 0-9 and -",
    )
    dry_run: DryRun = False
    confirm_token: ConfirmToken = None


def as_the_apps_store(label: str) -> str:
    """The form a tag change compares an allowed label in, and a new tag is sent in: the page
    that warns of an allowed name reads it too."""
    return label.lower()


def _settled(
    context: PlanContext, instance: str, wanted: tuple[str, ...], *, nameable: str
) -> None:
    """Hold the owner's tag settings, in both directions. The apps store a label in lower case,
    so an allowed one is compared as :func:`as_the_apps_store` makes it. ``protected`` is
    compared with ``casefold()``, which only ever protects more."""
    settings = context.tags(instance)
    if settings.protected is None:
        raise unread_tags(settings, "writes.tags.protected")
    protected = {tag.casefold() for tag in settings.protected}
    if any(tag.casefold() in protected for tag in wanted):
        raise PlanRefused("tag_protected", "MCParr's owner protects one of these tags.")
    allowed = {as_the_apps_store(tag) for tag in settings.allowed}
    if any(as_the_apps_store(tag) not in allowed for tag in wanted):
        if any(place == "writes.tags.allowed" for place, _ in settings.faults):
            raise unread_tags(settings, "writes.tags.allowed")
        # The owner's own allowed labels, those of the form ``nameable`` and none protects.
        listed = tuple(
            sorted(
                label
                for label in allowed
                if re.fullmatch(nameable, label) and label.casefold() not in protected
            )
        )
        none = "" if listed else " None can be changed."
        raise PlanRefused(
            "tag_not_allowed",
            f"{TAG_NOT_ALLOWED}{none}",
            names=listed,
        )


def _spec(app: ArrApp, **given: Any) -> ActionSpec:
    values: dict[str, Any] = {
        "service": app.kind,
        "cls": ActionClass.LOCAL,
        "effects": frozenset(),
        "targets_torrent": False,
        "confirmer": Confirmer.PERSON,
        "idempotent": True,
    }
    return ActionSpec(**{**values, **given})


def _auto(app: ArrApp) -> str:
    return (
        " Its auto tagging rules run on the same save and can change tags." if app.auto_tags else ""
    )


# --- the quality profile --------------------------------------------------------------------------


def quality_profile_action(
    app: ArrApp, input_model: type[ToolInput], title: str, description: str
) -> ActionSpec:
    rule = WriteRule(
        name=f"{app.kind}_edit_{app.noun}_quality_profile",
        method="PUT",
        path=f"/api/{app.api}/{app.noun}/editor",
        body=BodyKind.JSON,
        ids=IdList(app.ids_key, cap=1),
        free_body={"qualityProfileId": WholeNumber(1)},
    )

    async def plan(context: PlanContext, arguments: Any) -> Plan:
        instance = arr.instance_of(context, app, arguments.instance)
        started, app_name = await arr.read_status(context, app, instance)
        item = await arr.plan_item(
            context,
            app,
            instance,
            getattr(arguments, app.id_name),
            getattr(arguments, app.public_name),
        )
        known = await arr.checked_profiles(context, app, instance, item)
        name: str = arguments.quality_profile
        found = [key for key, one in known.items() if one == name] or [
            key for key, one in known.items() if one.casefold() == name.casefold()
        ]
        if not found:
            raise PlanRefused(
                "no_profile",
                f"{app.app} has no quality profile of that name. Give one as {app.app} shows it; "
                "ask the user which.",
                names=tuple(known.values()),
            )
        if len(found) > 1:
            raise PlanRefused(
                "ambiguous_profile",
                f"{app.app} has more than one quality profile of that name, apart from upper and "
                f"lower case. Give it exactly as written, or rename one in {app.app}.",
                names=tuple(known.values()),
            )
        (wanted,) = found
        old = item.record["qualityProfileId"]
        no_change = old == wanted
        return Plan(
            target=item.target(app),
            changes=() if no_change else (Change("quality_profile", known[old], known[wanted]),),
            facts={
                **item.facts(),
                "profile_id": old,
                "new_profile_id": wanted,
                "queued": await arr.queued(context, app, instance, item),
                "app_started": started,
                "app_name": app_name,
            },
            no_change=no_change,
        )

    def planned(plan: Plan) -> tuple[int, int | str, int]:
        item_id, public, _ = arr.planned_item(plan, "quality_profile")
        new = plan.facts.get("new_profile_id")
        if type(new) is not int or new == plan.facts.get("profile_id"):
            raise ValueError("this plan names no new profile")
        return item_id, public, new

    def expected(plan: Plan) -> ExpectedRequest:
        item_id, _, new = planned(plan)
        return ExpectedRequest(
            rule=rule.name, body={app.ids_key: [item_id], "qualityProfileId": new}
        )

    def meaning(plan: Plan) -> str:
        return (
            f"{app.app}'s automatic release checks and imports will use the new profile, and can "
            "download upgrades or other releases because of it."
            f"{_auto(app)}{arr.queue_warning(plan)}"
        )

    def phrase(plan: Plan) -> str:
        return "Change the quality profile of"

    async def apply(context: ApplyContext, plan: Plan) -> ApplyResult:
        item_id, public, new = planned(plan)
        old_tags: Any = plan.facts["tag_ids"]
        names = plan.changes[0]

        async def look(instance: str) -> Seen:
            item, other = await arr.look_at_item(context, app, instance, item_id, public)
            if other:
                return Seen(other, other)
            found = arr.whole(app, item.record.get("qualityProfileId"))
            # The name as the app gives it now, never the one the plan had.
            known = await arr.profiles(context, app, instance)
            change = Change("quality_profile", names.new, known.get(found, f"profile {found}"))
            return Seen(
                (change,),
                () if found == new else (change,),
                arr.other_tags(set(old_tags), item.tags),
            )

        return await arr.send_once(context, app, expected(plan), look)

    return _spec(
        app,
        name=f"{app.kind}_set_quality_profile",
        title=title,
        description=description,
        input_model=input_model,
        plan=plan,
        apply=apply,
        expected=expected,
        meaning=meaning,
        phrase=phrase,
        own_words=True,
        owner_may_delegate=True,
        plan_reads=(
            "status",
            app.noun,
            "quality_profiles",
            *(("metadata_profiles",) if app.metadata_profile else ()),
            *(("queue",) if app.queue else ()),
        ),
        write_rules=(rule,),
    )


# --- the tags of an item --------------------------------------------------------------------------


def change_tags_action(
    app: ArrApp, input_model: type[ToolInput], title: str, description: str
) -> ActionSpec:
    rule = WriteRule(
        name=f"{app.kind}_edit_{app.noun}_tags",
        method="PUT",
        path=f"/api/{app.api}/{app.noun}/editor",
        body=BodyKind.JSON,
        ids=IdList(app.ids_key, cap=1),
        # ``applyTags`` is always sent: an editor without it adds.
        free_body={"tags": Numbers(cap=MAX_TAGS), "applyTags": Text("add|remove", 6)},
    )

    async def plan(context: PlanContext, arguments: Any) -> Plan:
        instance = arr.instance_of(context, app, arguments.instance)
        wanted = tuple(arguments.tags)
        _settled(context, instance, wanted, nameable=ANY_LABEL if app.any_label else LABEL)
        started, app_name = await arr.read_status(context, app, instance)
        item = await arr.plan_item(
            context,
            app,
            instance,
            getattr(arguments, app.id_name),
            getattr(arguments, app.public_name),
        )
        known = await arr.app_tags(context, app, instance)
        ids: list[int] = []
        for label in wanted:
            # As the apps lower a label, so that no other tag is taken for the one named.
            found = [key for key, one in known.items() if one.lower() == label.lower()]
            if not found:
                raise PlanRefused(
                    "unknown_tag",
                    f"{app.app} has no tag of one of these labels. {app.kind}_create_tag makes "
                    "a new one.",
                )
            if len(found) > 1:
                raise PlanRefused(
                    "ambiguous_tag",
                    f"{app.app} has two tags whose labels differ only in upper and lower case. "
                    f"Rename one in {app.app}.",
                )
            ids.append(found[0])
        add = arguments.change == "add"
        send = tuple(sorted(one for one in ids if (one in item.tags) is not add))
        stays = len(set(item.tags) - set(send))
        await arr.checked_profiles(context, app, instance, item)
        # What is to be added or removed, never the item's whole list. How many others stay is
        # said before the send alone: the app's rules can change them in the same save.
        moved = Change("tags_to_add" if add else "tags_to_remove", None, arr.labels(known, send))
        kept = "1 other tag stays" if stays == 1 else f"{stays} other tags stay"
        return Plan(
            target=item.target(app),
            changes=(moved,) if send else (),
            before_send=(f"{kept} as {'it is' if stays == 1 else 'they are'}.",)
            if send and stays
            else (),
            facts={
                **item.facts(),
                "apply_tags": arguments.change,
                "send": send,
                "send_labels": arr.labels(known, send),
                "queued": await arr.queued(context, app, instance, item),
                "app_started": started,
                "app_name": app_name,
            },
            no_change=not send,
        )

    def planned(plan: Plan) -> tuple[int, int | str, str, tuple[int, ...]]:
        item_id, public = plan.facts.get("item_id"), plan.facts.get("public_id")
        how, send = plan.facts.get("apply_tags"), plan.facts.get("send")
        if how not in ("add", "remove") or not isinstance(send, tuple) or not send:
            raise ValueError("this plan names no tags to send")
        moved = "tags_to_add" if how == "add" else "tags_to_remove"
        if len(plan.changes) != 1 or plan.changes[0].field != moved:
            raise ValueError("this plan holds no change of tags")
        if type(item_id) is not int or not isinstance(public, int | str):
            raise ValueError("this plan names no item")
        return item_id, public, str(how), send

    def expected(plan: Plan) -> ExpectedRequest:
        item_id, _, how, send = planned(plan)
        return ExpectedRequest(
            rule=rule.name,
            body={app.ids_key: [item_id], "tags": list(send), "applyTags": how},
        )

    def meaning(plan: Plan) -> str:
        auto = " Its auto tagging rules run on the same save." if app.auto_tags else ""
        return (
            "Tags decide which indexers, download clients, delay and release profiles and "
            f"notifications apply, also to releases already waiting, so {app.app} can download "
            f"something, or drop a waiting release, because of this.{auto}{arr.queue_warning(plan)}"
        )

    def phrase(plan: Plan) -> str:
        return "Add tags to" if plan.facts.get("apply_tags") == "add" else "Remove tags from"

    async def apply(context: ApplyContext, plan: Plan) -> ApplyResult:
        item_id, public, how, send = planned(plan)
        old: Any = plan.facts["tag_ids"]
        sent_labels: Any = plan.facts["send_labels"]
        after = set(old) | set(send) if how == "add" else set(old) - set(send)

        async def look(instance: str) -> Seen:
            item, other = await arr.look_at_item(context, app, instance, item_id, public)
            if other:
                return Seen(other, other)
            # Of the tags asked for, those the item now has, or no longer has.
            held = tuple(one for one in send if (one in item.tags) is (how == "add"))
            field = "asked_tags_on_the_item" if how == "add" else "asked_tags_off_the_item"
            known = await arr.app_tags(context, app, instance)
            change = Change(field, sent_labels, arr.labels(known, held))
            expected_now = (after - set(send)) | (set(send) & set(item.tags))
            return Seen(
                (change,),
                () if len(held) == len(send) else (change,),
                arr.other_tags(expected_now, item.tags),
            )

        return await arr.send_once(context, app, expected(plan), look)

    return _spec(
        app,
        name=f"{app.kind}_change_tags",
        title=title,
        description=description,
        input_model=input_model,
        plan=plan,
        apply=apply,
        expected=expected,
        meaning=meaning,
        phrase=phrase,
        own_words=True,
        owner_may_delegate=True,
        owner_settings=frozenset({OwnerSetting.TAGS}),
        tag_form=as_the_apps_store,
        plan_reads=(
            "status",
            app.noun,
            "tags",
            "quality_profiles",
            *(("metadata_profiles",) if app.metadata_profile else ()),
            *(("queue",) if app.queue else ()),
        ),
        write_rules=(rule,),
    )


# --- a new tag ------------------------------------------------------------------------------------


def create_tag_action(app: ArrApp, title: str, description: str) -> ActionSpec:
    rule = WriteRule(
        name=f"{app.kind}_add_tag",
        method="POST",
        path=f"/api/{app.api}/tag",
        body=BodyKind.JSON,
        free_body={"label": Text(LABEL, MAX_LABEL)},
    )

    async def plan(context: PlanContext, arguments: Any) -> Plan:
        instance = arr.instance_of(context, app, arguments.instance)
        label: str = arguments.label
        if _means_every(label):
            raise PlanRefused("reserved_label", "MCParr does not send this word as a label.")
        _settled(context, instance, (label,), nameable=LABEL)
        started, app_name = await arr.read_status(context, app, instance)
        known = await arr.app_tags(context, app, instance)
        exists = any(one.lower() == label.lower() for one in known.values())
        return Plan(
            target=Target(identity=f"tag:{label}", title=label),
            changes=() if exists else (Change("tag", None, label),),
            facts={"label": label, "app_started": started, "app_name": app_name},
            no_change=exists,
        )

    def planned(plan: Plan) -> str:
        label = plan.facts.get("label")
        if (
            not isinstance(label, str)
            or len(plan.changes) != 1
            or plan.changes[0] != Change("tag", None, label)
        ):
            raise ValueError("this plan holds no new tag")
        return label

    def expected(plan: Plan) -> ExpectedRequest:
        return ExpectedRequest(rule=rule.name, body={"label": planned(plan)})

    def meaning(plan: Plan) -> str:
        return (
            f"The new tag is on nothing. {app.app} deletes a tag that stays unused, at its daily "
            "cleanup."
        )

    def phrase(plan: Plan) -> str:
        return "Create the tag"

    async def apply(context: ApplyContext, plan: Plan) -> ApplyResult:
        label = planned(plan)

        async def look(instance: str) -> Seen:
            known = await arr.app_tags(context, app, instance)
            exists = label in known.values()
            made = (Change("tag", label, label),) if exists else ()
            return arr.seen(Change("tag_exists", True, exists), made=made)

        return await arr.send_once(context, app, expected(plan), look)

    return _spec(
        app,
        name=f"{app.kind}_create_tag",
        title=title,
        description=description,
        input_model=CreateTagInput,
        plan=plan,
        apply=apply,
        expected=expected,
        meaning=meaning,
        phrase=phrase,
        own_words=True,
        # A new name in the app: a person, always.
        owner_may_delegate=False,
        plan_reads=("status", "tags"),
        owner_settings=frozenset({OwnerSetting.TAGS}),
        tag_form=as_the_apps_store,
        write_rules=(rule,),
    )
