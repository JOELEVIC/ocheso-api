"""Contact masking in the lesson chat (spec §9, §10): what is hidden, what stays.

Runs against a database that has db/academy.sql applied (db/test/test_db.sh):

    python3 db/test/test_masking.py postgresql://postgres@127.0.0.1:55434/ocheso_test_masking

Each case goes through private.mask_contacts_text, the function the only
trigger on lesson_messages uses. "hidden" cases must lose the contact detail
entirely; "kept" cases must come back unchanged.
"""
from __future__ import annotations

import subprocess
import sys

DB = sys.argv[1] if len(sys.argv) > 1 else "postgresql://postgres@127.0.0.1:55434/ocheso_test"
MARK = "[hidden until your 3rd lesson]"

# (text, the part that must disappear)
HIDDEN = [
    # Nigerian mobile numbers, the ways people actually type them
    ("call 08031234567", "08031234567"),
    ("call 0803 123 4567", "0803 123 4567"),
    ("call 0803-123-4567", "0803-123-4567"),
    ("call 0803.123.4567", "0803.123.4567"),
    ("call +2348031234567", "+2348031234567"),
    ("call +234 803 123 4567", "+234 803 123 4567"),
    ("call +234 (0) 803 123 4567", "803 123 4567"),
    ("call 2348031234567", "2348031234567"),
    ("call 234 803 123 4567", "234 803 123 4567"),
    ("text 07012345678 please", "07012345678"),
    ("my glo is 0905 555 1234", "0905 555 1234"),
    ("airtel 0812 345 6789", "0812 345 6789"),
    # other countries' numbers
    ("ring +44 7700 900123", "+44 7700 900123"),
    ("ring +1 (415) 555-0100", "+1 (415) 555-0100"),
    # emails, plain and spelt out
    ("mail bola.adeyemi@gmail.com", "bola.adeyemi@gmail.com"),
    ("mail BOLA@Yahoo.co.uk", "BOLA@Yahoo.co.uk"),
    ("mail bola (at) gmail (dot) com", "gmail"),
    ("mail bola at gmail dot com", "gmail"),
    ("mail bola[at]outlook[dot]com", "outlook"),
    # handles and messaging links
    ("find me @bola_chess", "@bola_chess"),
    ("IG: @bola.plays", "@bola.plays"),
    ("wa.me/2348031234567", "wa.me"),
    ("https://wa.me/2348031234567", "wa.me"),
    ("join https://chat.whatsapp.com/AbCdEf123", "whatsapp"),
    ("t.me/bolachess", "t.me"),
    ("https://telegram.me/bolachess", "telegram"),
    ("signal.me/#p/+2348031234567", "signal.me"),
]

# Chess talk, times, dates and ratings stay as they are.
KEPT = [
    "1.e4 e5 2.Nf3 Nc6 3.Bb5 a6",
    "See you on 2027-01-11 at 18:00",
    "Lesson moved to 7:30pm, Saturday 16 Jan",
    "My rapid is 1450 and my FIDE is 1612",
    "We did 25 puzzles in 40 minutes",
    "Play 3 rated rapid games, 15+10",
    "The Lucena position: Rook on the 4th rank",
    "Qxf7+ Kxf7 Ng5+ wins",
    "Score 2.5/5 at the Lagos Open",
    "Price is 6,000 naira for 60 minutes",
    "Read chapter 12, pages 100-120",
]


def mask(text: str) -> str:
    lit = "'" + text.replace("'", "''") + "'"
    out = subprocess.run(["psql", DB, "-X", "-tAq", "-v", "ON_ERROR_STOP=1",
                          "-c", f"select private.mask_contacts_text({lit})"],
                         capture_output=True, text=True)
    if out.returncode != 0:
        raise SystemExit(out.stderr)
    return out.stdout.rstrip("\n")


failures = 0
for text, secret in HIDDEN:
    got = mask(text)
    ok = MARK in got and secret.lower() not in got.lower()
    print(("ok   " if ok else "FAIL ") + f"hides {secret!r}: {got!r}")
    failures += not ok
for text in KEPT:
    got = mask(text)
    ok = got == text
    print(("ok   " if ok else "FAIL ") + f"keeps {text!r}" + ("" if ok else f" -> {got!r}"))
    failures += not ok

print(f"{len(HIDDEN) + len(KEPT) - failures}/{len(HIDDEN) + len(KEPT)} passed")
sys.exit(1 if failures else 0)
