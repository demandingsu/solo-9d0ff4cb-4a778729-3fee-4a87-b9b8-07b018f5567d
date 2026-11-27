"""Three-way merge for take-edit forms.

An edit form is treated as a snapshot of a small set of *items*:

* the take label is one standalone item (key ``"label"``);
* every tracked prop is one item grouping its appearance checkbox with its
  entry/exit states (key ``("prop", prop_id)``).

Each edit page carries the snapshot as it was when the page was opened
(``base``).  On save the submitted snapshot (``ours``) is merged with the
snapshot currently stored in the database (``current``):

* item unchanged from ``base`` on our side  -> keep ``current``;
* only our side changed it                  -> take ``ours``;
* both sides changed it to the same value   -> take that value;
* both sides changed it to different values -> conflict.

The merge is total: callers must not write anything when conflicts are
reported ("整次退回").  The functions here are pure and side-effect free so
the policy can be unit tested without Flask or a database.
"""

from __future__ import annotations

from typing import Any, Optional

LABEL_KEY = "label"
# A prop item key is ("prop", <prop id>).
PropKey = tuple[str, int]
ItemKey = str | PropKey

MISSING = object()


def prop_key(prop_id: int) -> PropKey:
    return ("prop", int(prop_id))


def make_prop_item(
    present: bool,
    entry: Optional[str] = None,
    exit_state: Optional[str] = None,
) -> tuple:
    """Canonical comparable value of one prop item.

    When the prop is not on screen the entry/exit selects are meaningless and
    are deliberately ignored, so an untouched form and a minimal client that
    only sends the checkbox compare equal.
    """
    if present:
        return ("present", entry, exit_state)
    return ("absent",)


def snapshot_from_take(take, props) -> dict[ItemKey, tuple]:
    """Build the canonical snapshot for a persisted ``Take``."""
    snapshot: dict[ItemKey, tuple] = {LABEL_KEY: take.label}
    for prop in props:
        pair = take.presence.get(prop.id)
        if pair is None:
            snapshot[prop_key(prop.id)] = make_prop_item(False)
        else:
            snapshot[prop_key(prop.id)] = make_prop_item(True, pair[0], pair[1])
    return snapshot


def merge_snapshots(
    base: dict[ItemKey, Any],
    ours: dict[ItemKey, Any],
    current: dict[ItemKey, Any],
) -> tuple[dict[ItemKey, Any], list[dict[str, Any]]]:
    """Three-way merge item maps.

    Returns ``(merged, conflicts)``.  ``merged`` always starts from
    ``current`` so items this form did not even render (e.g. a prop added by
    someone else after the page was opened) are preserved untouched.
    ``conflicts`` is a list of ``{"key", "base", "ours", "current"}`` dicts.
    """
    merged: dict[ItemKey, Any] = dict(current)
    conflicts: list[dict[str, Any]] = []

    for key, ours_value in ours.items():
        base_value = base.get(key, MISSING) if base is not None else MISSING
        current_value = current.get(key, MISSING)

        if base_value is MISSING:
            # Incomplete baseline: assume the opener saw whatever is stored
            # now for an unlisted item, which makes our explicit value apply
            # without flagging a phantom conflict.
            base_value = current_value

        if ours_value == base_value:
            # We did not touch this item: the latest saved value wins.
            if current_value is not MISSING:
                merged[key] = current_value
            else:
                merged.pop(key, None)
        elif current_value is MISSING or current_value == base_value:
            # Nobody else changed the item (or it no longer exists).
            merged[key] = ours_value
        elif current_value == ours_value:
            # Both sides independently arrived at the same value.
            merged[key] = ours_value
        else:
            conflicts.append(
                {
                    "key": key,
                    "base": base_value,
                    "ours": ours_value,
                    "current": current_value,
                }
            )
            merged[key] = current_value

    # Items absent from ``ours`` stay exactly as currently saved.
    for key, current_value in current.items():
        merged.setdefault(key, current_value)

    return merged, conflicts


def prop_item_to_fields(item: tuple) -> tuple[bool, Optional[str], Optional[str]]:
    """Inverse of :func:`make_prop_item` for persistence."""
    if item and item[0] == "present":
        return True, item[1], item[2]
    return False, None, None


def describe_item(key: ItemKey, props_by_id: dict[int, Any]) -> str:
    """Human readable name of an item, used in conflict listings."""
    if key == LABEL_KEY:
        return "条次名称"
    if isinstance(key, tuple) and key and key[0] == "prop":
        prop_id = key[1]
        prop = props_by_id.get(prop_id)
        name = getattr(prop, "name", None) or f"道具 #{prop_id}"
        return f"道具「{name}」的出镜/入镜/离镜"
    return str(key)


def describe_value(key: ItemKey, value: Any, props_by_id: dict[int, Any]) -> str:
    """Human readable rendering of an item value."""
    if value is MISSING or value is None:
        return "（不存在）"
    if key == LABEL_KEY:
        return f"「{value}」"
    if isinstance(key, tuple) and key and key[0] == "prop":
        if not value or value[0] != "present":
            return "不出镜"
        _, entry, exit_state = value
        return f"出镜，{entry} → {exit_state}"
    return str(value)
