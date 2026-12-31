// What a change's switch on Settings, Changes stands for, and what a save writes for it.
//
// The server offers a change only where the switch of its kind on the instance and its own switch
// are both on. The page has one switch for it, which is on where both are. So config.yaml can hold
// a change's own switch on under a kind that is off: that change is shown as off, and must not come
// on because another one of its kind is turned on. Where a switch of a kind is touched, the patch
// therefore writes every own switch of that kind as the page shows it.

import type { ChangeAction, ChangeInstance, ChangePatch, ChangeSettings } from "../api";

type InstancePatch = NonNullable<ChangePatch["instances"]>[string];

export function switchedOn(instance: ChangeInstance, action: ChangeAction): boolean {
  return instance.classes[action.class] === true && action.on;
}

// What to write for one instance. ``edits`` holds the switches that differ from what is shown, by
// the action's name. Null where nothing of this instance was touched.
export function instancePatch(
  instance: ChangeInstance,
  edits: Readonly<Record<string, boolean>>,
): InstancePatch | null {
  const classes: Record<string, boolean> = {};
  const actions: Record<string, boolean> = {};
  const touched = new Set(
    instance.actions.filter((one) => Object.hasOwn(edits, one.name)).map((one) => one.class),
  );
  if (touched.size === 0) {
    return null;
  }
  for (const cls of touched) {
    const mine = instance.actions.filter((one) => one.class === cls);
    const wanted = (one: ChangeAction): boolean => edits[one.name] ?? switchedOn(instance, one);
    const any = mine.some(wanted);
    if (instance.classes[cls] !== any) {
      classes[cls] = any;
    }
    for (const one of mine) {
      if (wanted(one) !== one.on) {
        actions[one.name] = wanted(one);
      }
    }
  }
  return { classes, actions };
}

// Whether "Turn everything off" has anything to turn off.
export function anythingOn(settings: ChangeSettings): boolean {
  return (
    settings.enabled ||
    (settings.offered?.length ?? 0) > 0 ||
    settings.instances.some(
      (one) =>
        Object.values(one.classes).includes(true) || one.actions.some((action) => action.on),
    )
  );
}

// Allow changes and every switch of every instance, off. Who confirms, the lists and the limits
// stay as they are.
export function everythingOff(settings: ChangeSettings): ChangePatch {
  const patch: ChangePatch = { enabled: false };
  for (const instance of settings.instances) {
    const off = (names: string[]): Record<string, boolean> =>
      Object.fromEntries(names.map((name) => [name, false]));
    const classes = off(Object.keys(instance.classes).filter((cls) => instance.classes[cls]));
    const actions = off(instance.actions.filter((one) => one.on).map((one) => one.name));
    if (Object.keys(classes).length + Object.keys(actions).length > 0) {
      patch.instances = { ...patch.instances, [instance.name]: { classes, actions } };
    }
  }
  return patch;
}
