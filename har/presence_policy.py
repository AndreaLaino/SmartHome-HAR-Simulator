"""Optional per-activity prerequisites from explicitly configured routine periods."""


def period_metered_requirement(period):
    """Return the presence requirement for mandatory measured appliance power, if any."""
    if "require_device_on" not in period:
        return period.get("require_presence")
    if period["require_device_on"] is True:
        return period.get("require_presence") is True
    return None


def activity_requirements(plans, labels):
    requirements, unrestricted = {}, set()
    for plan in plans:
        for period in plan.get("periods", []):
            for label in period.get("labels") or []:
                if label not in labels:
                    continue
                required = period_metered_requirement(period)
                if required is None:
                    unrestricted.add(label)
                    continue
                category = period.get("category")
                if type(required) is not bool or not isinstance(category, str) or period.get("mode") != "use":
                    raise ValueError(f"Invalid presence requirement for {label}.")
                alternatives = requirements.setdefault(label, {})
                previous = alternatives.get(category)
                location = period.get("presence_at")
                if required is False or previous is False:
                    alternatives[category] = False
                elif location is not None or isinstance(previous, list):
                    places = list(previous) if isinstance(previous, list) else [None] if previous is True else []
                    place = location.casefold() if location else None
                    alternatives[category] = list(dict.fromkeys([*places, place]))
                else:
                    alternatives[category] = True
    # A routine can describe other versions of the same activity, such as
    # relaxing on the sofa as well as watching a metered television.
    return {label: alternatives for label, alternatives in requirements.items() if label not in unrestricted}


def requirement_channels(alternatives):
    for category, required in alternatives.items():
        places = required if isinstance(required, list) else [None]
        for place in places:
            if place is None:
                measurement = "metered_presence" if required else "metered_power"
                key = f"{measurement}/{category}"
            else:
                key = f"metered_presence_at/{category}/{place}"
            yield f"{key}/observed/latest", f"{key}/active/latest"


def activity_eligible(alternatives, values):
    evidence = [bool(values[active]) if values[observed] else None
                for observed, active in requirement_channels(alternatives)]
    if True in evidence:
        return True
    return None if None in evidence else False
