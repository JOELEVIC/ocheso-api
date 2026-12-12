#!/usr/bin/env python3
"""
Load FIDE's monthly public rating list into private.fide_players (spec §3.4).

FIDE publishes the list each month at https://ratings.fide.com/download_lists.phtml
("Combined list", TXT format: players_list_foa.txt inside players_list.zip).
Download and unzip it by hand, then:

    python3 tools/import_fide_list.py players_list_foa.txt --month 2027-01 > fide.sql
    psql "$DATABASE_URL" -v ON_ERROR_STOP=1 -f fide.sql

Only `--federations` (default: the academy's countries' federations) are kept,
so the table stays small. Rows the list loads replace rows added one at a time
from Lichess's FIDE mirror. The output is plain SQL; nothing here connects to a
database.
"""

from __future__ import annotations

import argparse
import re
import sys
from typing import Iterator, Optional, TextIO

# The header names in the TXT list, mapped to our columns.
COLUMNS = {
    "ID Number": "fide_id", "Name": "name", "Fed": "fed", "Sex": "sex", "Tit": "title", "WTit": "w_title",
    "SRtng": "standard", "RRtng": "rapid", "BRtng": "blitz", "B-day": "b_year",
}
DEFAULT_FEDS = "NGR,GHA"


def spans(header: str) -> dict[str, tuple[int, int]]:
    """Each column's [start, end): columns are left-aligned under their header
    word and run to where the next header word starts. "ID Number" is one word."""
    words = [(m.start(), m.group()) for m in re.finditer(r"ID Number|\S+", header)]
    out = {}
    for i, (start, word) in enumerate(words):
        if word in COLUMNS:
            end = words[i + 1][0] if i + 1 < len(words) else 10_000
            out[COLUMNS[word]] = (start, end)
    return out


def rows(fh: TextIO, feds: set[str]) -> Iterator[dict[str, Optional[str]]]:
    header = fh.readline().rstrip("\n")
    cols = spans(header)
    missing = {"fide_id", "name", "fed"} - cols.keys()
    if missing:
        raise SystemExit(f"Not a FIDE TXT list: no {', '.join(sorted(missing))} column in the header.")
    for line in fh:
        line = line.rstrip("\n")
        rec = {k: line[a:b].strip() or None for k, (a, b) in cols.items()}
        if not rec.get("fide_id") or not str(rec["fide_id"]).isdigit():
            continue
        if feds and rec.get("fed") not in feds:
            continue
        for k in ("standard", "rapid", "blitz", "b_year"):
            v = rec.get(k)
            rec[k] = v if v and v.isdigit() and int(v) > 0 else None
        yield rec


def copy_value(v: Optional[str]) -> str:
    if v is None:
        return r"\N"
    return v.replace("\\", "\\\\").replace("\t", " ").replace("\n", " ")


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("listfile")
    ap.add_argument("--month", required=True, help="the list's month, YYYY-MM")
    ap.add_argument("--federations", default=DEFAULT_FEDS, help="comma-separated, or 'all'")
    args = ap.parse_args(argv)
    if not re.fullmatch(r"\d{4}-\d{2}", args.month):
        raise SystemExit("--month is YYYY-MM")
    feds = set() if args.federations == "all" else {f.strip().upper() for f in args.federations.split(",") if f.strip()}

    out = sys.stdout
    out.write("begin;\n")
    out.write("create temp table fide_in (fide_id bigint, name text, fed text, sex text, title text, w_title text, "
              "b_year int, standard int, rapid int, blitz int) on commit drop;\n")
    out.write("copy fide_in from stdin;\n")
    n = 0
    with open(args.listfile, encoding="latin-1") as fh:
        for rec in rows(fh, feds):
            out.write("\t".join(copy_value(rec.get(k)) for k in
                                ("fide_id", "name", "fed", "sex", "title", "w_title", "b_year", "standard", "rapid",
                                 "blitz")) + "\n")
            n += 1
    out.write("\\.\n")
    out.write(
        "insert into private.fide_players (fide_id, name, fed, sex, title, w_title, b_year, standard, rapid, blitz, "
        "source, list_month, updated_at)\n"
        f"select fide_id, name, fed, sex, title, w_title, b_year, standard, rapid, blitz, 'list', '{args.month}-01', now()"
        " from fide_in\n"
        "on conflict (fide_id) do update set name = excluded.name, fed = excluded.fed, sex = excluded.sex,"
        " title = excluded.title, w_title = excluded.w_title, b_year = excluded.b_year,"
        " standard = excluded.standard, rapid = excluded.rapid, blitz = excluded.blitz, source = 'list',"
        " list_month = excluded.list_month, updated_at = now();\n")
    out.write("commit;\n")
    print(f"{n} players", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
