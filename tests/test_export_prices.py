"""tools/export_prices.py — 육의전 시세 → 수익예측기 가격 JSON. 합성 데이터만."""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "tools"))

import export_prices as EP  # noqa: E402

NOW = 1_797_000_000.0
THUNDER_COMPAT, THUNDER = "雷", "雷"


def row(key, name, price, qty=1, *, last=NOW - 60, exp=NOW + 3600, category="item"):
    return {"listing_key": key, "item_name": name, "price": price, "quantity": qty, "seller": "판매자A",
            "category": category, "last_seen_ts": last, "expires_by_ts": exp}


def fake_fetcher(rows, page_size=2, server_time=NOW):
    """§3-3 의 (last_seen_ts, listing_key) 오름차순 keyset 커서를 흉내 낸다."""
    ordered = sorted(rows, key=lambda r: (r["last_seen_ts"], r["listing_key"]))
    calls = []

    def fetch(since_ts, since_key):
        calls.append((since_ts, since_key))
        page = [r for r in ordered if (r["last_seen_ts"], r["listing_key"]) > (since_ts, since_key)][:page_size]
        nxt = (page[-1]["last_seen_ts"], page[-1]["listing_key"]) if page else (since_ts, since_key)
        return {"v": 1, "server_time": server_time + len(calls), "listings": page,
                "next_since_ts": nxt[0], "next_since_key": nxt[1]}
    fetch.calls = calls
    return fetch


def test_name_key_folds_space_case_and_compat_ideograph():
    assert EP.name_key(f"고귀한 힘의 장신구({THUNDER_COMPAT})") == EP.name_key(f"고귀한힘의장신구({THUNDER})")
    assert EP.name_key("봉인의 돌") == "봉인의돌"
    assert EP.name_key("ABC") == "abc"


def test_fetch_all_follows_cursor_to_the_end_and_keeps_first_server_time():
    rows = [row(f"k{i}", "봉인의돌", 100 + i, last=NOW - 10) for i in range(5)]   # 같은 시각 5건: 키로 이어 읽어야 한다
    fetch = fake_fetcher(rows, page_size=2)
    got, st = EP.fetch_all(fetch)
    assert [r["listing_key"] for r in got] == [f"k{i}" for i in range(5)]
    assert st == NOW + 1
    assert fetch.calls[0] == (0.0, "")


def test_fetch_all_stops_when_cursor_does_not_move():
    def stuck(since_ts, since_key):
        return {"server_time": NOW, "listings": [row("k", "x", 1)], "next_since_ts": since_ts, "next_since_key": since_key}
    got, _ = EP.fetch_all(stuck)
    assert len(got) == 1


def test_live_listings_applies_expiry_age_category_and_name():
    rows = [row("ok", "봉인의돌", 10),
            row("expired", "봉인의돌", 1, exp=NOW - 1),
            row("old", "봉인의돌", 1, last=NOW - EP.DEFAULT_MAX_AGE_SEC - 1),
            row("merc", "봉인의돌", 1, category="mercenary"),
            row("noname", None, 1)]
    assert [r["listing_key"] for r in EP.live_listings(rows, NOW, EP.DEFAULT_MAX_AGE_SEC)] == ["ok"]


def test_aggregate_is_exact_match_not_substring():
    rows = [row("a", "봉인의돌", 500, 2), row("b", "봉인의 돌", 300, 3), row("c", "봉인의돌", 400, 1),
            row("d", "봉인의돌", 900), row("e", "봉인의돌(상)", 50)]
    out = EP.aggregate(rows)
    seal = out["봉인의돌"]
    assert (seal["min"], seal["low3"], seal["n"], seal["quantity"]) == (300, 400, 4, 7)
    assert seal["price"] == 300 and seal["stat"] == "min"
    assert out["봉인의돌(상)"]["price"] == 50


def test_aggregate_low3_stat_and_last_seen():
    rows = [row("a", "x", 100, last=NOW - 50), row("b", "x", 200, last=NOW - 5)]
    ent = EP.aggregate(rows, stat="low3")["x"]
    assert ent["price"] == 150 and ent["low3"] == 150 and ent["last_seen_ts"] == NOW - 5


def test_aggregate_with_names_uses_drop_table_spelling_and_emits_every_variant():
    rows = [row("a", f"고귀한 힘의 장신구({THUNDER})", 1000)]
    names = [f"고귀한 힘의 장신구({THUNDER_COMPAT})", f"고귀한 힘의 장신구({THUNDER})", "없는 아이템"]
    out = EP.aggregate(rows, names)
    assert set(out) == set(names[:2])
    assert all(v["price"] == 1000 for v in out.values())


def test_build_output_format_has_no_seller():
    rows = [row("a", "봉인의돌", 300), row("b", "봉인의돌", 100, exp=NOW - 1)]
    out = EP.build(fake_fetcher(rows), names=["봉인의돌"])
    assert out["v"] == 1 and out["rows_total"] == 2 and out["rows_live"] == 1
    assert out["prices"] == {"봉인의돌": {"price": 300, "stat": "min", "min": 300, "low3": 300, "n": 1,
                                         "quantity": 1, "last_seen_ts": NOW - 60}}
    assert "판매자A" not in json.dumps(out, ensure_ascii=False)


def test_drop_table_items_dedupes_in_order(tmp_path):
    p = tmp_path / "drop_table.json"
    p.write_text(json.dumps({"by_monster": {"몬스터A": [{"item": "x", "drop_rate_pct": 1.0}, {"item": "y", "drop_rate_pct": 2.0}],
                                            "몬스터B": [{"item": "x", "drop_rate_pct": 3.0}]}}, ensure_ascii=False), encoding="utf-8")
    assert EP.drop_table_items(p) == ["x", "y"]


def test_main_requires_hub_and_secret(monkeypatch, capsys):
    monkeypatch.delenv(EP.ENV_SECRET, raising=False)
    monkeypatch.delenv(EP.ENV_ADMIN_URL, raising=False)
    assert EP.main(["--hub", "http://hub.invalid"]) == 2
    assert EP.ENV_SECRET in capsys.readouterr().err


def test_main_writes_file(monkeypatch, tmp_path):
    monkeypatch.setenv(EP.ENV_SECRET, "x" * 16)
    monkeypatch.setattr(EP, "http_fetcher", lambda hub, secret: fake_fetcher([row("a", "봉인의돌", 300)]))
    out = tmp_path / "prices.json"
    assert EP.main(["--hub", "http://hub.invalid", "--out", str(out)]) == 0
    assert json.loads(out.read_text(encoding="utf-8"))["prices"]["봉인의돌"]["price"] == 300


@pytest.mark.parametrize("content", [None, "{not json", '{"monsters": {}}', '{"by_monster": {"m": [{"name": "x"}]}}'])
def test_main_bad_drop_table_returns_2(monkeypatch, tmp_path, capsys, content):
    monkeypatch.setenv(EP.ENV_SECRET, "x" * 16)
    p = tmp_path / "drop_table.json"
    if content is not None:
        p.write_text(content, encoding="utf-8")
    assert EP.main(["--hub", "http://hub.invalid", "--items", str(p)]) == 2
    assert "드랍표를 읽지 못했습니다" in capsys.readouterr().err
