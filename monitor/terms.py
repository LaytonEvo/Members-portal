"""Giveaway terms and conditions, built from the agreed template.

The template has not yet been reviewed by a solicitor. Anything not filled in
stays as a [PLACEHOLDER], and terms with placeholders are never shown publicly.
"""
import re

# filled in once, on the giveaway settings page
ONCE = {
    "promoter": ("Company's registered name", "PROMOTER LEGAL NAME"),
    "address": ("Registered address", "REGISTERED ADDRESS"),
    "company_number": ("Company number", "COMPANY NUMBER"),
    "contact_email": ("Email for questions", "CONTACT EMAIL"),
    "privacy_link": ("Privacy policy link", "PRIVACY POLICY LINK"),
    "entry_method": ("How members enter (a full sentence)", "ENTRY METHOD"),
    "free_entry": ("How to enter without paying (a full sentence)", "FREE ENTRY ROUTE"),
    "notify_days": ("Days to contact the winner", "NOTIFY PERIOD"),
    "claim_days": ("Days the winner has to reply", "CLAIM PERIOD"),
    "delivery_days": ("Days to send the prize", "DELIVERY PERIOD"),
}
# filled in for each giveaway
EACH = {
    "prize_value": ("Prize value in pounds", "PRIZE VALUE"),
    "prize_options": ("Size, colour or hand, and whether the winner chooses (a full sentence)", "PRIZE OPTIONS"),
    "winners": ("Number of winners", "NUMBER OF WINNERS"),
    "opens": ("Entries open (date and UK time)", "OPENING DATE AND TIME"),
    "closes": ("Entries close (date and UK time)", "CLOSING DATE AND TIME"),
    "draw_date": ("Draw date", "DRAW DATE"),
    "tiers": ("Membership levels that can enter", "ELIGIBLE TIERS"),
    "entries": ("Entries each level receives", "ENTRIES PER TIER"),
}

CLAUSES = [
    ("The promoter", 'This giveaway is run by [PROMOTER LEGAL NAME], trading as Evolution Golf, of [REGISTERED ADDRESS] (company number [COMPANY NUMBER]). "We" and "us" mean that company.'),
    ("Who can enter", "The giveaway is open to UK residents aged 18 or over who hold an Evolution Golf membership at one of these levels when the giveaway closes: [ELIGIBLE TIERS]. Our employees, their immediate families, and anyone professionally connected with the giveaway cannot enter."),
    ("When it runs", "The giveaway opens at [OPENING DATE AND TIME] and closes at [CLOSING DATE AND TIME], UK time. Entries received after it closes are not counted."),
    ("How to enter", "[ENTRY METHOD] The number of entries you receive depends on your membership level: [ENTRIES PER TIER]. Extra entries may be given as a monthly member reward and are shown in your portal account."),
    ("Entering without paying", "[FREE ENTRY ROUTE]"),
    ("Social media", "Liking, sharing, following or commenting on our social media posts does not count as an entry and does not improve your chance of winning."),
    ("The prize", "[NUMBER OF WINNERS] winner(s) will each receive [PRIZE], with an approximate retail value of £[PRIZE VALUE]. [PRIZE OPTIONS] The prize is subject to availability. If it becomes unavailable we will provide a prize of equal or greater value. There is no cash alternative and the prize cannot be transferred or exchanged."),
    ("Choosing the winner", "The winner(s) will be drawn at random from all valid entries on [DRAW DATE], using a computer process that produces verifiably random results."),
    ("Telling the winner", "We will contact each winner within [NOTIFY PERIOD] days of the draw, using the email address on their membership account. A winner must reply within [CLAIM PERIOD] days to confirm their details. If they do not, or if they turn out not to be eligible, we will draw another winner in the same way."),
    ("Delivery", "We will send the prize free of charge to a UK address within [DELIVERY PERIOD] days of the winner confirming their details."),
    ("Announcing the winner", "We will announce each winner's first name and county in the members portal and on our website and social media channels. If you win and do not want this, tell us when we contact you. We may still be required to give a winner's surname and county to the Advertising Standards Authority, and will make them available to anyone who asks within one month of the closing date unless the winner has objected."),
    ("Your information", "We use entrants' personal information only to run the giveaway and to contact and announce winners, in line with our privacy policy at [PRIVACY POLICY LINK]."),
    ("Instagram, Facebook and TikTok", "This giveaway is in no way sponsored, endorsed or administered by, or associated with, Instagram, Facebook, Meta or TikTok. You are giving your information to us and not to those platforms, and by entering you release them from any responsibility for the giveaway."),
    ("Disqualification", "We may disqualify any entry that breaks these terms, that was made by automated means, or that comes from a membership cancelled or refunded before the giveaway closes."),
    ("Changes", "We may change, suspend or cancel the giveaway if something outside our reasonable control makes that necessary. If we do, we will tell entrants as soon as we reasonably can."),
    ("Our responsibility to you", "Nothing in these terms limits our liability for death or personal injury caused by our negligence, for fraud, or for anything else that cannot be limited by law. Otherwise, we are not responsible for entries that are lost or delayed for reasons outside our control. Your statutory rights are not affected."),
    ("Our decision", "Our decision on all matters relating to the giveaway is final."),
    ("Law", "These terms are governed by the law of England and Wales, and its courts will deal with any dispute."),
    ("Questions", "Contact us at [CONTACT EMAIL]."),
]
SHORT = ("UK residents, 18+. Evolution Golf members only ([ELIGIBLE TIERS]). Enter in the members portal. "
         "Closes [CLOSING DATE AND TIME]. [NUMBER OF WINNERS] winner drawn at random on [DRAW DATE]. "
         "No cash alternative. Full terms: [TERMS LINK]. This giveaway is not sponsored, endorsed or "
         "administered by, or associated with, [PLATFORM].")
MONTHS = ["January", "February", "March", "April", "May", "June", "July", "August", "September", "October",
          "November", "December"]


def name(ym: str) -> str:
    y, m = ym.split("-")
    return f"{MONTHS[int(m) - 1]} {y} Member Giveaway"


def _values(once: dict, each: dict, prize: str, link: str) -> dict:
    v = {"PRIZE": prize.strip(), "TERMS LINK": link}
    for src, spec in ((once, ONCE), (each, EACH)):
        for key, (_, token) in spec.items():
            v[token] = str(src.get(key) or "").strip()
    return v


def _fill(text: str, v: dict) -> str:
    return re.sub(r"\[([A-Z ]+)\]", lambda m: v.get(m.group(1)) or m.group(0), text)


def build(ym: str, once: dict, each: dict, prize: str, link: str) -> dict:
    v = _values(once, each, prize, link)
    clauses = [(h, _fill(t, v)) for h, t in CLAUSES]
    missing = sorted({m for _, t in clauses for m in re.findall(r"\[([A-Z ]+)\]", t)})
    short = {p: _fill(SHORT, {**v, "PLATFORM": p}) for p in ("Instagram", "Facebook", "TikTok")}
    return {"title": f"{name(ym)}: Terms and Conditions", "clauses": clauses, "missing": missing, "short": short}
