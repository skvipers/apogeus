"""Identity and notification preferences of the owner, applied to the live instance."""
import re

from apogeus.personality import parse_quiet_hours
from apogeus.runtime.notifier import owner_timezone

from .store import Fault, require


def identity(core):
    style = core.personality.style()
    profile_name = core.memory.owner_profile()["name"]
    return {"owner_name": style.get("owner_address", profile_name),
            "address": style["address"], "assistant_name": core.personality.assistant_name,
            "configured": "owner_address" in style or bool(profile_name)}


def routine(core):
    style = core.personality.style()
    zone = style.get("routine_timezone") or core.cfg.get("instance.timezone") or "local"
    return {"initiative_mode": style.get("initiative_mode", "balanced"),
            "quiet_hours": style["quiet_hours"], "timezone": zone,
            "configured": "initiative_mode" in style}


def apply(core, db, section, payload):
    current = identity(core) if section == "identity" else routine(core)
    keys = current.keys() - {"configured"}
    expected, values = payload.get("expected"), payload.get("fields")
    require(set(payload) == {"expected", "fields"} and isinstance(values, dict)
            and values.keys() == keys and isinstance(expected, dict) and expected.keys() == keys
            and all(isinstance(v, str) for v in values.values()))
    require(all(current[k] in (expected[k], values[k]) for k in keys), 409, "preferences_changed")
    if section == "identity":
        name, owner = values["assistant_name"].strip(), values["owner_name"].strip()
        require(0 < len(name) <= 80 and len(owner) <= 80 and all(c.isprintable() for c in name + owner)
                and values["address"] in ("ты", "вы"), 422, "identity_invalid")
        core.personality.save_preferences({"assistant_name": name, "owner_address": owner,
                                           "address": values["address"]})
        core.personality.assistant_name = core.contacts.assistant_name = core.guests.assistant_name = name
        core.settings(db)
        return identity(core)
    mode, hours, zone = values["initiative_mode"], values["quiet_hours"], values["timezone"].strip()
    require(mode in ("quiet", "balanced", "active"), 422, "initiative_mode_invalid")
    require(re.fullmatch(r"[0-9]{2}:[0-9]{2}-[0-9]{2}:[0-9]{2}", hours), 422, "invalid_quiet_hours")
    try:
        parse_quiet_hours(hours)
    except ValueError:
        raise Fault(422, "invalid_quiet_hours") from None
    require(0 < len(zone) <= 128 and zone.isprintable(), 422, "timezone_invalid")
    try:
        owner_timezone(zone)
    except ValueError:
        raise Fault(422, "timezone_invalid") from None
    core.personality.save_preferences({"initiative_mode": mode, "quiet_hours": hours,
                                       "routine_timezone": zone})
    core.settings(db)
    return routine(core)
