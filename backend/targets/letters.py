"""Paper letters to landowners, one print view per target.

The tool never emails or texts a landowner (CASL); it drafts a letter to print and post. The
default wording uses only facts the website states (family-owned, farming since 2011, six
sites from Naramata to Osoyoos, 20+ winery buyers) and the offer the owners confirmed: on
land with no vines, H.B. Bro's plants and farms at its own cost under a long lease.

Owners can rewrite any template on the box: `python -m backend.targets letters init` copies
the defaults into $VTA_DATA_DIR/targets/templates/, and an edited file there wins. Placeholders
are {name} words filled by plain substitution (never str.format), so a template cannot reach
into the program.
"""
import os
import re
from datetime import date

from . import areas

CONTACT_EMAIL = "info@hbvineyards.com"
PLACEHOLDER_RE = re.compile(r"\{([a-z_]+)\}")
COMPARE_BELOW = 5.0       # a score this far under all our sites gets no comparison line

# One paragraph per line: the print view wraps them to the page.
COMMON_HEAD = (
    "{date}\n\n{address_block}\n\n"
    "Re: your land, PID {pid} ({acres} acres, {area_name})\n\n"
    "{salutation}\n\n"
    "We are H.B. Bro's Vineyards, a family-owned grape grower in the South Okanagan. We have "
    "farmed vineyards here since 2011, on six sites from Naramata to Osoyoos, and we sell our "
    "grapes to more than twenty BC wineries.\n\n"
)

COMMON_TAIL = (
    "\n\nIf you would like to talk, or would simply like to know what we found on your land, "
    "please get in touch with {sender} at {email}. We would walk the land with you and give "
    "you a written assessment, with no obligation.\n\n"
    "We found your name in the public land title record for this parcel. If you would rather "
    "not hear from us, tell us once and we will not contact you again.\n\n"
    "Sincerely,\n\n{sender}\nH.B. Bro's Vineyards\n{email}\n"
)

DEFAULTS = {
    "idle": COMMON_HEAD + (
        "We are writing because your land looks like good vineyard ground that is not being "
        "farmed at the moment. {frost_paragraph}\n\n"
        "We would like to plant and farm a vineyard on your land at our own cost, under a "
        "long-term lease. You would keep the land and receive rent or a share of the crop, and "
        "we would carry the farming work, the cost and the risk.") + COMMON_TAIL,
    "orchard": COMMON_HEAD + (
        "We are writing because your orchard sits on ground that could grow good wine grapes. "
        "{frost_paragraph}\n\n"
        "If you are thinking about stepping back from tree fruit, we would like to replant the "
        "land as a vineyard at our own cost and farm it under a long-term lease. You would keep "
        "the land and receive rent or a share of the crop, and we would carry the farming work, "
        "the cost and the risk.") + COMMON_TAIL,
    "vineyard": COMMON_HEAD + (
        "We are writing to introduce ourselves to vineyard owners near the blocks we farm. "
        "{frost_paragraph}\n\n"
        "If you would like help with your vineyard, we can farm it for you for a seasonal fee "
        "or a share of the crop, or lease it and carry the farming cost and risk ourselves, "
        "selling the fruit to our winery customers. If your vines were hurt by a recent "
        "freeze, we can also handle the replanting.") + COMMON_TAIL,
}


class LetterError(ValueError):
    pass


def templates_dir(folder):
    return os.path.join(folder, "templates")


def init_templates(folder):
    """Copy the default templates where the owners can edit them. Existing files are kept.
    Returns the files written."""
    out = templates_dir(folder)
    os.makedirs(out, exist_ok=True)
    written = []
    for category, text in DEFAULTS.items():
        path = os.path.join(out, f"{category}.txt")
        if not os.path.exists(path):
            with open(path, "w", encoding="utf-8") as f:
                f.write(text)
            written.append(path)
    return written


def template_for(folder, category):
    """(template text, "custom" or "default")."""
    if category not in DEFAULTS:
        raise LetterError("this target is parked as other: set a category before writing")
    path = os.path.join(templates_dir(folder), f"{category}.txt")
    if os.path.exists(path):
        with open(path, encoding="utf-8") as f:
            return f.read(), "custom"
    return DEFAULTS[category], "default"


def frost_paragraph(target, scale):
    """The frost sentence for a scored parcel: terrain only, never a promise."""
    score = target.get("frost_score")
    safe = target.get("frost_safe_acres")
    if target.get("frost_status") != "done" or score is None or not safe or safe < 0.5:
        return ""
    block = target.get("largest_safe_acres") or safe
    text = ("We studied your land with lidar elevation data, which shows where cold air drains "
            f"away on clear spring and fall nights. About {safe:.1f} acres of it lie on ground "
            f"that drains cold air well, the largest piece about {block:.1f} acres.")
    if scale:
        best = scale[0]
        closest = min(scale, key=lambda s: abs(s["frost_score"] - score))
        if score > best["frost_score"]:
            text += (" By that measure it sits higher above the cold air than any of the "
                     "vineyards we farm.")
        elif score >= scale[-1]["frost_score"] - COMPARE_BELOW:
            text += (f" By that measure it compares with {closest['name']}, one of the "
                     "vineyards we farm.")
    return text + " This compares the lie of the land only; it is not a promise against frost."


def render(folder, target, scale, sender, today=None):
    """The letter for a target: {"text", "template", "warnings"}."""
    if target["stage"] in ("do_not_contact", "ours"):
        raise LetterError(f"this target is {target['stage'].replace('_', ' ')}: no letter")
    text, source = template_for(folder, target["category"])
    warnings = []
    name = (target.get("owner_name") or "").strip()
    address = (target.get("owner_mailing_address") or "").strip()
    if not name:
        warnings.append("No owner name yet: pull the title and add it first.")
    if not address:
        warnings.append("No mailing address yet.")
    para = frost_paragraph(target, scale)
    if not para:
        warnings.append("No frost score yet, so the letter leaves the frost paragraph out.")
    named = areas.AREAS.get(target.get("area"))
    area_name = named[0] if named else (target.get("municipality") or "the South Okanagan")
    today = today or date.today()
    values = {
        "date": f"{today.day} {today:%B %Y}",
        "address_block": "\n".join(x for x in (name, address) if x) or "[owner name and address]",
        "salutation": f"Dear {name}," if name else "Dear landowner,",
        "owner_name": name or "landowner",
        "mailing_address": address,
        "pid": target["pid"],
        "acres": f"{target.get('acres') or 0:.1f}",
        "area_name": area_name,
        "frost_paragraph": para,
        "sender": sender,
        "email": CONTACT_EMAIL,
    }
    filled = PLACEHOLDER_RE.sub(lambda m: values.get(m.group(1), m.group(0)), text)
    filled = re.sub(r"[ \t]+\n", "\n", filled)          # an empty frost paragraph leaves a space
    filled = re.sub(r"\n{3,}", "\n\n", filled).strip() + "\n"
    return {"text": filled, "template": source, "warnings": warnings}
