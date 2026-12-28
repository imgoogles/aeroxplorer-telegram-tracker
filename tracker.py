import argparse
import html
import json
import os
import re
from datetime import date, datetime, timedelta
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path
from urllib.parse import parse_qs, urljoin, urlparse
from zoneinfo import ZoneInfo

import requests
from bs4 import BeautifulSoup

PROFILE_URL = os.getenv(
    "PROFILE_URL",
    "https://aeroxplorer.com/viewprofile.php?id=1376&page=articles",
)
HISTORY_FILE = Path("history.json")
TIMEZONE = ZoneInfo(os.getenv("TIMEZONE", "UTC"))
PREV_MONTH_CUTOFF_DAY = int(os.getenv("PREV_MONTH_CUTOFF_DAY", "16"))
MAX_PAGES = 5
KEEP_SNAPSHOT_DAYS = 14

# Thresholds for flagging an article as a spike ("boom") with 🔥
MIN_SPIKE_DELTA = int(os.getenv("MIN_SPIKE_DELTA", "100"))
MIN_SPIKE_PERCENT = float(os.getenv("MIN_SPIKE_PERCENT", "25"))
MIN_BIG_DELTA = int(os.getenv("MIN_BIG_DELTA", "500"))
MAX_TOP_MOVERS = int(os.getenv("MAX_TOP_MOVERS", "3"))

# Optional earnings estimate (set RATE_PER_1000_USD="0" to hide earnings,
# or USD_TO_CZK="" to show USD only)
RATE_PER_1000_USD = Decimal(os.getenv("RATE_PER_1000_USD", "4.75").strip() or "0")
USD_TO_CZK_RAW = os.getenv("USD_TO_CZK", "22.0649").strip()
USD_TO_CZK = Decimal(USD_TO_CZK_RAW) if USD_TO_CZK_RAW else None

TELEGRAM_MAX_LEN = 4096

MONTH_NAMES_EN = {
    1: "January", 2: "February", 3: "March", 4: "April",
    5: "May", 6: "June", 7: "July", 8: "August",
    9: "September", 10: "October", 11: "November", 12: "December",
}

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
}

VIEWS_RE = re.compile(
    r"(?<![,\d])(\d{1,3}(?:[,\u00a0]\d{3})+|\d+)[ \u00a0]+Views?\b",
    re.IGNORECASE,
)
DATE_RE = re.compile(r"Published\s+on\s+(\d{1,2})/(\d{1,2})/(\d{4})", re.IGNORECASE)


def normalize_url(href: str, base_url: str) -> str:
    full = urljoin(base_url, href.strip())
    parsed = urlparse(full)
    return f"{parsed.scheme}://{parsed.netloc}{parsed.path}"


def extract_views_and_date(container) -> tuple[int, date] | None:
    full_text = container.get_text(" ", strip=True)
    if not (VIEWS_RE.search(full_text) and DATE_RE.search(full_text)):
        return None

    # Strip <a> tags so numbers at the end of a title (e.g. MH370, 2030, 2027)
    # can never merge into the view count.
    clone = BeautifulSoup(str(container), "html.parser")
    for a in clone.find_all("a"):
        a.decompose()
    meta_text = clone.get_text(" ", strip=True)

    vm_all = VIEWS_RE.findall(meta_text)
    dm = DATE_RE.search(meta_text)
    if not (vm_all and dm):
        vm_all = VIEWS_RE.findall(full_text)
        dm = DATE_RE.search(full_text)
        if not (vm_all and dm):
            return None

    views = int(re.sub(r"[^\d]", "", vm_all[-1]))
    month, day, year = int(dm.group(1)), int(dm.group(2)), int(dm.group(3))
    return views, date(year, month, day)


def parse_articles_from_html(page_html: str, page_url: str) -> tuple[list[dict], BeautifulSoup]:
    soup = BeautifulSoup(page_html, "html.parser")
    articles: dict[str, dict] = {}

    for tr in soup.find_all("tr"):
        if tr.find("tr"):
            continue
        parsed = extract_views_and_date(tr)
        if not parsed:
            continue
        link = tr.find("a", href=True)
        if not link:
            continue
        title = link.get_text(" ", strip=True)
        if not title:
            continue
        views, pub_date = parsed
        key = normalize_url(link["href"], page_url)
        articles[key] = {
            "url": key,
            "title": title,
            "views": views,
            "published": pub_date.isoformat(),
        }

    if not articles:
        for link in soup.find_all("a", href=True):
            if "articles/" not in link["href"]:
                continue
            container = link.parent
            for _ in range(4):
                if container is None:
                    break
                parsed = extract_views_and_date(container)
                if parsed:
                    title = link.get_text(" ", strip=True)
                    if not title:
                        break
                    views, pub_date = parsed
                    key = normalize_url(link["href"], page_url)
                    if key not in articles:
                        articles[key] = {
                            "url": key,
                            "title": title,
                            "views": views,
                            "published": pub_date.isoformat(),
                        }
                    break
                container = container.parent

    return list(articles.values()), soup


def find_next_page_url(soup: BeautifulSoup, current_url: str, visited: set[str]) -> str | None:
    target_qs = parse_qs(urlparse(PROFILE_URL).query)
    target_id = target_qs.get("id", [""])[0]

    for a in soup.find_all("a", href=True):
        href = urljoin(current_url, a["href"].strip())
        if href in visited or "viewprofile.php" not in href:
            continue
        parsed = urlparse(href)
        qs = parse_qs(parsed.query)
        if target_id and qs.get("id") != [target_id]:
            continue
        if qs.get("page") != ["articles"]:
            continue

        rel = a.get("rel") or []
        text = a.get_text(" ", strip=True).lower()
        has_next_marker = ("next" in rel) or text in {"next", "next >", ">", "»", "›"}
        has_extra_page_param = any(
            k in qs for k in ("p", "pg", "page_num", "pagenum", "offset", "start")
        )
        if has_next_marker or (has_extra_page_param and text.isdigit()):
            return href
    return None


def fetch_all_articles(start_url: str, needed_months: set[tuple[int, int]]) -> list[dict]:
    session = requests.Session()
    session.headers.update(HEADERS)

    url: str | None = start_url
    visited: set[str] = set()
    collected: dict[str, dict] = {}
    oldest_needed = min(date(y, m, 1) for y, m in needed_months)

    for _ in range(MAX_PAGES):
        if not url or url in visited:
            break
        visited.add(url)

        resp = session.get(url, timeout=25)
        if resp.status_code != 200:
            raise RuntimeError(
                f"HTTP {resp.status_code} while fetching {url}. "
                f"Response snippet: {resp.text[:300]!r}"
            )

        page_articles, soup = parse_articles_from_html(resp.text, url)
        if not collected and not page_articles:
            raise RuntimeError(
                f"No articles found on {url} (HTML changed or bot protection active). "
                f"Response snippet: {resp.text[:300]!r}"
            )

        for a in page_articles:
            collected[a["url"]] = a

        if page_articles:
            min_date_on_page = min(date.fromisoformat(a["published"]) for a in page_articles)
            if min_date_on_page < oldest_needed:
                break

        url = find_next_page_url(soup, url, visited)

    return list(collected.values())


def get_target_months(today: date) -> list[tuple[int, int]]:
    months = [(today.year, today.month)]
    if today.day <= PREV_MONTH_CUTOFF_DAY:
        prev_last_day = today.replace(day=1) - timedelta(days=1)
        months.append((prev_last_day.year, prev_last_day.month))
    return months


def fmt_int(n: int) -> str:
    return f"{n:,}"


def fmt_signed(n: int) -> str:
    return f"+{n:,}" if n > 0 else f"{n:,}"


def fmt_short_date(d: date) -> str:
    return f"{MONTH_NAMES_EN[d.month][:3]} {d.day}"


def r2(val: Decimal) -> Decimal:
    return val.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def fmt_usd(amount: Decimal, signed: bool = False) -> str:
    val = r2(amount)
    if signed:
        sign = "+" if val > 0 else ("-" if val < 0 else "")
        return f"{sign}${abs(val):,.2f}"
    return f"${val:,.2f}"


def fmt_czk(amount: Decimal, signed: bool = False) -> str:
    val = r2(amount)
    formatted = f"{abs(val):,.2f}".replace(",", " ").replace(".", ",")
    if signed:
        sign = "+" if val > 0 else ("-" if val < 0 else "")
        return f"{sign}{formatted} Kč"
    return f"{'-' if val < 0 else ''}{formatted} Kč"


def short_title(title: str, max_len: int = 44) -> str:
    cleaned = re.sub(r"\s+", " ", title).strip()
    if len(cleaned) <= max_len:
        return cleaned
    cut = cleaned[: max_len - 3]
    if " " in cut:
        cut = cut.rsplit(" ", 1)[0]
    cut = cut.rstrip(" ,;:-–—")
    return cut + "..."


def article_link(article: dict, max_len: int = 44) -> str:
    label = html.escape(short_title(article["title"], max_len), quote=False)
    url = html.escape(article["url"], quote=True)
    return f'<a href="{url}">{label}</a>'


def load_history() -> dict:
    if not HISTORY_FILE.exists():
        return {"snapshots": {}}
    return json.loads(HISTORY_FILE.read_text(encoding="utf-8"))


def save_history(history: dict) -> None:
    snapshots = history.get("snapshots", {})
    history["snapshots"] = dict(sorted(snapshots.items())[-KEEP_SNAPSHOT_DAYS:])
    HISTORY_FILE.write_text(
        json.dumps(history, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )


def pick_baseline_snapshot(snapshots: dict, today_iso: str) -> tuple[str | None, dict | None]:
    earlier_dates = sorted(d for d in snapshots.keys() if d < today_iso)
    if not earlier_dates:
        return None, None
    bdate = earlier_dates[-1]
    return bdate, snapshots[bdate]


def build_earnings_line(total_views: int, delta_views: int | None) -> str | None:
    if RATE_PER_1000_USD <= 0:
        return None
    usd_total = Decimal(total_views) / Decimal("1000") * RATE_PER_1000_USD
    if USD_TO_CZK is not None and USD_TO_CZK > 0:
        czk_total = usd_total * USD_TO_CZK
        line = f"Est. earnings: <b>{fmt_usd(usd_total)}</b> / <b>{fmt_czk(czk_total)}</b>"
        if delta_views is not None:
            usd_delta = Decimal(delta_views) / Decimal("1000") * RATE_PER_1000_USD
            czk_delta = usd_delta * USD_TO_CZK
            line += f" ({fmt_usd(usd_delta, signed=True)} / {fmt_czk(czk_delta, signed=True)})"
        return line
    line = f"Est. earnings: <b>{fmt_usd(usd_total)}</b>"
    if delta_views is not None:
        usd_delta = Decimal(delta_views) / Decimal("1000") * RATE_PER_1000_USD
        line += f" ({fmt_usd(usd_delta, signed=True)})"
    return line


def build_month_block(
    year: int,
    month: int,
    all_articles: list[dict],
    baseline: dict | None,
    baseline_date: str | None,
) -> str:
    prefix = f"{year:04d}-{month:02d}-"
    month_articles = [a for a in all_articles if a["published"].startswith(prefix)]
    total_views = sum(a["views"] for a in month_articles)
    label = f"{MONTH_NAMES_EN[month]} {year}"

    lines = [
        f"<b>{label}</b>",
        f"Articles: <b>{len(month_articles)}</b> | Total Views: <b>{fmt_int(total_views)}</b>",
    ]

    if baseline is None:
        earnings = build_earnings_line(total_views, None)
        if earnings:
            lines.append(earnings)
        lines.append("First run — daily change starts tomorrow.")
        top_existing = sorted(month_articles, key=lambda x: x["views"], reverse=True)[:MAX_TOP_MOVERS]
        if top_existing:
            lines.append("")
            lines.append("<b>Top Articles</b>")
            for a in top_existing:
                lines.append(f"• {article_link(a)}: <b>{fmt_int(a['views'])} views</b>")
        return "\n".join(lines)

    delta_total = 0
    new_articles = []
    candidates = []

    for a in month_articles:
        prev = baseline.get(a["url"])
        if prev is None:
            delta_total += a["views"]
            new_articles.append(a)
            continue

        prev_views = int(prev["views"])
        delta = a["views"] - prev_views
        delta_total += delta

        pct = (delta / prev_views) * 100.0 if prev_views > 0 else None
        is_spike = (
            delta >= MIN_SPIKE_DELTA and pct is not None and pct >= MIN_SPIKE_PERCENT
        ) or (delta >= MIN_BIG_DELTA)

        if delta > 0:
            candidates.append({**a, "delta": delta, "pct": pct, "is_spike": is_spike})

    bdate = date.fromisoformat(baseline_date)
    lines.append(f"Since {fmt_short_date(bdate)}: <b>{fmt_signed(delta_total)} views</b>")

    earnings = build_earnings_line(total_views, delta_total)
    if earnings:
        lines.append(earnings)

    if len(month_articles) == 0:
        lines.append("No articles published yet this month.")
        return "\n".join(lines)

    new_articles.sort(key=lambda x: x["views"], reverse=True)
    candidates.sort(
        key=lambda x: (x["is_spike"], x["delta"], x["pct"] or 0.0),
        reverse=True,
    )

    if candidates:
        lines.append("")
        lines.append("🚀 <b>Top Movers</b>")
        for m in candidates[:MAX_TOP_MOVERS]:
            tag = "🔥 " if m["is_spike"] else ""
            pct_str = f" / +{round(m['pct'])}%" if m["pct"] is not None else ""
            lines.append(
                f"• {tag}{article_link(m)}: <b>{fmt_int(m['views'])}</b> "
                f"({fmt_signed(m['delta'])}{pct_str})"
            )
    else:
        lines.append("No growth recorded today.")

    lines.append("")
    if new_articles:
        lines.append("🆕 <b>New Articles</b>")
        for a in new_articles:
            lines.append(f"• {article_link(a)}: <b>{fmt_int(a['views'])} views</b>")
    else:
        lines.append("🆕 New articles: None today.")

    return "\n".join(lines)


def build_messages(today: date, blocks: list[str]) -> list[str]:
    header = f"<b>Morning Views Report • {fmt_short_date(today)}, {today.year}</b>"
    footer = "AeroXplorer Tracker • 06:00 UTC"

    full = "\n\n".join([header] + blocks) + f"\n\n{footer}"
    if len(full) <= TELEGRAM_MAX_LEN:
        return [full]

    messages = [f"{header}\n\n{blocks[0]}"]
    for b in blocks[1:]:
        messages.append(b)
    messages[-1] = f"{messages[-1]}\n\n{footer}"
    return messages


def send_telegram_messages(messages: list[str]) -> None:
    bot_token = os.environ["TELEGRAM_BOT_TOKEN"]
    chat_id = os.environ["TELEGRAM_CHAT_ID"]
    api_url = f"https://api.telegram.org/bot{bot_token}/sendMessage"

    for text in messages:
        resp = requests.post(
            api_url,
            json={
                "chat_id": chat_id,
                "text": text,
                "parse_mode": "HTML",
                "link_preview_options": {"is_disabled": True},
            },
            timeout=20,
        )
        if resp.status_code >= 400:
            raise RuntimeError(f"Telegram API HTTP {resp.status_code}: {resp.text[:500]}")
        data = resp.json()
        if not data.get("ok"):
            raise RuntimeError(f"Telegram API error: {data}")


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="AeroXplorer Telegram views tracker")
    parser.add_argument(
        "--no-save",
        action="store_true",
        help="Send the report without updating history.json",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print the formatted Telegram message without sending or saving",
    )
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    today = datetime.now(TIMEZONE).date()
    today_iso = today.isoformat()

    target_months = get_target_months(today)
    articles = fetch_all_articles(PROFILE_URL, set(target_months))

    history = load_history()
    snapshots = history.setdefault("snapshots", {})
    baseline_date, baseline = pick_baseline_snapshot(snapshots, today_iso)

    blocks = [
        build_month_block(year, month, articles, baseline, baseline_date)
        for year, month in target_months
    ]
    messages = build_messages(today, blocks)

    if args.dry_run:
        for i, msg in enumerate(messages, start=1):
            print(f"--- MESSAGE {i}/{len(messages)} ({len(msg)} chars) ---")
            print(msg)
        print(f"DRY RUN: {len(articles)} articles parsed, nothing sent or saved.")
        return

    send_telegram_messages(messages)

    if args.no_save:
        print(f"OK (no-save): sent Telegram report ({len(blocks)} month(s)).")
        return

    snapshots[today_iso] = {
        a["url"]: {
            "title": a["title"],
            "views": a["views"],
            "published": a["published"],
        }
        for a in articles
    }
    save_history(history)
    print(
        f"OK: sent Telegram report ({len(blocks)} month(s)), "
        f"saved {len(articles)} articles for {today_iso}."
    )


if __name__ == "__main__":
    main()
