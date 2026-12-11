"""육의전 시세 → 가격 JSON 내보내기 — 사냥터 수익예측기의 '가격 가져오기' 형식 (2026-12-12).

    set YUKTRACKER_HUB_SECRET=<관리 시크릿>
    python tools\\export_prices.py --hub http://<pi-lan-ip>:8800 --items drop_table.json --out prices.json
    python tools\\export_prices.py --hub http://<pi-lan-ip>:8800 --out prices.json      # 관측된 모든 아이템

허브의 조회 라우트는 **관리 시크릿 + 직접 접속 전용**이다(HUB-PROTOCOL §0) — 공개 Funnel 주소(`YUKTRACKER_HUB_URL`)로는
403 `not_public` 이 난다. 허브 주소는 `--hub` 또는 환경변수 `YUKTRACKER_HUB_ADMIN_URL`, 시크릿은 환경변수
`YUKTRACKER_HUB_SECRET` 으로만 받는다(인자·파일로 받지 않는다 — 셸 기록·레포에 남지 않게).

동작: `GET /api/market/listings`(§3-3) 를 커서로 끝까지 읽어 살아 있는 매물만 남긴다 —
`expires_by_ts > server_time`(소멸 상한, §4) AND `last_seen_ts ≥ server_time − max_age_sec`(search 기본과 같은 72h 안전망).
search(§3-2)는 이름 **부분 일치**라 `봉인의돌` 에 `봉인의돌(상)` 이 섞이므로 쓰지 않고, 이름을 여기서 **완전 일치**로 모은다.
이름 키 = 허브 정규화(§2: 공백 제거 + casefold) 앞에 NFKC 를 더한 것 — 드랍표에는 雷 이 호환 문자(U+F949)와
기본 문자(U+96F7) 두 가지로 섞여 있다.

출력(`--items` 를 주면 그 드랍표의 아이템 이름 원문을 키로, 아니면 관측된 이름 그대로):

    {"v":1, "generated_ts":…, "source":"yuktracker-hub", "stat":"min", "max_age_sec":259200.0,
     "prices": {"봉인의돌": {"price":45000000, "stat":"min", "min":45000000, "low3":46000000,
                             "n":5, "quantity":37, "last_seen_ts":…}}}

`price` = `--stat` 로 고른 값(기본 `min` = 최저 단가, `low3` = 최저 3건 평균). 판매자명은 출력에 넣지 않는다.
종료 코드: 0 정상 / 1 허브 응답 오류 / 2 설정 누락(주소·시크릿)·드랍표를 못 읽음
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Callable, Iterable

ENV_ADMIN_URL = "YUKTRACKER_HUB_ADMIN_URL"
ENV_SECRET = "YUKTRACKER_HUB_SECRET"
DEFAULT_MAX_AGE_SEC = 259200.0   # 허브 search_max_age_sec 기본(72h)과 같게
PAGE_LIMIT = 2000                # listings_limit_max
MAX_PAGES = 10000                # 커서가 멈추지 않는 허브 버그에 대한 안전망


def name_key(name) -> str:
    """NFKC + 허브 정규화(공백 전부 제거 + casefold)."""
    return "".join(unicodedata.normalize("NFKC", str(name or "")).split()).casefold()


def fetch_all(fetch_page: Callable[[float, str], dict]) -> tuple[list[dict], float]:
    """복합 keyset 커서(§3-3)로 전 행을 읽는다. 반환 (행 목록, 첫 페이지의 server_time)."""
    since_ts, since_key, rows, server_time = 0.0, "", [], None
    for _ in range(MAX_PAGES):
        page = fetch_page(since_ts, since_key)
        if server_time is None:
            server_time = float(page["server_time"])
        batch = page.get("listings") or []
        rows.extend(batch)
        nxt = (float(page["next_since_ts"]), str(page["next_since_key"]))
        if not batch or nxt == (since_ts, since_key):
            break
        since_ts, since_key = nxt
    else:
        raise RuntimeError(f"listings 커서가 {MAX_PAGES} 페이지 안에 끝나지 않았다")
    return rows, (server_time if server_time is not None else time.time())


def live_listings(rows: Iterable[dict], server_time: float, max_age_sec: float) -> list[dict]:
    """search 기본 필터와 같은 '살아 있는 매물' — 소멸 상한 전 AND 관측 나이 안전망 안. 아이템 탭만, 이름 있는 것만."""
    floor = server_time - max_age_sec
    out = []
    for r in rows:
        if r.get("category", "item") != "item" or not r.get("item_name"):
            continue
        exp = r.get("expires_by_ts")
        if exp is not None and float(exp) <= server_time:
            continue
        if float(r.get("last_seen_ts") or 0) < floor:
            continue
        out.append(r)
    return out


def aggregate(rows: Iterable[dict], names: Iterable[str] | None = None, stat: str = "min") -> dict[str, dict]:
    """이름(완전 일치, `name_key`)별 단가 집계. `names` 가 있으면 그 원문을 키로 하고 매물이 있는 것만 낸다."""
    groups: dict[str, list[dict]] = {}
    shown: dict[str, str] = {}
    for r in rows:
        k = name_key(r["item_name"])
        groups.setdefault(k, []).append(r)
        shown.setdefault(k, r["item_name"])
    # 키 하나에 원문 이름이 여럿일 수 있다(雷 두 코드포인트) — 수익예측기는 원문으로 찾으므로 전부 낸다
    targets: dict[str, list[str]] = {}
    for k, n in ((k, shown[k]) for k in groups) if names is None else ((name_key(n), n) for n in names):
        if n not in targets.setdefault(k, []):
            targets[k].append(n)
    out: dict[str, dict] = {}
    for k, labels in targets.items():
        g = groups.get(k)
        if not g:
            continue
        ps = sorted(int(r["price"]) for r in g)
        low3 = round(sum(ps[:3]) / len(ps[:3]))
        ent = {"price": ps[0] if stat == "min" else low3, "stat": stat, "min": ps[0], "low3": low3,
               "n": len(g), "quantity": sum(int(r.get("quantity") or 0) for r in g),
               "last_seen_ts": max(float(r["last_seen_ts"]) for r in g)}
        for label in labels:
            out[label] = dict(ent)
    return out


def drop_table_items(path: Path) -> list[str]:
    """수익예측기 드랍표(`by_monster` → `[{item, drop_rate_pct}]`)의 아이템 이름(등장 순, 중복 제거)."""
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    seen: dict[str, None] = {}
    for drops in data["by_monster"].values():
        for d in drops:
            seen.setdefault(d["item"], None)
    return list(seen)


def http_fetcher(hub: str, secret: str, timeout: float = 30.0) -> Callable[[float, str], dict]:
    base = hub.rstrip("/") + "/api/market/listings"

    def fetch(since_ts: float, since_key: str) -> dict:
        q = urllib.parse.urlencode({"since_ts": repr(since_ts), "since_key": since_key, "limit": PAGE_LIMIT})
        req = urllib.request.Request(f"{base}?{q}", headers={"Authorization": f"Bearer {secret}"})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))
    return fetch


def build(fetch_page, names=None, stat="min", max_age_sec=DEFAULT_MAX_AGE_SEC) -> dict:
    rows, server_time = fetch_all(fetch_page)
    live = live_listings(rows, server_time, max_age_sec)
    return {"v": 1, "generated_ts": server_time, "source": "yuktracker-hub", "stat": stat,
            "max_age_sec": max_age_sec, "rows_total": len(rows), "rows_live": len(live),
            "prices": aggregate(live, names, stat)}


def main(argv=None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    ap = argparse.ArgumentParser(description="육의전 시세 → 사냥터 수익예측기 가격 JSON")
    ap.add_argument("--hub", default=os.environ.get(ENV_ADMIN_URL, ""), help=f"허브 관리 주소(직접 접속). 기본: 환경변수 {ENV_ADMIN_URL}")
    ap.add_argument("--items", type=Path, help="드랍표 drop_table.json — 주면 그 아이템만, 그 이름 원문으로")
    ap.add_argument("--stat", choices=("min", "low3"), default="min", help="price 에 넣을 값 (기본 min)")
    ap.add_argument("--max-age-sec", type=float, default=DEFAULT_MAX_AGE_SEC)
    ap.add_argument("--out", type=Path, help="출력 파일(없으면 stdout)")
    a = ap.parse_args(argv)

    secret = os.environ.get(ENV_SECRET, "")
    if not a.hub or not secret:
        print(f"허브 주소(--hub 또는 %{ENV_ADMIN_URL}%)와 %{ENV_SECRET}% 가 필요합니다.", file=sys.stderr)
        return 2
    try:
        names = drop_table_items(a.items) if a.items else None
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as e:
        print(f"드랍표를 읽지 못했습니다({a.items}): {type(e).__name__} {e}", file=sys.stderr)
        return 2
    try:
        out = build(http_fetcher(a.hub, secret), names, a.stat, a.max_age_sec)
    except urllib.error.HTTPError as e:
        hint = " — 공개 주소가 아니라 직접 접속 주소를 쓰세요" if e.code == 403 else ""
        print(f"허브 응답 {e.code}{hint}", file=sys.stderr)
        return 1
    except (urllib.error.URLError, OSError, ValueError, KeyError, RuntimeError) as e:
        print(f"허브 조회 실패: {e}", file=sys.stderr)
        return 1

    text = json.dumps(out, ensure_ascii=False, indent=1)
    if a.out:
        a.out.write_text(text, encoding="utf-8")
    else:
        print(text)
    scope = f"드랍표 {len(names)}종 중" if names is not None else "관측 아이템"
    print(f"매물 {out['rows_total']}건 → 살아 있는 {out['rows_live']}건 → {scope} 가격 {len(out['prices'])}종", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
