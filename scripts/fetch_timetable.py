#!/usr/bin/env python3
"""Fetch real TRA Xinfeng <-> Tanzi timetable from TDX API v3."""

import gzip
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

TOKEN_URL = "https://tdx.transportdata.tw/auth/realms/TDXConnect/protocol/openid-connect/token"
TIMETABLE_URL_TEMPLATE = (
    "https://tdx.transportdata.tw/api/basic/v3/Rail/TRA/"
    "DailyTrainTimetable/TrainDate/{train_date}?%24format=JSON"
)

ORIGIN_STATION = "新豐"
TARGET_STATION = "潭子"
OUTPUT_PATH = Path("_site/timetable.json")
TW_TZ = timezone(timedelta(hours=8))
USER_AGENT = "TrainTimetable-GitHubActions/1.0"


def read_response_text(resp) -> str:
    raw = resp.read()
    encoding = (resp.headers.get("Content-Encoding") or "").lower()
    if "gzip" in encoding:
        raw = gzip.decompress(raw)
    return raw.decode("utf-8")


def get_zh(value) -> str:
    if isinstance(value, dict):
        return str(value.get("Zh_tw") or value.get("En") or "").strip()
    return str(value or "").strip()


def is_flag_on(value) -> bool:
    if isinstance(value, bool):
        return value
    return str(value or "").strip() in ("1", "true", "True")


def to_minutes(hhmm: str) -> int | None:
    if not hhmm or ":" not in hhmm:
        return None
    parts = hhmm.strip().split(":")
    if len(parts) < 2:
        return None
    try:
        return int(parts[0]) * 60 + int(parts[1])
    except ValueError:
        return None


def calc_duration_min(dep_time: str, arr_time: str) -> int | None:
    dep_m = to_minutes(dep_time)
    arr_m = to_minutes(arr_time)
    if dep_m is None or arr_m is None:
        return None
    diff = arr_m - dep_m
    if diff < 0:
        diff += 24 * 60
    return diff


def normalize_train_category(type_name: str) -> str:
    if "區間快" in type_name:
        return "local_fast"
    if "區間" in type_name:
        return "local"
    return "other"


def fetch_access_token(client_id: str, client_secret: str) -> str:
    payload = urllib.parse.urlencode(
        {
            "grant_type": "client_credentials",
            "client_id": client_id,
            "client_secret": client_secret,
        }
    ).encode("utf-8")
    req = urllib.request.Request(
        TOKEN_URL,
        data=payload,
        method="POST",
        headers={
            "Content-Type": "application/x-www-form-urlencoded",
            "Accept": "application/json",
            "Accept-Encoding": "gzip",
            "User-Agent": USER_AGENT,
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            data = json.loads(read_response_text(resp))
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", errors="replace")[:500]
        raise RuntimeError(f"取得 TDX Token 失敗 (HTTP {e.code}): {body}") from e

    token = data.get("access_token")
    if not token:
        raise RuntimeError("TDX Token 回應中缺少 access_token")
    return token


def fetch_daily_timetable(token: str, train_date: str) -> dict:
    url = TIMETABLE_URL_TEMPLATE.format(train_date=train_date)
    req = urllib.request.Request(
        url,
        method="GET",
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/json",
            "Accept-Encoding": "gzip",
            "User-Agent": USER_AGENT,
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            return json.loads(read_response_text(resp))
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", errors="replace")[:500]
        raise RuntimeError(f"取得 TDX 台鐵時刻表失敗 (HTTP {e.code}): {body}") from e


def extract_trains(raw_data: dict, station_a: str, station_b: str) -> dict[str, list[dict]]:
    timetables = raw_data.get("TrainTimetables")
    if not isinstance(timetables, list):
        keys = list(raw_data.keys()) if isinstance(raw_data, dict) else type(raw_data).__name__
        raise RuntimeError(f"TDX 回傳格式與預期不符，找不到 TrainTimetables（頂層欄位：{keys}）")

    southbound: list[dict] = []  # 新豐 -> 潭子
    northbound: list[dict] = []  # 潭子 -> 新豐

    for item in timetables:
        info = item.get("TrainInfo") or {}
        raw_stops = item.get("StopTimes") or []
        stops = sorted(raw_stops, key=lambda s: int(s.get("StopSequence") or 0))

        idx_a = None
        idx_b = None
        for idx, stop in enumerate(stops):
            st_name = get_zh(stop.get("StationName"))
            if st_name == station_a:
                idx_a = idx
            elif st_name == station_b:
                idx_b = idx

        if idx_a is None or idx_b is None or idx_a == idx_b:
            continue

        if idx_a < idx_b:
            direction_key = "south"
            segment = stops[idx_a : idx_b + 1]
        else:
            direction_key = "north"
            segment = stops[idx_b : idx_a + 1]

        origin_stop = segment[0]
        dest_stop = segment[-1]
        dep_time = str(origin_stop.get("DepartureTime") or origin_stop.get("ArrivalTime") or "").strip()
        arr_time = str(dest_stop.get("ArrivalTime") or dest_stop.get("DepartureTime") or "").strip()
        if not dep_time or not arr_time:
            continue

        train_type_name = get_zh(info.get("TrainTypeName"))
        formatted_stops = [
            {
                "name": get_zh(s.get("StationName")),
                "arr": str(s.get("ArrivalTime") or "").strip(),
                "dep": str(s.get("DepartureTime") or "").strip(),
            }
            for s in segment
        ]

        record = {
            "trainNo": str(info.get("TrainNo") or "").strip(),
            "typeName": train_type_name,
            "typeCode": str(info.get("TrainTypeCode") or "").strip(),
            "category": normalize_train_category(train_type_name),
            "headSign": get_zh(info.get("TripHeadSign")),
            "startStation": get_zh(info.get("StartingStationName")),
            "endStation": get_zh(info.get("EndingStationName")),
            "depTime": dep_time,
            "arrTime": arr_time,
            "durationMin": calc_duration_min(dep_time, arr_time),
            "stopCount": max(0, len(segment) - 1),
            "bike": is_flag_on(info.get("BikeFlag")),
            "wheelchair": is_flag_on(info.get("WheelChairFlag")),
            "note": get_zh(info.get("Note")),
            "stops": formatted_stops,
        }

        if direction_key == "south":
            southbound.append(record)
        else:
            northbound.append(record)

    southbound.sort(key=lambda x: (to_minutes(x["depTime"]) if to_minutes(x["depTime"]) is not None else 9999, x["trainNo"]))
    northbound.sort(key=lambda x: (to_minutes(x["depTime"]) if to_minutes(x["depTime"]) is not None else 9999, x["trainNo"]))

    return {"south": southbound, "north": northbound}


def main() -> None:
    client_id = os.environ.get("TDX_CLIENT_ID", "").strip()
    client_secret = os.environ.get("TDX_CLIENT_SECRET", "").strip()
    if not client_id or not client_secret:
        missing = []
        if not client_id:
            missing.append("TDX_CLIENT_ID")
        if not client_secret:
            missing.append("TDX_CLIENT_SECRET")
        print(
            f"錯誤：找不到 GitHub Secrets 環境變數：{', '.join(missing)}。"
            "請到 Repo Settings → Secrets and variables → Actions 新增後再執行。",
            file=sys.stderr,
        )
        sys.exit(1)

    now_tw = datetime.now(TW_TZ)
    train_date = now_tw.strftime("%Y-%m-%d")
    print(f"Fetching TRA timetable for {train_date} (CST)...")

    token = fetch_access_token(client_id, client_secret)
    raw_data = fetch_daily_timetable(token, train_date)
    grouped = extract_trains(raw_data, ORIGIN_STATION, TARGET_STATION)

    output = {
        "source": "TDX 運輸資料流通服務平台 (TRA v3)",
        "trainDate": str(raw_data.get("TrainDate") or train_date),
        "srcUpdateTime": str(raw_data.get("UpdateTime") or ""),
        "fetchedAt": now_tw.isoformat(timespec="seconds"),
        "stations": {"origin": ORIGIN_STATION, "destination": TARGET_STATION},
        "trains": grouped,
    }

    OUTPUT_PATH.parent.mkdir(parents=True, exist_ok=True)
    OUTPUT_PATH.write_text(json.dumps(output, ensure_ascii=False, indent=2), encoding="utf-8")

    print(
        f"Saved {OUTPUT_PATH}: "
        f"{ORIGIN_STATION}->{TARGET_STATION} = {len(grouped['south'])} 班, "
        f"{TARGET_STATION}->{ORIGIN_STATION} = {len(grouped['north'])} 班"
    )


if __name__ == "__main__":
    main()