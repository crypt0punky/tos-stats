"""Entry point pipeline.

Запускается таймером каждый будний день в 15:35 Нью-Йорка (21:35 Парижа).
CFTC публикует в среду (позиции на понедельник) и пятницу (позиции на среду).
В эти дни ждем отчет с повторами, в остальные - одна тихая проверка: так
подхватываются отчеты, сдвинутые праздниками.

Шаги:
  1. fetch_cot.fetch_with_retry() - тянет свежие данные из CFTC
  2. db.save_reports() - пишем в SQLite
  3. williams.compute_pair_metrics() + dxy_agg.compute_aggregate()
  4. narrate.generate_all() + narrate.generate_tldr() - AI слой
  5. publish.build_snapshot() + write_json() - пишем web/data/current.json
  6. post_discord.post_weekly() - Discord embed
  7. git commit + push (через subprocess)

При любой uncaught exception - alerter.notify_exception() в Telegram.
"""

import asyncio
import logging
import os
import subprocess
import sys
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from . import (
    alerter,
    config,
    db,
    dxy_agg,
    fetch_cot,
    narrate,
    post_discord,
    publish,
    williams,
)


def setup_logging() -> None:
    config.LOG_DIR.mkdir(parents=True, exist_ok=True)
    log_file = config.LOG_DIR / f"weekly-{datetime.now().strftime('%Y%m%d')}.log"

    handlers = [
        logging.StreamHandler(sys.stdout),
        logging.FileHandler(log_file, encoding="utf-8"),
    ]
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        handlers=handlers,
    )


def git_push(repo_root: Path, message: str) -> None:
    """git add -> commit -> push. Falls если что-то не так -- alerter получит."""
    subprocess.check_call(["git", "-C", str(repo_root), "add", "web/data/"], stderr=subprocess.STDOUT)
    # commit может вернуть exit 1 если нет diff -- это OK
    proc = subprocess.run(
        ["git", "-C", str(repo_root), "commit", "-m", message],
        capture_output=True, text=True,
    )
    if proc.returncode != 0:
        if "nothing to commit" in (proc.stdout + proc.stderr).lower():
            logging.warning("Nothing to commit (data identical?)")
            return
        raise RuntimeError(f"git commit failed: {proc.stdout}\n{proc.stderr}")

    subprocess.check_call(["git", "-C", str(repo_root), "push"], stderr=subprocess.STDOUT)


# Поля, которые CFTC отдаёт в терминах длинной валюты.
_NET_FIELDS = ("am_net", "lf_net", "dealer_net", "other_net")
_SIDE_FIELDS = (("am_long", "am_short"), ("lf_long", "lf_short"),
                ("dealer_long", "dealer_short"), ("other_long", "other_short"))


def normalize_history(pair: str, rows: list) -> list:
    """Ряд пары в смысле её собственного ярлыка.

    CFTC котирует иену и канадца как длинную позицию В САМОЙ ВАЛЮТЕ: лонг иены
    это шорт USD/JPY. Для пар из config.INVERT_FOR_DISPLAY знак всех нетто
    переворачивается, а длинная и короткая стороны меняются местами. Остальные
    пары возвращаются как есть.

    Инверсия применяется РОВНО ЗДЕСЬ, один раз, до williams, dxy_agg, narrate и
    publish. Ниже по цепочке инверсий нет и быть не должно.

    Возвращает dict-копии: исходные sqlite3.Row не меняются.
    """
    if pair not in config.INVERT_FOR_DISPLAY:
        return rows
    out = []
    for r in rows:
        d = dict(r)
        for field in _NET_FIELDS:
            d[field] = -d[field]
        for long_field, short_field in _SIDE_FIELDS:
            d[long_field], d[short_field] = d[short_field], d[long_field]
        out.append(d)
    return out


def is_release_day(now: datetime) -> bool:
    """Среда и пятница по Нью-Йорку - дни публикации CFTC."""
    return now.astimezone(ZoneInfo("America/New_York")).weekday() in (2, 4)


async def run_pipeline() -> dict:
    """Главная функция. Возвращает stats dict для финального алерта."""
    log = logging.getLogger("run")

    # 1. Init DB.
    db.init_db()

    # 2. Fetch CFTC.
    since_date = db.get_latest_date()
    log.info("Last seen date in DB: %s", since_date or "(empty)")
    release_day = is_release_day(datetime.now().astimezone())
    try:
        rows = await fetch_cot.fetch_with_retry(
            since_date=since_date,
            max_attempts=config.RETRY_MAX_ATTEMPTS if release_day else 1,
        )
    except fetch_cot.CFTCFetchError as e:
        if release_day:
            raise
        log.warning("Off-day check failed, next try on the next weekday: %s", e)
        rows = []
    if not rows and not release_day:
        log.info("Off-day check: no new report")
        return {"new_rows": 0, "quiet": True}
    if not rows:
        log.warning("No new rows after retry. CFTC delayed or holiday week.")
        # Не падаем -- следующая проверка в ближайший будний день. Алерт WARNING.
        await alerter.notify(
            "CFTC не выложили данные за окно retry. Скорее всего сдвиг из-за праздника, бот проверит снова в ближайший будний день.",
            level="WARNING",
        )
        return {"new_rows": 0}

    new_rows = db.save_reports(rows)
    db.trim_old()
    log.info("Saved %d rows to DB", new_rows)

    # 3. Считаем метрики по каждой паре + DXY.
    # Знак разворачивается здесь и только здесь: дальше по цепочке (williams,
    # dxy_agg, narrate, publish) ряд уже в смысле ярлыка пары.
    history_by_pair = {}
    for pair in config.PAIRS.keys():
        history_by_pair[pair] = normalize_history(
            pair, db.get_history(pair, weeks=200))

    pair_metrics = []
    for pair in config.PAIRS.keys():
        h = history_by_pair[pair]
        if not h:
            log.error("No history for %s after fetch", pair)
            continue
        metrics = williams.compute_pair_metrics(pair, h)
        pair_metrics.append(metrics)

    aggregate = dxy_agg.compute_aggregate(history_by_pair)

    log.info(
        "Computed metrics: pairs=%d, DXY W3y=%d (%s)",
        len(pair_metrics), aggregate.williams_3y, aggregate.tag,
    )

    # 4. AI narrative.
    # Берём report_date из реальных данных (все пары на одну дату):
    points = history_by_pair[next(iter(config.PAIRS))]
    report_date = points[0]["report_date"]
    period = narrate.period_note(
        report_date,
        points[1]["report_date"] if len(points) > 1 else None,
        publish.is_preliminary(report_date),
    )
    narratives = await narrate.generate_all(pair_metrics, history_by_pair, aggregate, period)
    tldr = await narrate.generate_tldr(pair_metrics, aggregate, narratives, period)

    # 5. Build snapshot + write JSON.
    snapshot = publish.build_snapshot(pair_metrics, aggregate, narratives, tldr, report_date)
    publish.attach_history(snapshot, history_by_pair)
    publish.write_json(snapshot)

    # 6. Git push (только если в репо).
    repo_root = config.REPO_ROOT
    if (repo_root / ".git").exists():
        git_push(repo_root, f"data: week {snapshot['week']} {snapshot['year']} snapshot ({report_date})")
        log.info("git push completed")
    else:
        log.warning("No .git in %s, skipping push (dev mode?)", repo_root)

    # 7. Discord.
    site_url = os.environ.get("SITE_URL", "https://crypt0punky.github.io/tos-stats/")
    await post_discord.post_weekly(snapshot, site_url=site_url)

    extreme_count = sum(1 for m in pair_metrics if m.tag == "extreme")
    if aggregate.tag == "extreme":
        extreme_count += 1

    return {
        "week": snapshot["week"],
        "new_rows": new_rows,
        "pairs": len(pair_metrics),
        "extreme_count": extreme_count,
    }


async def main() -> int:
    setup_logging()
    log = logging.getLogger("run")
    log.info("=== tos-stats pipeline start ===")

    try:
        stats = await run_pipeline()
        log.info("=== pipeline OK: %s ===", stats)
        if not stats.get("quiet"):
            await alerter.notify_success(stats)
        return 0
    except Exception as exc:
        log.exception("Pipeline failed")
        await alerter.notify_exception("Pipeline failed", exc)
        return 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
