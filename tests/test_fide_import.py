"""tools/import_fide_list.py against a sample in FIDE's TXT layout."""

from __future__ import annotations

import io
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "tools"))

import import_fide_list as imp  # noqa: E402

HEADER = ("ID Number      Name                                                         Fed Sex Tit  WTit OTit           "
          "FOA SRtng SGm SK RRtng RGm Rk BRtng BGm BK B-day Flag")


def line(fid, name, fed, sex, tit, wtit, s, r, b, year):
    cols = imp.spans(HEADER)
    buf = [" "] * 200
    for key, val in [("fide_id", fid), ("name", name), ("fed", fed), ("sex", sex), ("title", tit),
                     ("w_title", wtit), ("standard", s), ("rapid", r), ("blitz", b), ("b_year", year)]:
        start = cols[key][0]
        buf[start:start + len(val)] = list(val)
    return "".join(buf).rstrip()


def test_spans_find_every_column():
    cols = imp.spans(HEADER)
    assert set(cols) == set(imp.COLUMNS.values())
    assert cols["fide_id"][0] == 0 and cols["name"][0] == HEADER.index("Name")
    assert cols["name"][1] == HEADER.index("Fed")


def test_rows_keep_chosen_federations_and_clean_numbers():
    text = "\n".join([
        HEADER,
        line("8500123", "Okafor, Adaeze", "NGR", "F", "", "WFM", "1980", "1900", "0", "1996"),
        line("1503014", "Carlsen, Magnus", "NOR", "M", "GM", "", "2830", "2820", "2880", "1990"),
        line("13700050", "Mensah, Kofi", "GHA", "M", "", "", "", "1650", "", "0000"),
    ]) + "\n"
    got = list(imp.rows(io.StringIO(text), {"NGR", "GHA"}))
    assert [r["fide_id"] for r in got] == ["8500123", "13700050"]
    ada = got[0]
    assert ada["name"] == "Okafor, Adaeze" and ada["w_title"] == "WFM" and ada["title"] is None
    assert (ada["standard"], ada["rapid"], ada["blitz"], ada["b_year"]) == ("1980", "1900", None, "1996")
    assert got[1]["standard"] is None and got[1]["b_year"] is None


def test_output_is_one_transaction_of_sql(tmp_path, capsys):
    f = tmp_path / "list.txt"
    f.write_text(HEADER + "\n" + line("8500123", "Okafor, Adaeze", "NGR", "F", "", "", "1980", "", "", "1996") + "\n",
                 encoding="latin-1")
    assert imp.main([str(f), "--month", "2027-01"]) == 0
    out = capsys.readouterr().out
    assert out.startswith("begin;") and out.rstrip().endswith("commit;")
    assert "8500123\tOkafor, Adaeze\tNGR" in out and "'2027-01-01'" in out
