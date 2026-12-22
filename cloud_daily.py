"""Cloud runner for the daily Japan ranking update and HTML email."""

from __future__ import annotations

import argparse
import base64
import csv
import html
import io
import json
import mimetypes
import os
import re
import shutil
import smtplib
import subprocess
import sys
import time
from collections import Counter
from datetime import datetime
from email.message import EmailMessage
from pathlib import Path
from urllib.request import Request, urlopen
from urllib.parse import urlsplit, urlunsplit, parse_qsl, urlencode

from PIL import Image
from data_store import atomic_text, file_lock, today_kst, validate_ranking


ROOT = Path(__file__).resolve().parent
COLLECTION_STATUS_PATH = ROOT / "collection_status.json"


def prepare_email_image(url: str, data: bytes, mime: str) -> tuple[bytes, str]:
    """Crop Hotel Lovers homepage composites down to their wearing-eye panel."""
    if not url.endswith("#home-eye"):
        return data, mime
    with Image.open(io.BytesIO(data)) as image:
        # Homepage ranking artwork is model/product above and wearing eye below.
        split_y = round(image.height * 350 / 556)
        eye = image.crop((0, split_y, image.width, image.height)).convert("RGB")
        output = io.BytesIO()
        eye.save(output, format="JPEG", quality=92, optimize=True)
    return output.getvalue(), "image/jpeg"
SOURCES = (
    {
        "name": "Morecon",
        "today": "today.csv",
        "yesterday": "yesterday.csv",
        "archive": "ranking_*.csv",
        "archive_regex": r"ranking_\d{4}-\d{2}-\d{2}\.csv",
        "script": "app.py",
        "host": "https://morecon.jp",
        "tags": "manual_tags.csv",
    },
    {
        "name": "Queen Eyes",
        "today": "queen_eyes_today.csv",
        "yesterday": "queen_eyes_yesterday.csv",
        "archive": "ranking_queen_eyes_*.csv",
        "archive_regex": r"ranking_queen_eyes_\d{4}-\d{2}-\d{2}\.csv",
        "script": "app_queen_eyes.py",
        "host": "https://www.queen-eyes.com",
        "tags": "queen_eyes_manual_tags.csv",
    },
    {
        "name": "Hotel Lovers",
        "today": "hotel_lovers_today.csv",
        "yesterday": "hotel_lovers_yesterday.csv",
        "archive": "ranking_hotel_lovers_*.csv",
        "archive_regex": r"ranking_hotel_lovers_\d{4}-\d{2}-\d{2}\.csv",
        "script": "app_hotel_lovers.py",
        "host": "https://hotellovers.jp",
        "tags": "hotel_lovers_manual_tags.csv",
    },
    {
        "name": "Donki",
        "today": sorted(ROOT.glob("donki_????-??.csv"))[-1].name if list(ROOT.glob("donki_????-??.csv")) else "donki_2026-08.csv",
        "yesterday": sorted(ROOT.glob("donki_????-??.csv"))[-2].name if len(list(ROOT.glob("donki_????-??.csv"))) >= 2 else "donki_2026-07.csv",
        "archive": "donki_*.csv",
        "archive_regex": r"donki_\d{4}-\d{2}\.csv",
        "script": "",
        "host": "",
        "tags": "donki_offline_manual_tags.csv",
        "period": "월간",
    },
)
DONKI_EMAIL_MEDIA = {
    "donki://secret-candy-no3-brown": {"image_url": "https://fatp275ehc.user-space.cdn.idcfcloud.net/images/pc/thm/secretcandymagic_1day_2g/so-003/t_sc1d_26se_n03_01.webp", "eye_image_url": "https://fatp275ehc.user-space.cdn.idcfcloud.net/images/pc/thm/secretcandymagic_1day_2g/so-003/t_sc1d_25_n03_05.webp", "product_url": "https://www.candymagic.jp/product/so-003/"},
    "donki://honey-kiss-candy-choco-gray": {"image_url": "https://static.growthpalette.com/img/post/aa6ac558-76a4-49fe-9b68-bde45e454ec0/1573504e7091889af097a8cbf923715e.jpg", "eye_image_url": "https://static.growthpalette.com/hotellovers-app/images/7174dee0-373b-4920-9795-22341ab81fc5.jpg", "product_url": "https://hotellovers.jp/item/14cf89e5-662d-436c-860f-1420125350b6?color=chcdg"},
    "donki://secret-candy-vanilla-brown": {"image_url": "https://fatp275ehc.user-space.cdn.idcfcloud.net/images/pc/thm/secretcandymagic_1day_2g/so-025/t_sc1d_26se_vb_01.webp", "eye_image_url": "https://fatp275ehc.user-space.cdn.idcfcloud.net/images/pc/thm/secretcandymagic_1day_2g/so-025/t_sc1d_25_vb_05.webp", "product_url": "https://www.candymagic.jp/product/so-025/"},
    "donki://larme-moon-filter": {"image_url": "", "eye_image_url": "", "product_url": ""},
}
HISTORY_FIELDS = ["date", "country", "source", "rank", "product", "href", "color", "color_other", "mood", "mood_other", "edge", "edge_other"]


def tag_lookup_url(value, host):
    url = full_url(value, host)
    parts = urlsplit(url)
    if parts.hostname == "hotellovers.jp":
        query = [(key, val) for key, val in parse_qsl(parts.query, keep_blank_values=True) if key != "clid"]
        return urlunsplit(parts._replace(query=urlencode(query)))
    return url


def sync_trend_history(backfill_saved_tags: bool = False) -> int:
    with file_lock(ROOT / ".history.lock"):
        return _sync_trend_history(backfill_saved_tags)


def _sync_trend_history(backfill_saved_tags: bool = False) -> int:
    """Recover archived rankings without inventing historical design tags."""
    history_path = ROOT / "trend_history.csv"
    existing = read_rows(history_path) if history_path.exists() else []
    hosts = {source["name"]: source["host"] for source in SOURCES}
    records = {(r["date"], r["source"], full_url(r["href"], hosts.get(r["source"], ""))): dict(r) for r in existing}
    today = today_kst()
    added = 0
    for source in SOURCES:
        if source.get("period") == "월간":
            continue
        tags_path = ROOT / source["tags"]
        tags = {tag_lookup_url(r.get("href", ""), source["host"]): r for r in read_rows(tags_path)} if tags_path.exists() else {}
        for path in sorted(ROOT.glob(source["archive"])):
            if not re.fullmatch(source["archive_regex"], path.name):
                continue
            date = re.search(r"\d{4}-\d{2}-\d{2}", path.stem).group(0)
            archive_rows = read_rows(path)
            try:
                validate_ranking(archive_rows)
            except (ValueError, KeyError) as error:
                print(f"손상된 순위 저장본 제외: {path.name}: {error}", file=sys.stderr)
                continue
            archive_keys = {(date, source["name"], full_url(row.get("href", ""), source["host"])) for row in archive_rows}
            obsolete = [key for key in records if key[:2] == (date, source["name"]) and key not in archive_keys]
            for key in obsolete:
                del records[key]
            for row in archive_rows:
                href = full_url(row.get("href", ""), source["host"])
                key = (date, source["name"], href)
                if key in records:
                    records[key]["rank"] = row["rank"]
                    if source["name"] == "Hotel Lovers":
                        tag = tags.get(tag_lookup_url(href, source["host"]), {})
                        for field in ("color", "mood", "edge"):
                            if not records[key].get(field, "").strip() and tag.get(field):
                                records[key][field] = display_tag(tag, field)
                                records[key][field + "_other"] = tag.get(field + "_other", "")
                    continue
                record = dict.fromkeys(HISTORY_FIELDS, "")
                record.update(date=date, country="일본", source=source["name"], rank=row["rank"], product=row.get("product", ""), href=href)
                if date == today or source["name"] == "Hotel Lovers":
                    tag = tags.get(tag_lookup_url(href, source["host"]), {})
                    for field in ("color", "mood", "edge"):
                        record[field] = display_tag(tag, field) if tag.get(field) else ""
                        record[field + "_other"] = tag.get(field + "_other", "")
                records[key] = record
                added += 1
    filled = 0
    if backfill_saved_tags:
        for source in SOURCES:
            tags_path = ROOT / source["tags"]
            tags = {full_url(r.get("href", ""), source["host"]): r for r in read_rows(tags_path)} if tags_path.exists() else {}
            for record in records.values():
                if record["source"] != source["name"]:
                    continue
                tag = tags.get(full_url(record.get("href", ""), source["host"]), {})
                for field in ("color", "mood", "edge"):
                    if record.get(field, "").strip() in ("", "미입력", "입력값 없음") and tag.get(field, "").strip():
                        record[field] = display_tag(tag, field)
                        record[field + "_other"] = tag.get(field + "_other", "")
                        filled += 1
        print(f"기존 저장 태그 복구: {filled}개 항목 (현재 저장값 기준)")
    output = io.StringIO(newline="")
    writer = csv.DictWriter(output, fieldnames=HISTORY_FIELDS, extrasaction="ignore", lineterminator="\n")
    writer.writeheader()
    writer.writerows(sorted(records.values(), key=lambda r: (r["date"], r["source"], int(r["rank"]))))
    atomic_text(history_path, output.getvalue(), encoding="utf-8-sig")
    print(f"누적 기록 복구: {added}건 추가, 총 {len(records)}건")
    return added


def read_rows(path: Path) -> list[dict[str, str]]:
    with path.open(encoding="utf-8-sig", newline="") as file:
        return list(csv.DictReader(file))


def full_url(value: str, host: str) -> str:
    value = (value or "").strip()
    return value if value.startswith("http") else f"{host}{value}"


def display_tag(tag: dict[str, str], field: str) -> str:
    value = (tag.get(field) or "").strip()
    if value == "기타":
        return (tag.get(f"{field}_other") or "기타").strip()
    return value or "미입력"


def analyze_source(source: dict[str, str]) -> tuple[list[dict[str, str]], dict[str, Counter]]:
    today_rows = read_rows(ROOT / source["today"])
    yesterday_path = ROOT / source["yesterday"]
    yesterday_rows = read_rows(yesterday_path) if yesterday_path.exists() else []
    old_ranks = {
        full_url(row.get("href", ""), source["host"]): int(row["rank"])
        for row in yesterday_rows
    }
    tag_path = ROOT / source["tags"]
    tag_rows = read_rows(tag_path) if tag_path.exists() else []
    tags = {tag_lookup_url(row.get("href", ""), source["host"]): row for row in tag_rows}
    media = dict(DONKI_EMAIL_MEDIA)
    details = ROOT / "donki_product_details.json"
    if source["name"] == "Donki" and details.exists():
        media.update(json.loads(details.read_text(encoding="utf-8")))
    counts = {field: Counter() for field in ("color", "mood", "edge")}
    analyzed = []
    for row in today_rows:
        item = dict(row)
        href = full_url(row.get("href", ""), source["host"])
        rank = int(row["rank"])
        old_rank = old_ranks.get(href)
        if old_rank is None:
            status, move = "신규", f"{rank}위 신규"
        elif rank < old_rank:
            status, move = "상승", f"{old_rank}위 → {rank}위"
        elif rank > old_rank:
            status, move = "하락", f"{old_rank}위 → {rank}위"
        else:
            status, move = "유지", f"{rank}위 유지"
        item.update(href=href, status=status, move=move)
        if source["name"] == "Donki":
            verified = media.get(href, {})
            for field in ("image_url", "eye_image_url", "product_url"):
                if verified.get(field):
                    item[field] = verified[field]
            item["href"] = verified.get("product_url") or href
        tag = tags.get(tag_lookup_url(href, source["host"]), {})
        for field in counts:
            item[field] = display_tag(tag, field)
            if item[field] != "미입력":
                counts[field][item[field]] += 1
        analyzed.append(item)
    return analyzed, counts


def status_style(status: str) -> str:
    return {
        "신규": "background:#fff0d9;color:#9a5b00;border-color:#f0c985",
        "상승": "background:#eaf7ed;color:#16703a;border-color:#b9dfc5",
        "하락": "background:#fff0f0;color:#b43c3c;border-color:#f0b6b6",
    }.get(status, "background:#f4f6f9;color:#4b5563;border-color:#d8dee8")


def chips(counter: Counter) -> str:
    if not counter:
        return '<span style="color:#8b929e">입력값 없음</span>'
    return "".join(
        '<span style="display:inline-block;padding:5px 9px;margin:3px;border-radius:999px;'
        'background:#fff3f7;border:1px solid #f1ccd8;color:#74495a;font-size:12px;font-weight:700">'
        f'{html.escape(name)} {count}개</span>'
        for name, count in counter.most_common()
    )


def restore_yesterday(source: dict[str, str]) -> None:
    today = today_kst()
    candidates = []
    for path in ROOT.glob(source["archive"]):
        if re.fullmatch(source["archive_regex"], path.name) and today not in path.stem:
            candidates.append(path)
    candidates.sort(key=lambda item: item.name, reverse=True)
    if candidates:
        shutil.copy2(candidates[0], ROOT / source["yesterday"])
    elif (ROOT / source["today"]).exists():
        shutil.copy2(ROOT / source["today"], ROOT / source["yesterday"])


def collect(sources=None, reuse_verified=False) -> list[dict[str, str]]:
    with file_lock(ROOT / ".collection.lock", timeout=1200):
        return _collect(sources, reuse_verified)


def _collect(sources=None, reuse_verified=False) -> list[dict[str, str]]:
    """Collect each shop independently so one failure does not discard the rest."""
    environment = os.environ.copy()
    environment["LENS_HEADLESS"] = "1"
    results: list[dict[str, str]] = []
    for source in SOURCES if sources is None else sources:
        if not source["script"]:
            continue
        if reuse_verified and source_is_current(source):
            results.append({"source": source["name"], "status": "success", "date": today_kst(),
                            "detail": "공유된 당일 TOP 6와 누적 저장 일치 검증"})
            print(f"공유 기록 검증 성공: {source['name']}", flush=True)
            continue
        for attempt in range(1, 4):
            try:
                restore_yesterday(source)
                subprocess.run(
                    [sys.executable, source["script"]], cwd=ROOT, env=environment,
                    check=True, timeout=300,
                    creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
                    stdin=subprocess.DEVNULL, stdout=sys.stdout, stderr=sys.stderr,
                )
                date = today_kst()
                archive = ROOT / source["archive"].replace("*", date)
                rows = read_rows(archive)
                validate_ranking(rows)
                # The dated archive is authoritative if today's file write was interrupted.
                atomic_text(ROOT / source["today"], archive.read_text(encoding="utf-8-sig"), "utf-8-sig")
                sync_trend_history()
                if not source_is_current(source):
                    raise RuntimeError("당일 순위와 누적 기록이 일치하지 않습니다")
                results.append({"source": source["name"], "status": "success", "date": date,
                                "detail": f"6개 수집 및 누적 저장 검증 · 시도 {attempt}회"})
                print(f"수집 및 누적 저장 성공: {source['name']}", flush=True)
                break
            except Exception as error:
                detail = f"{type(error).__name__}: {error}"
                print(f"수집 실패 {attempt}/3: {source['name']} ({detail})", file=sys.stderr, flush=True)
                if attempt < 3:
                    time.sleep(5)
                else:
                    results.append({"source": source["name"], "status": "failed",
                                    "date": today_kst(), "detail": detail})

    if sources is not None and COLLECTION_STATUS_PATH.exists():
        previous = json.loads(COLLECTION_STATUS_PATH.read_text(encoding="utf-8"))
        names = {result["source"] for result in results}
        previous_results = [result for result in previous.get("results", []) if result["source"] not in names]
    else:
        previous_results = []
    atomic_text(COLLECTION_STATUS_PATH,
        json.dumps(
            {"updated_at": datetime.now().isoformat(timespec="seconds"), "results": previous_results + results},
            ensure_ascii=False,
            indent=2,
        ),
    )
    return results


def source_is_current(source):
    date = today_kst()
    archive = ROOT / source["archive"].replace("*", date)
    try:
        archived = read_rows(archive)
        validate_ranking(archived)
        current = read_rows(ROOT / source["today"])
        validate_ranking(current)
        history = [row for row in read_rows(ROOT / "trend_history.csv")
                   if row["source"] == source["name"] and row["date"] == date]
        validate_ranking(history)
        def identity(rows):
            return {(int(row["rank"]), full_url(row["href"], source["host"])) for row in rows}
        return identity(archived) == identity(current) == identity(history)
    except (OSError, ValueError, KeyError):
        return False


def collection_notice() -> str:
    failed = [source for source in SOURCES if source["script"] and not source_is_current(source)]
    persistence_failed = os.environ.get("LENS_PERSISTENCE_STATUS") == "failure"
    if not failed and not persistence_failed:
        return ""
    names = ", ".join(html.escape(row["name"]) for row in failed)
    message = f'{names}의 오늘 순위·누적 저장이 확인되지 않았습니다. 아래는 마지막 저장 순위입니다.' if failed else ""
    if persistence_failed:
        message += " GitHub 영구 저장 실패 · 대시보드 동기화 미완료. 실행 기록의 백업 자료를 확인해 주세요."
    return (
        '<div style="margin:16px 0;padding:14px;background:#fff3cd;border:1px solid #ffe69c;'
        'border-radius:10px;color:#664d03"><b>수집 주의:</b> '
        f'{message}</div>'
    )


def report_image_bytes(url):
    if url.startswith("data:image/"):
        header, payload = url.split(",", 1)
        return base64.b64decode(payload), header[5:].split(";")[0]
    if url.startswith("donki_assets/"):
        path = (ROOT / url).resolve()
        if not path.is_relative_to((ROOT / "donki_assets").resolve()):
            raise ValueError("Invalid image path")
        return path.read_bytes(), mimetypes.guess_type(path.name)[0] or "image/png"
    req = Request(url.split("#", 1)[0], headers={"User-Agent": "Mozilla/5.0"})
    with urlopen(req, timeout=20) as response:
        return response.read(), response.headers.get_content_type()


def build_report(cid_images: bool = False) -> tuple[str, list[tuple[str, bytes, str]]]:
    image_parts: list[tuple[str, bytes, str]] = []
    sections = []
    for source in SOURCES:
        if source["name"] == "Donki":
            months = sorted(ROOT.glob("donki_????-??.csv"))
            if months:
                source = dict(source, today=months[-1].name,
                              yesterday=months[-2].name if len(months) > 1 else "")
        analyzed, counts = analyze_source(source)
        if source["script"]:
            archives = sorted(path for path in ROOT.glob(source["archive"])
                              if re.fullmatch(source["archive_regex"], path.name))
            saved_date = re.search(r"\d{4}-\d{2}-\d{2}", archives[-1].name).group(0) if archives else "날짜 확인 불가"
            freshness = f"{saved_date} 저장 · 오늘 수집 및 누적 저장 확인" if source_is_current(source) else f"{saved_date} 마지막 저장 · 오늘 기록 누락"
        else:
            freshness = f"{Path(source['today']).stem.removeprefix('donki_')} 월간 자료"
        status_counts = Counter(row["status"] for row in analyzed)
        main_color = counts["color"].most_common(1)[0][0] if counts["color"] else "입력값 없음"
        main_mood = counts["mood"].most_common(1)[0][0] if counts["mood"] else "입력값 없음"
        main_edge = counts["edge"].most_common(1)[0][0] if counts["edge"] else "입력값 없음"
        ranking_label = f"TOP {len(analyzed)}"
        trend_lines = [
            f'{ranking_label}에서는 <b>{html.escape(main_color)}</b> 컬러가 가장 눈에 띕니다.',
            f'디자인은 <b>{html.escape(main_mood)}</b> 무드와 <b>{html.escape(main_edge)}</b> 엣지가 중심 흐름입니다.',
        ]
        if status_counts["상승"]:
            trend_lines.append("상승 제품의 디자인 조합은 다음 상품 기획의 참고 포인트로 볼 수 있습니다.")
        if status_counts["하락"]:
            trend_lines.append("하락 제품과 함께 보면 상위권 내 선호 강도 변화를 비교하기 좋습니다.")
        if status_counts["신규"]:
            trend_lines.append("신규 진입 제품은 오늘 가장 먼저 확인할 변화 포인트입니다.")
        summary_cells = "".join(
            f'<td style="padding:12px;text-align:center;border:1px solid #edf0f4">'
            f'<span style="font-size:12px;color:#667085">{label}</span><br>'
            f'<b style="font-size:22px">{status_counts[label]}</b></td>'
            for label in ("신규", "상승", "하락", "유지")
        )
        changes = "".join(
            '<tr>'
            f'<td style="padding:9px;border-bottom:1px solid #edf0f4"><span style="padding:4px 8px;'
            f'border:1px solid;border-radius:999px;font-size:12px;font-weight:800;{status_style(row["status"])}">'
            f'{row["status"]}</span></td>'
            f'<td style="padding:9px;border-bottom:1px solid #edf0f4;font-weight:800">{row["move"]}</td>'
            f'<td style="padding:9px;border-bottom:1px solid #edf0f4"><a href="{html.escape(row["href"])}" '
            f'style="color:#315ba7;text-decoration:none">{html.escape(row.get("product", ""))}</a></td></tr>'
            for row in analyzed
        )
        cards = []
        for row in analyzed:
            href = row["href"]
            pictures = []
            for kind, label in (("image_url", "제품 이미지"), ("eye_image_url", "착용 눈 이미지")):
                url = row.get(kind, "")
                src = url
                if url and (cid_images or url.startswith("donki_assets/")):
                    try:
                        data, mime = report_image_bytes(url)
                        data, mime = prepare_email_image(url, data, mime)
                        if cid_images:
                            cid = f"{source['name'].replace(' ', '').lower()}-{row['rank']}-{kind}"
                            image_parts.append((cid, data, mime))
                            src = f"cid:{cid}"
                        else:
                            src = f"data:{mime};base64," + base64.b64encode(data).decode("ascii")
                    except Exception as error:
                        print(f"이미지 다운로드 경고: {url} ({error})", file=sys.stderr)
                if src:
                    pictures.append(
                        f'<img src="{html.escape(src)}" alt="{label}" '
                        'style="width:180px;height:180px;object-fit:cover;border-radius:10px;">'
                    )
            cards.append(
                '<td style="width:33%;padding:12px;vertical-align:top">'
                f'<div style="font-size:24px;font-weight:800;color:#e27f9d">#{html.escape(row["rank"])}</div>'
                f'<div style="margin:5px 0;font-size:12px;font-weight:800">{row["status"]} · {row["move"]}</div>'
                f'<div style="display:flex;gap:8px;flex-wrap:wrap;margin:8px 0">{"".join(pictures)}</div>'
                f'<a href="{html.escape(href)}" style="color:#263044;font-weight:700;text-decoration:none">'
                f'{html.escape(row.get("product", ""))}</a>'
                f'<div style="margin-top:8px;color:#667085;font-size:12px;line-height:1.6">'
                f'컬러: <b>{html.escape(row["color"])}</b><br>무드: <b>{html.escape(row["mood"])}</b><br>'
                f'엣지: <b>{html.escape(row["edge"])}</b></div></td>'
            )
        rows_html = "".join(
            f'<tr>{"".join(cards[index:index + 3])}</tr>' for index in range(0, len(cards), 3)
        )
        sections.append(
            f'<h2 style="color:#d8688c;margin-top:32px">{source["name"]} 1day {ranking_label}</h2>'
            f'<p>{html.escape(freshness)}</p>'
            f'<table role="presentation" style="width:100%;border-collapse:collapse;margin-bottom:16px"><tr>{summary_cells}</tr></table>'
            '<h3 style="color:#263044">디자인 트렌드</h3>'
            f'<div style="padding:14px;background:#fff8fa;border:1px solid #f1d7df;border-radius:10px">'
            f'<ul style="margin:0 0 12px 18px;padding:0;line-height:1.7">{"".join(f"<li>{line}</li>" for line in trend_lines)}</ul>'
            f'<b>컬러</b> {chips(counts["color"])}<br><b>무드</b> {chips(counts["mood"])}<br>'
            f'<b>엣지</b> {chips(counts["edge"])}</div>'
            '<h3 style="color:#263044">순위 변화</h3>'
            f'<table role="presentation" style="width:100%;border-collapse:collapse;margin-bottom:18px">{changes}</table>'
            f'<h3 style="color:#263044">현재 {ranking_label} 제품</h3>'
            f'<table role="presentation" style="width:100%;border-collapse:collapse">{rows_html}</table>'
        )
    today = today_kst()
    document = (
        '<!doctype html><html><body style="margin:0;background:#fff7fa;font-family:Arial,sans-serif;color:#263044">'
        '<div style="max-width:1100px;margin:auto;padding:28px;background:#ffffff">'
        f'<h1 style="color:#d8688c">일본 컬러렌즈 일일 트렌드 리포트 · {today}</h1>'
        '<p>Morecon, Queen Eyes, Hotel Lovers의 당일 순위와 Donki의 최신 월간 1day 컬러렌즈 판매 순위입니다.</p>'
        f'{collection_notice()}'
        f'{"".join(sections)}</div></body></html>'
    )
    return document, image_parts


def write_report() -> None:
    report, _ = build_report()
    (ROOT / "daily_report.html").write_text(report, encoding="utf-8")


def send_email() -> None:
    with file_lock(ROOT / ".email.lock", timeout=1200):
        _send_email()


def _send_email() -> None:
    date = today_kst()
    state_path = ROOT / "daily_email_status.json"
    state = json.loads(state_path.read_text(encoding="utf-8")) if state_path.exists() else {}
    previous = state.get(date, {})
    if previous.get("status") in ("sent", "uncertain"):
        print(f"{date} 메일 발송 기록 확인: {previous['status']} · 중복 발송 보류")
        return
    missing = [source["name"] for source in SOURCES if source["script"] and not source_is_current(source)]
    if missing or os.environ.get("LENS_PERSISTENCE_STATUS") == "failure":
        state[date] = {"status": "pending", "missing": missing,
                       "detail": "당일 수집 및 GitHub 저장 확인 후 발송"}
        atomic_text(state_path, json.dumps(state, ensure_ascii=False, indent=2))
        print(f"{date} 리포트 발송 대기 · 당일 기록 미확인: {', '.join(missing)}")
        return
    user = os.environ.get("NAVER_WORKS_SMTP_USER", "").strip()
    password = os.environ.get("NAVER_WORKS_SMTP_APP_PASSWORD", "").strip()
    recipients = tuple(
        address.strip()
        for address in os.environ.get("REPORT_RECIPIENTS", "").split(",")
        if address.strip()
    )
    if not user or not password or not recipients:
        state[date] = {"status": "pending", "detail": "메일 발송 환경 설정 확인 필요"}
        atomic_text(state_path, json.dumps(state, ensure_ascii=False, indent=2))
        raise RuntimeError("메일 발송 환경 설정이 없어 발송하지 못했습니다")
    report, images = build_report(cid_images=True)
    message = EmailMessage()
    message["From"] = user
    message["To"] = ", ".join(recipients)
    missing = [source["name"] for source in SOURCES if source["script"] and not source_is_current(source)]
    prefix = f"[수집 누락: {', '.join(missing)}] " if missing else ""
    if os.environ.get("LENS_PERSISTENCE_STATUS") == "failure":
        prefix = "[GitHub 저장 실패] " + prefix
    message["Subject"] = f"{prefix}일본 컬러렌즈 온라인·Donki 통합 리포트 - {today_kst()}"
    message.set_content("HTML을 지원하는 메일에서 리포트를 확인해 주세요.")
    message.add_alternative(report, subtype="html")
    html_part = message.get_payload()[-1]
    for cid, data, mime in images:
        maintype, subtype = mime.split("/", 1)
        html_part.add_related(data, maintype=maintype, subtype=subtype, cid=f"<{cid}>")
    if today_kst() != date:
        raise RuntimeError("메일 준비 중 날짜가 바뀌었습니다. 다음 실행에서 재검증합니다.")
    stage = "connect"
    try:
        with smtplib.SMTP("smtp.worksmobile.com", 587, timeout=30) as smtp:
            smtp.starttls()
            stage = "login"
            smtp.login(user, password)
            stage = "send"
            refused = smtp.send_message(message)
            stage = "accepted"
            if refused:
                raise RuntimeError("일부 수신자가 메일을 받지 못했습니다")
    except Exception as error:
        # A connection/login failure cannot have delivered any message.
        # DATA rejection explicitly confirms the server did not accept it.
        rejected = isinstance(error, (smtplib.SMTPAuthenticationError, smtplib.SMTPSenderRefused,
                                     smtplib.SMTPRecipientsRefused, smtplib.SMTPDataError))
        retryable = stage in ("connect", "login") or rejected
        state[date] = {"status": "pending" if retryable else "uncertain", "stage": stage,
                       "error_type": type(error).__name__,
                       "smtp_code": getattr(error, "smtp_code", None),
                       "detail": "발송 전 실패 · 다음 자동 실행에서 재시도" if retryable else "SMTP 접수 여부 확인 필요 · 중복 재발송 보류"}
        atomic_text(state_path, json.dumps(state, ensure_ascii=False, indent=2))
        raise
    state[date] = {"status": "sent", "sent_at": datetime.now().isoformat(timespec="seconds"),
                   "sources": [source["name"] for source in SOURCES if source["script"]]}
    atomic_text(state_path, json.dumps(state, ensure_ascii=False, indent=2))
    print(f"메일 발송 완료: {len(recipients)}명")


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--skip-collection", action="store_true")
    parser.add_argument("--send-email", action="store_true")
    parser.add_argument("--recover-history-only", action="store_true")
    parser.add_argument("--backfill-saved-tags", action="store_true")
    parser.add_argument("--source", choices=[source["name"] for source in SOURCES if source["script"]])
    parser.add_argument("--collection-only", action="store_true")
    parser.add_argument("--reuse-verified", action="store_true")
    args = parser.parse_args()
    if args.recover_history_only:
        sync_trend_history(backfill_saved_tags=args.backfill_saved_tags)
        return
    collection_results: list[dict[str, str]] = []
    if not args.skip_collection:
        if not args.source:
            try:
                from donki_monthly import sync_monthly
                print(f"돈키 월간 확인: {sync_monthly()}", flush=True)
            except Exception as error:
                print(f"돈키 원본 확인 실패 · 마지막 저장 월 유지: {error}", file=sys.stderr)
        selected = [source for source in SOURCES if source["name"] == args.source] if args.source else None
        collection_results = collect(selected, reuse_verified=args.reuse_verified)
    sync_trend_history()
    if not args.collection_only:
        write_report()
    if args.send_email:
        send_email()
    failed = [row for row in collection_results if row["status"] == "failed"]
    if failed:
        raise SystemExit(f"일부 수집 실패: {', '.join(row['source'] for row in failed)}")


if __name__ == "__main__":
    main()
