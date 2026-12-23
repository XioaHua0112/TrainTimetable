#!/usr/bin/env python3
"""Build a GitHub Pages data snapshot from TDX's Taiwan Railway APIs."""

import gzip
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

TOKEN_URL = "https://tdx.transportdata.tw/auth/realms/TDXConnect/protocol/openid-connect/token"
TIMETABLE_API_BASE = "https://tdx.transportdata.tw/api/basic/v3/Rail/TRA"
STATION_API_BASE_V2 = "https://tdx.transportdata.tw/api/basic/v2/Rail/TRA"
LIVE_API_BASE = "https://tdx.transportdata.tw/api/basic/v2/Rail/TRA"
OUTPUT_DIR = Path("_site")
DATE_RANGE_DAYS = 3
TW_TZ = timezone(timedelta(hours=8))
USER_AGENT = "Railgo-GitHubActions/2.0"


def read_response_text(response) -> str:
    raw = response.read()
    if "gzip" in (response.headers.get("Content-Encoding") or "").lower():
        raw = gzip.decompress(raw)
    return raw.decode("utf-8")


def get_zh(value) -> str:
    if isinstance(value, dict):
        return str(value.get("Zh_tw") or value.get("En") or "").strip()
    return str(value or "").strip()


def is_flag_on(value) -> bool:
    return value if isinstance(value, bool) else str(value or "").strip().lower() in {"1", "true"}


def normalize_train_category(type_name: str) -> str:
    if "區間快" in type_name:
        return "local_fast"
    if "區間" in type_name:
        return "local"
    if "自強" in type_name:
        return "express"
    if "莒光" in type_name:
        return "chu_kuang"
    if "普悠瑪" in type_name:
        return "puyuma"
    if "太魯閣" in type_name:
        return "taroko"
    return "other"


def fetch_access_token(client_id: str, client_secret: str) -> str:
    payload = urllib.parse.urlencode(
        {
            "grant_type": "client_credentials",
            "client_id": client_id,
            "client_secret": client_secret,
        }
    ).encode("utf-8")
    request = urllib.request.Request(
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
        with urllib.request.urlopen(request, timeout=30) as response:
            data = json.loads(read_response_text(response))
    except urllib.error.HTTPError as error:
        body = error.read().decode("utf-8", errors="replace")[:500]
        raise RuntimeError(f"取得 TDX Token 失敗 (HTTP {error.code}): {body}") from error

    token = data.get("access_token")
    if not token:
        raise RuntimeError("TDX Token 回應中缺少 access_token")
    return token


def fetch_json(url: str, token: str, description: str) -> dict | list:
    request = urllib.request.Request(
        url,
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/json",
            "Accept-Encoding": "gzip",
            "User-Agent": USER_AGENT,
        },
    )
    last_error = None
    for attempt in range(3):
        try:
            with urllib.request.urlopen(request, timeout=60) as response:
                return json.loads(read_response_text(response))
        except urllib.error.HTTPError as error:
            body = error.read().decode("utf-8", errors="replace")[:500]
            last_error = RuntimeError(f"取得{description}失敗 (HTTP {error.code}): {body}")
            if error.code != 429 or attempt == 2:
                raise last_error from error
            retry_after = int(error.headers.get("Retry-After") or 0)
            delay = max(retry_after, 15 * (attempt + 1))
            print(f"TDX 限流，{delay} 秒後重試{description}（第 {attempt + 1} 次）。", file=sys.stderr)
            time.sleep(delay)
        except (urllib.error.URLError, TimeoutError) as error:
            last_error = RuntimeError(f"取得{description}失敗（網路錯誤）: {error}")
            if attempt == 2:
                raise last_error from error
            time.sleep(3 * (attempt + 1))
    raise last_error or RuntimeError(f"取得{description}失敗")


def normalize_timetable(raw_data: dict) -> tuple[list[dict], list[dict]]:
    timetables = raw_data.get("TrainTimetables")
    if not isinstance(timetables, list):
        raise RuntimeError("TDX 回傳格式不符，找不到 TrainTimetables")

    stations: dict[str, dict] = {}
    trains: list[dict] = []
    for item in timetables:
        info = item.get("TrainInfo") or {}
        stops = sorted(item.get("StopTimes") or [], key=lambda stop: int(stop.get("StopSequence") or 0))
        normalized_stops = []
        for stop in stops:
            station_id = str(stop.get("StationID") or "").strip()
            station_name = get_zh(stop.get("StationName"))
            if not station_id or not station_name:
                continue
            stations.setdefault(
                station_id,
                {
                    "id": station_id,
                    "name": station_name,
                    "en": str(stop.get("StationName", {}).get("En") or "").strip()
                    if isinstance(stop.get("StationName"), dict)
                    else "",
                },
            )
            normalized_stops.append(
                {
                    "id": station_id,
                    "name": station_name,
                    "arr": str(stop.get("ArrivalTime") or "").strip(),
                    "dep": str(stop.get("DepartureTime") or "").strip(),
                }
            )

        if len(normalized_stops) < 2:
            continue
        type_name = get_zh(info.get("TrainTypeName"))
        trains.append(
            {
                "no": str(info.get("TrainNo") or "").strip(),
                "typeName": type_name,
                "typeCode": str(info.get("TrainTypeCode") or "").strip(),
                "category": normalize_train_category(type_name),
                "direction": int(info.get("Direction") or 0),
                "headSign": get_zh(info.get("TripHeadSign")),
                "startStation": get_zh(info.get("StartingStationName")),
                "endStation": get_zh(info.get("EndingStationName")),
                "bike": is_flag_on(info.get("BikeFlag")),
                "wheelchair": is_flag_on(info.get("WheelChairFlag")),
                "note": get_zh(info.get("Note")),
                "stops": normalized_stops,
            }
        )

    ordered_stations = sorted(stations.values(), key=lambda station: station["name"])
    trains.sort(key=lambda train: (train["stops"][0]["dep"], train["no"]))
    return ordered_stations, trains


def station_county(address: str) -> str:
    match = re.search(
        r"(基隆市|臺北市|台北市|新北市|桃園市|新竹縣|新竹市|苗栗縣|臺中市|台中市|"
        r"彰化縣|南投縣|雲林縣|嘉義縣|嘉義市|臺南市|台南市|高雄市|屏東縣|"
        r"宜蘭縣|花蓮縣|臺東縣|台東縣|澎湖縣|金門縣|連江縣)",
        address.strip(),
    )
    if not match:
        return "其他地區"
    return match.group(1).replace("台北", "臺北").replace("台中", "臺中").replace("台南", "臺南").replace("台東", "臺東")


def apply_station_metadata(stations: list[dict], raw_metadata: dict | list) -> None:
    rows = raw_metadata.get("Stations") if isinstance(raw_metadata, dict) else raw_metadata
    if not isinstance(rows, list):
        return
    metadata = {
        str(row.get("StationID") or row.get("id") or "").strip(): row
        for row in rows
        if isinstance(row, dict)
    }
    metadata_by_name = {
        get_zh(row.get("StationName")) or str(row.get("name") or "").strip(): row
        for row in rows
        if isinstance(row, dict) and (get_zh(row.get("StationName")) or row.get("name"))
    }
    for station in stations:
        row = metadata.get(station["id"]) or metadata_by_name.get(station["name"], {})
        raw_address = row.get("StationAddress") or row.get("Address") or row.get("address") or ""
        address = get_zh(raw_address)
        station["county"] = station_county(address)
        station["address"] = address


def fetch_station_metadata(token: str) -> dict | list:
    errors = []
    for base_url in (TIMETABLE_API_BASE, STATION_API_BASE_V2):
        try:
            payload = fetch_json(
                f"{base_url}/Station?%24format=JSON",
                token,
                "台鐵車站資料",
            )
            rows = payload.get("Stations") if isinstance(payload, dict) else payload
            if not isinstance(rows, list) or not rows:
                raise RuntimeError(f"取得台鐵車站資料失敗：{base_url} 未回傳車站清單")
            if not any(row.get("StationID") and row.get("StationAddress") for row in rows if isinstance(row, dict)):
                raise RuntimeError(f"取得台鐵車站資料失敗：{base_url} 未回傳站址欄位")
            return payload
        except RuntimeError as error:
            errors.append(str(error))
    raise RuntimeError("；".join(errors))


def delay_rows(raw_data: dict | list) -> list[dict]:
    if isinstance(raw_data, list):
        return [row for row in raw_data if isinstance(row, dict)]
    if isinstance(raw_data, dict):
        rows = raw_data.get("TrainLiveBoards") or raw_data.get("Delays") or []
        return rows if isinstance(rows, list) else []
    return []


def normalize_delays(raw_data: dict | list) -> list[dict]:
    rows = delay_rows(raw_data)
    if not isinstance(rows, list):
        return []
    return [
        {
            "trainNo": str(row.get("TrainNo") or "").strip(),
            "stationId": str(row.get("StationID") or "").strip(),
            "stationName": get_zh(row.get("StationName")),
            "delayMinutes": max(0, int(row.get("DelayTime") or 0)),
            "direction": int(row.get("Direction") or 0),
            "updatedAt": str(row.get("SrcUpdateTime") or row.get("UpdateTime") or "").strip(),
        }
        for row in rows
        if row.get("TrainNo")
    ]


def delay_update_time(raw_data: dict | list, normalized: list[dict]) -> str:
    if isinstance(raw_data, dict):
        source_time = raw_data.get("UpdateTime") or raw_data.get("SrcUpdateTime")
        if source_time:
            return str(source_time)
    return max((row.get("updatedAt") or "" for row in normalized), default="")


def write_json(path: Path, payload: dict) -> None:
    path.write_text(json.dumps(payload, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")


def main() -> None:
    client_id = os.environ.get("TDX_CLIENT_ID", "").strip()
    client_secret = os.environ.get("TDX_CLIENT_SECRET", "").strip()
    if not client_id or not client_secret:
        missing = [name for name, value in (("TDX_CLIENT_ID", client_id), ("TDX_CLIENT_SECRET", client_secret)) if not value]
        raise SystemExit(f"錯誤：缺少 GitHub Secrets：{', '.join(missing)}")

    now_tw = datetime.now(TW_TZ)
    train_date = now_tw.strftime("%Y-%m-%d")
    token = fetch_access_token(client_id, client_secret)

    station_metadata = fetch_station_metadata(token)
    today = fetch_json(
        f"{TIMETABLE_API_BASE}/DailyTrainTimetable/TrainDate/{train_date}?%24format=JSON",
        token,
        f"{train_date} 台鐵時刻表",
    )
    stations, trains = normalize_timetable(today)
    apply_station_metadata(stations, station_metadata)
    snapshots: list[dict] = [{
        "version": 2,
        "source": "TDX 台鐵 v3",
        "trainDate": str(today.get("TrainDate") or train_date),
        "srcUpdateTime": str(today.get("UpdateTime") or ""),
        "fetchedAt": now_tw.isoformat(timespec="seconds"),
        "stations": stations,
        "trains": trains,
    }]

    try:
        delays = fetch_json(
            f"{LIVE_API_BASE}/LiveTrainDelay?%24format=JSON",
            token,
            "台鐵即時誤點資訊",
        )
        delay_error = ""
    except RuntimeError as error:
        delay_error = str(error)
        delays = []
        print(f"警告：{delay_error}；網站仍會部署正常班表。", file=sys.stderr)

    for offset in range(1, DATE_RANGE_DAYS):
        date_value = (now_tw + timedelta(days=offset)).strftime("%Y-%m-%d")
        time.sleep(1.5)
        try:
            daily = fetch_json(
                f"{TIMETABLE_API_BASE}/DailyTrainTimetable/TrainDate/{date_value}?%24format=JSON",
                token,
                f"{date_value} 台鐵時刻表",
            )
            daily_stations, daily_trains = normalize_timetable(daily)
            apply_station_metadata(daily_stations, station_metadata)
            snapshots.append(
                {
                    "version": 2,
                    "source": "TDX 台鐵 v3",
                    "trainDate": str(daily.get("TrainDate") or date_value),
                    "srcUpdateTime": str(daily.get("UpdateTime") or ""),
                    "fetchedAt": now_tw.isoformat(timespec="seconds"),
                    "stations": daily_stations,
                    "trains": daily_trains,
                }
            )
        except RuntimeError as error:
            print(f"警告：{date_value} 班表無法取得，將從可選日期略過：{error}", file=sys.stderr)

    normalized_delays = normalize_delays(delays)

    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    timetable_dir = OUTPUT_DIR / "timetables"
    timetable_dir.mkdir(parents=True, exist_ok=True)
    for snapshot in snapshots:
        write_json(timetable_dir / f"timetable-{snapshot['trainDate']}.json", snapshot)
    write_json(OUTPUT_DIR / "timetable.json", snapshots[0])
    write_json(
        OUTPUT_DIR / "timetable-dates.json",
        {
            "today": train_date,
            "dates": [snapshot["trainDate"] for snapshot in snapshots],
            "fetchedAt": now_tw.isoformat(timespec="seconds"),
        },
    )
    write_json(
        OUTPUT_DIR / "live.json",
        {
            "source": "TDX 台鐵即時誤點",
            "srcUpdateTime": delay_update_time(delays, normalized_delays),
            "fetchedAt": now_tw.isoformat(timespec="seconds"),
            "delays": normalized_delays,
            "available": not delay_error,
            "error": delay_error,
        },
    )
    print(f"Saved timetable: {len(stations)} stations, {len(trains)} trains")
    print(f"Saved live status: {len(normalized_delays)} updates")


if __name__ == "__main__":
    main()
