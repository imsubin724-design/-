"""Publish verified PC snapshots to the repository used by the email job."""

import base64
import csv
import io
import json
import os
import subprocess
import time
from pathlib import Path
from urllib.parse import quote

import requests

import cloud_daily as daily
from data_store import file_lock, today_kst, validate_ranking

API = "https://api.github.com/repos/imsubin724-design/-"


def identities(rows, source):
    return {(int(row["rank"]), daily.full_url(row["href"], source["host"])) for row in rows}


def prepare_updates(snapshots, remote, date):
    """Keep repository history outside the verified day/source snapshots intact."""
    history = list(csv.DictReader(io.StringIO(remote("trend_history.csv") or "")))
    fields = daily.HISTORY_FIELDS
    updates = {}
    for source, local_content, local_history in snapshots:
        archive_name = source["archive"].replace("*", date)
        remote_content = remote(archive_name)
        archived = list(csv.DictReader(io.StringIO(remote_content or "")))
        try:
            validate_ranking(archived)
        except (ValueError, KeyError):
            archived = list(csv.DictReader(io.StringIO(local_content)))
            validate_ranking(archived)
            remote_content = local_content
            updates[archive_name] = "\ufeff" + local_content
        current_content = remote(source["today"])
        current = list(csv.DictReader(io.StringIO(current_content or "")))
        try:
            validate_ranking(current)
            current_matches = identities(current, source) == identities(archived, source)
        except (ValueError, KeyError):
            current_matches = False
        if not current_matches:
            updates[source["today"]] = "\ufeff" + remote_content
        existing = [row for row in history if row["source"] == source["name"] and row["date"] == date]
        existing_tags = {daily.full_url(row["href"], source["host"]): row for row in existing}
        local_tags = {daily.full_url(row["href"], source["host"]): row for row in local_history}
        replacement = []
        for item in archived:
            href = daily.full_url(item["href"], source["host"])
            record = dict.fromkeys(fields, "")
            record.update(date=date, country="일본", source=source["name"], rank=item["rank"],
                          product=item["product"], href=href)
            for field in ("color", "color_other", "mood", "mood_other", "edge", "edge_other"):
                record[field] = existing_tags.get(href, {}).get(field) or local_tags.get(href, {}).get(field, "")
            replacement.append(record)
        validate_ranking(replacement)
        if existing != replacement:
            history = [row for row in history if not (row["source"] == source["name"] and row["date"] == date)] + replacement
            output = io.StringIO(newline="")
            writer = csv.DictWriter(output, fieldnames=fields, lineterminator="\n")
            writer.writeheader()
            writer.writerows(history)
            updates["trend_history.csv"] = "\ufeff" + output.getvalue()
    return updates


def prepare_monthly_updates(remote):
    """Share the same monthly rankings, classifications and media as the UI."""
    updates = {}
    paths = list(daily.ROOT.glob("donki_????-??.csv"))
    if not paths:
        return updates
    for path in paths:
        rows = daily.read_rows(path)
        if sorted(int(row["rank"]) for row in rows) != list(range(1, 29)):
            raise ValueError(f"Invalid monthly TOP 28: {path.name}")
    paths += [daily.ROOT / "donki_offline_manual_tags.csv", daily.ROOT / "donki_product_details.json"]
    assets = set()
    for path in paths:
        if not path.exists():
            continue
        content = path.read_text(encoding="utf-8-sig")
        if path.suffix == ".json":
            for item in json.loads(content).values():
                for field in ("image_url", "eye_image_url"):
                    value = item.get(field, "")
                    if value.startswith("donki_assets/"):
                        assets.add(value)
        if path.suffix == ".csv":
            for row in daily.read_rows(path):
                for field in ("image_url", "eye_image_url"):
                    value = row.get(field, "")
                    if value.startswith("donki_assets/"):
                        assets.add(value)
        if remote(path.name) != content:
            updates[path.name] = ("\ufeff" if path.suffix == ".csv" else "") + content
    for name in assets:
        path = (daily.ROOT / name).resolve()
        if not path.is_relative_to((daily.ROOT / "donki_assets").resolve()):
            raise ValueError("Invalid monthly image path")
        content = path.read_bytes()
        if remote(name) != content:
            updates[name] = content
    return updates


def publish_daily():
    date = today_kst()
    snapshots = []
    with file_lock(daily.ROOT / ".collection.lock", timeout=1200):
        for source in daily.SOURCES:
            if source["script"] and daily.source_is_current(source):
                archive = daily.ROOT / source["archive"].replace("*", date)
                history = [row for row in daily.read_rows(daily.ROOT / "trend_history.csv")
                           if row["date"] == date and row["source"] == source["name"]]
                snapshots.append((source, archive.read_text(encoding="utf-8-sig"), history))
    if not snapshots:
        raise RuntimeError("공유할 검증된 당일 기록이 없습니다")
    environment = os.environ.copy()
    environment.update(GIT_TERMINAL_PROMPT="0", GCM_INTERACTIVE="Never")
    credential = subprocess.run(
        ["git", "credential", "fill"], input="protocol=https\nhost=github.com\n\n",
        text=True, capture_output=True, check=True, timeout=30, env=environment,
        creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
    )
    values = dict(line.split("=", 1) for line in credential.stdout.splitlines() if "=" in line)
    if not values.get("password"):
        raise RuntimeError("기존 GitHub 인증을 사용할 수 없습니다")
    session = requests.Session()
    session.headers.update(Authorization="Bearer " + values["password"], Accept="application/vnd.github+json")

    def request(method, path, **kwargs):
        response = session.request(method, API + path, timeout=45, **kwargs)
        response.raise_for_status()
        return response.json()

    def request_report(remote):
        if len(snapshots) != sum(bool(source["script"]) for source in daily.SOURCES):
            return "일부 쇼핑몰 수집 대기"
        mail = json.loads(remote("daily_email_status.json") or "{}").get(date, {})
        if mail.get("status") in ("sent", "uncertain"):
            return f"메일 상태: {mail['status']}"
        runs = request("GET", "/actions/workflows/daily-update.yml/runs", params={"per_page": 10})
        if any(run["status"] != "completed" for run in runs["workflow_runs"]):
            return "진행 중인 자동 실행에서 메일 확인"
        response = session.post(API + "/actions/workflows/daily-update.yml/dispatches",
                                json={"ref": "main", "inputs": {"send_email": "true"}}, timeout=45)
        response.raise_for_status()
        return "당일 전체 수집 완료 · 리포트 실행 요청"

    for attempt in range(3):
        head = request("GET", "/git/ref/heads/main")["object"]["sha"]
        commit = request("GET", "/git/commits/" + head)
        cache = {}

        def remote(name):
            if name not in cache:
                response = session.get(API + "/contents/" + quote(name, safe="/"), params={"ref": head}, timeout=45)
                if response.status_code == 404:
                    cache[name] = None
                else:
                    response.raise_for_status()
                    data = response.json()
                    if not data.get("content"):
                        data = request("GET", "/git/blobs/" + data["sha"])
                    decoded = base64.b64decode(data["content"])
                    cache[name] = decoded if name.startswith("donki_assets/") else decoded.decode("utf-8-sig")
            return cache[name]

        updates = prepare_updates(snapshots, remote, date)
        updates.update(prepare_monthly_updates(remote))
        if not updates:
            return f"{date} GitHub 당일 기록 일치 확인 · {request_report(remote)}"
        entries = []
        for name, content in updates.items():
            entry = {"path": name, "mode": "100644", "type": "blob"}
            if isinstance(content, bytes):
                blob = request("POST", "/git/blobs", json={"content": base64.b64encode(content).decode("ascii"), "encoding": "base64"})
                entry["sha"] = blob["sha"]
            else:
                entry["content"] = content
            entries.append(entry)
        tree = request("POST", "/git/trees", json={"base_tree": commit["tree"]["sha"], "tree": entries})
        new_commit = request("POST", "/git/commits", json={
            "message": f"chore: share verified PC rankings for {date}",
            "tree": tree["sha"], "parents": [head],
        })
        response = session.patch(API + "/git/refs/heads/main",
                                 json={"sha": new_commit["sha"], "force": False}, timeout=45)
        if response.status_code == 422 and attempt < 2:
            time.sleep(1)
            continue
        response.raise_for_status()
        return f"{date} GitHub 공유 완료 · {len(updates)}개 파일 · {new_commit['sha'][:8]} · {request_report(remote)}"
    raise RuntimeError("GitHub 동시 업데이트로 공유를 완료하지 못했습니다")


if __name__ == "__main__":
    print(publish_daily())
