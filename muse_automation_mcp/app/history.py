"""履歴（証拠レイヤー）: 承認済み entity の履歴だけを、集計と掘り下げで読む。

設計（history-evidence-tool-design.md）:
- 第1層: カタログの entity 単位 `history.level`（off / summary / full）。
  「オートメーションから参照できる」と「履歴を見せてよい」は別の許可で、
  level が無い entity の履歴は一切返さない。
- 第2層: アドオン設定 history_enabled / history_max_days / history_max_points
  （tools.py 側で history_enabled=false のときツール自体を公開しない）。
- 第3層: リクエストの期間・粒度は上限でクランプする。

集計はすべてサーバー側で行い、生データの開示量を最小化する。
input_text の state は既存方針（catalog.py / helpers.py のマスク）と同様に
一切返さない: 集計では遷移回数だけ、raw では全点を "***" にする。
監査には entity_id・期間・粒度・件数だけを残し、値は残さない。

データ源は HA の短期履歴（history/period API）のみ（v0.6.1 で明示）。
実効期間は min(history_max_days, HA の recorder 保持期間) で、
history_max_days を大きくしても長期統計（recorder statistics）には
切り替わらない。長期統計対応は将来課題。

処理量の上限（v0.6.1）: 1回の呼び出しの entity 数は history_max_entities、
HA から取得して処理する点数は entity あたり history_max_fetch_points で縛る。
数値集計の mean / median は点ベース（記録された変化点が等しく重みを持つ）。
継続時間で重み付けした平均は time_weighted_mean として別に返す。
"""
from __future__ import annotations

import logging
import statistics
from datetime import datetime, timedelta, timezone
from typing import Any

from .audit import AuditLog
from .catalog import AllowEntry, CatalogService
from .config import Settings
from .ha_client import HAClient, HAError

log = logging.getLogger("muse.history")

MASKED = "***"
UNAVAILABLE = ("unavailable", "unknown")
BUCKETS = {"5min": 300, "15min": 900, "1h": 3600, "6h": 21600, "1d": 86400}
GRANULARITIES = {"raw": None, "5min": 300, "1h": 3600}
SOURCE = "history_period"
MAX_THRESHOLD_INTERVALS = 100
MAX_BUCKETS = 200


def _parse_ts(value: Any) -> datetime | None:
    """HA の last_changed / last_updated（ISO 文字列）や lc（epoch 秒）を datetime に。"""
    if isinstance(value, (int, float)):
        return datetime.fromtimestamp(value, tz=timezone.utc)
    if isinstance(value, str):
        try:
            dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    return None


def parse_iso(value: str) -> datetime | None:
    return _parse_ts(value)


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat()


class HistoryService:
    def __init__(self, settings: Settings, catalog: CatalogService, ha: HAClient,
                 audit: AuditLog):
        self._s = settings
        self._catalog = catalog
        self._ha = ha
        self._audit = audit

    # ---- 取得 -------------------------------------------------------------
    async def _fetch(self, entry: AllowEntry, start: datetime, end: datetime,
                     ) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        """正規化した点列 [{t: datetime, state: str, attributes: dict}] を時刻順で返す。

        属性はカタログの history.attributes に列挙されたキーだけに絞る。
        input_text は属性を一切付けない（状態値のマスクと同方針）。
        処理量の上限: 取得点が history_max_fetch_points を超えたら時系列の
        先頭から上限までだけを処理し、fetch_truncated と件数を情報として返す。
        """
        domain = entry.entity_id.split(".", 1)[0]
        allowed_attrs: tuple[str, ...] = () if domain == "input_text" else entry.history_attributes
        raw = await self._ha.get_history(_iso(start), _iso(end), entry.entity_id,
                                         minimal=not allowed_attrs)
        points: list[dict[str, Any]] = []
        for e in raw:
            ts = _parse_ts(e.get("last_changed") or e.get("last_updated")
                           or e.get("lc") or e.get("lu"))
            state = e.get("state")
            if ts is None or state is None:
                continue
            attrs = e.get("attributes") or e.get("a") or {}
            kept = {k: attrs[k] for k in allowed_attrs if isinstance(attrs, dict) and k in attrs}
            points.append({"t": ts, "state": str(state), "attributes": kept})
        points.sort(key=lambda p: p["t"])
        fetched = len(points)
        truncated = fetched > self._s.history_max_fetch_points
        if truncated:
            points = points[: self._s.history_max_fetch_points]
        info = {"fetched_points": fetched, "processed_points": len(points),
                "fetch_truncated": truncated}
        return points, info

    def _gate(self, entity_ids: list[str], need_full: bool,
              ) -> tuple[dict[str, AllowEntry], list[dict[str, Any]]]:
        """カタログ＋レベル判定。許可された entry と、entity 単位のエラー一覧を返す。"""
        allow = self._catalog.allowlist()
        ok: dict[str, AllowEntry] = {}
        errors: list[dict[str, Any]] = []
        for eid in entity_ids:
            entry = allow.get(eid)
            if entry is None:
                errors.append({"entity_id": eid, "code": "not_in_catalog",
                               "message": "カタログに載っていない entity です"})
            elif entry.history_level == "off":
                errors.append({"entity_id": eid, "code": "history_not_enabled",
                               "message": "この entity は履歴の閲覧が承認されていません（history.level が off）"})
            elif need_full and entry.history_level != "full":
                errors.append({"entity_id": eid, "code": "summary_only",
                               "message": "この entity は集計（summary）までしか承認されていません"})
            else:
                ok[eid] = entry
        return ok, errors

    # ---- 集計 -------------------------------------------------------------
    async def summarize(self, entity_ids: list[str], hours_back: float = 72,
                        bucket: str = "1h", thresholds: list[float] | None = None,
                        ) -> dict[str, Any]:
        if bucket not in BUCKETS:
            return {"entities": [], "errors": [{"code": "invalid_bucket",
                                                "message": f"bucket は {sorted(BUCKETS)} のいずれかです"}]}
        if not entity_ids or len(entity_ids) > self._s.history_max_entities:
            return {"entities": [], "errors": [{"code": "invalid_entities",
                                                "message": f"entity_ids は 1〜{self._s.history_max_entities} 件です（history_max_entities）"}]}
        max_hours = self._s.history_max_days * 24
        clamped = bool(hours_back and hours_back > max_hours)
        hours = min(max(hours_back or 0, 0), max_hours)
        if hours <= 0:
            return {"entities": [], "errors": [{"code": "invalid_window",
                                                "message": "hours_back は正の数です"}]}
        end = datetime.now(timezone.utc)
        start = end - timedelta(hours=hours)
        ok, errors = self._gate(entity_ids, need_full=False)
        out: list[dict[str, Any]] = []
        counts: dict[str, int] = {}
        n_buckets = int(hours * 3600 / BUCKETS[bucket]) + 1
        for eid, entry in ok.items():
            if n_buckets > MAX_BUCKETS:
                errors.append({"entity_id": eid, "code": "bucket_limit_exceeded",
                               "message": f"バケット数が上限 {MAX_BUCKETS} を超えます"
                                          f"（窓 {hours}h / bucket {bucket}）。bucket を大きくするか期間を短くしてください"})
                continue
            try:
                points, fetch_info = await self._fetch(entry, start, end)
            except HAError as e:
                errors.append({"entity_id": eid, "code": "ha_error", "message": str(e)})
                continue
            counts[eid] = fetch_info["processed_points"]
            ent = self._summarize_entity(eid, points, start, end,
                                         BUCKETS[bucket], thresholds or [])
            ent.update(fetch_info)
            out.append(ent)
        self._audit.write("summarize_entity_history", None, "ok",
                          detail={"entity_ids": list(entity_ids), "hours_back": hours,
                                  "bucket": bucket, "points": counts})
        return {"source": SOURCE,
                "window": {"start": _iso(start), "end": _iso(end), "hours": hours,
                           "window_clamped": clamped},
                "entities": out, "errors": errors}

    def _summarize_entity(self, eid: str, points: list[dict], start: datetime,
                          end: datetime, bucket_seconds: int,
                          thresholds: list[float]) -> dict[str, Any]:
        domain = eid.split(".", 1)[0]
        window_s = (end - start).total_seconds()
        base: dict[str, Any] = {"entity_id": eid, "points": len(points), "source": SOURCE}
        quality = self._quality(points, start, end, bucket_seconds)
        base["quality"] = quality
        if domain == "input_text":
            # 値は一切出さない。遷移回数と件数、品質指標（値そのものは含まない）だけ。
            base.update({"kind": "masked", "masked": True, "state": MASKED,
                         "transitions": max(len(points) - 1, 0)})
            return base
        if not points:
            base.update({"kind": "empty", "transitions": 0})
            return base
        # 区間 [t_i, t_{i+1}) は points[i] の state が続く。最後の点は end まで。
        segments = [
            (p["t"], points[i + 1]["t"] if i + 1 < len(points) else end, p["state"])
            for i, p in enumerate(points)
        ]
        transitions = sum(1 for a, b in zip(points, points[1:]) if a["state"] != b["state"])
        base["transitions"] = transitions
        values: list[float] = []
        numeric = True
        for p in points:
            if p["state"] in UNAVAILABLE:
                continue
            try:
                values.append(float(p["state"]))
            except ValueError:
                numeric = False
                break
        if numeric and values:
            base["kind"] = "numeric"
            base["count"] = len(values)
            base["min"] = min(values)
            base["max"] = max(values)
            # mean / median は点ベース（各変化点が等しい重み）。
            # 継続時間で重み付けした平均は time_weighted_mean。
            base["mean"] = sum(values) / len(values)
            base["median"] = statistics.median(values)
            base["first"] = values[0]
            base["last"] = values[-1]
            base["time_weighted_mean"] = self._time_weighted_mean(segments)
            base["buckets"] = self._numeric_buckets(points, segments, start, end,
                                                    bucket_seconds)
            if thresholds:
                base["thresholds"] = [
                    self._below_threshold(segments, t) for t in thresholds
                ]
            base["spikes"] = self._spikes(points, values)
            return base
        # バイナリ／カテゴリ共通: 状態ごとの滞在時間。on/off だけなら binary とする。
        states = {p["state"] for p in points}
        base["kind"] = "binary" if states <= {"on", "off"} else "categorical"
        durations: dict[str, float] = {}
        for t0, t1, st in segments:
            durations[st] = durations.get(st, 0.0) + max((t1 - t0).total_seconds(), 0.0)
        base["duration_seconds"] = durations
        if base["kind"] == "binary":
            first_on: dict[str, str] = {}
            last_off: dict[str, str] = {}
            for p in points:
                day = p["t"].astimezone(timezone.utc).date().isoformat()
                if p["state"] == "on" and day not in first_on:
                    first_on[day] = _iso(p["t"])
                if p["state"] == "off":
                    last_off[day] = _iso(p["t"])
            base["daily_first_on"] = first_on
            base["daily_last_off"] = last_off
        return base

    @staticmethod
    def _time_weighted_mean(segments: list[tuple[datetime, datetime, str]]) -> float | None:
        """状態が続いた時間で重み付けした平均。

        unavailable / unknown の区間は重みから除外する（その割合は quality 側で報告）。
        数値として解釈できる区間の合計時間が 0 なら None。
        """
        weighted = 0.0
        total_dur = 0.0
        for t0, t1, st in segments:
            if st in UNAVAILABLE:
                continue
            try:
                v = float(st)
            except ValueError:
                continue
            dur = max((t1 - t0).total_seconds(), 0.0)
            weighted += v * dur
            total_dur += dur
        return (weighted / total_dur) if total_dur > 0 else None

    @staticmethod
    def _numeric_buckets(points: list[dict], segments: list[tuple[datetime, datetime, str]],
                         start: datetime, end: datetime,
                         bucket_seconds: int) -> list[dict[str, Any]]:
        """バケット別の数値集計。mean はバケット内点ベース、time_weighted_mean は継続時間加重。"""
        out: list[dict[str, Any]] = []
        first_key = int(start.timestamp()) // bucket_seconds
        last_key = int(end.timestamp()) // bucket_seconds
        for key in range(first_key, last_key + 1):
            b0 = max(datetime.fromtimestamp(key * bucket_seconds, tz=timezone.utc), start)
            b1 = min(datetime.fromtimestamp((key + 1) * bucket_seconds, tz=timezone.utc), end)
            if b1 <= b0:
                continue
            point_vals: list[float] = []
            for p in points:
                if b0 <= p["t"] < b1 and p["state"] not in UNAVAILABLE:
                    try:
                        point_vals.append(float(p["state"]))
                    except ValueError:
                        pass
            weighted = 0.0
            dur_total = 0.0
            held_vals: list[float] = []
            for t0, t1, st in segments:
                lo, hi = max(t0, b0), min(t1, b1)
                if hi <= lo or st in UNAVAILABLE:
                    continue
                try:
                    v = float(st)
                except ValueError:
                    continue
                dur = (hi - lo).total_seconds()
                weighted += v * dur
                dur_total += dur
                held_vals.append(v)
            if not point_vals and not held_vals:
                continue
            ref = point_vals if point_vals else held_vals
            out.append({
                "start": _iso(b0),
                "mean": (sum(point_vals) / len(point_vals)) if point_vals
                        else (weighted / dur_total if dur_total else None),
                "time_weighted_mean": (weighted / dur_total) if dur_total > 0 else None,
                "min": min(ref),
                "max": max(ref),
            })
        return out

    @staticmethod
    def _below_threshold(segments: list[tuple[datetime, datetime, str]],
                         threshold: float) -> dict[str, Any]:
        total = 0.0
        covered = 0.0
        intervals: list[dict[str, str]] = []
        open_start: datetime | None = None
        last_end: datetime | None = None
        for t0, t1, st in segments:
            dur = max((t1 - t0).total_seconds(), 0.0)
            try:
                v = float(st)
                is_numeric = st not in UNAVAILABLE
            except ValueError:
                v, is_numeric = 0.0, False
            if is_numeric:
                covered += dur
            below = is_numeric and v < threshold
            if below:
                total += dur
                if open_start is None:
                    open_start = t0
                last_end = t1
            elif open_start is not None:
                intervals.append({"start": _iso(open_start), "end": _iso(last_end)})
                open_start = None
        if open_start is not None:
            intervals.append({"start": _iso(open_start), "end": _iso(last_end)})
        truncated = len(intervals) > MAX_THRESHOLD_INTERVALS
        if truncated:
            intervals = intervals[:MAX_THRESHOLD_INTERVALS]
        return {"threshold": threshold, "below_seconds": total,
                "below_fraction": (total / covered) if covered > 0 else 0.0,
                "intervals": intervals, "intervals_truncated": truncated}

    @staticmethod
    def _spikes(points: list[dict], values: list[float]) -> list[dict[str, Any]]:
        """単点スパイク: 前後が互いに近いのに、その点だけが大きく外れている点。

        判定幅 delta = max(4 × 連続変化量の中央値, 値域の 5%)。
        前後の差が delta 未満で、両隣との差がどちらも delta 以上の点だけを報告する。
        """
        numeric_points = [p for p in points if p["state"] not in UNAVAILABLE]
        vals: list[float] = []
        for p in numeric_points:
            try:
                vals.append(float(p["state"]))
            except ValueError:
                return []
        if len(vals) < 3:
            return []
        steps = [abs(b - a) for a, b in zip(vals, vals[1:])]
        med_step = statistics.median(steps) if steps else 0.0
        delta = max(4 * med_step, 0.05 * (max(vals) - min(vals)))
        if delta <= 0:
            return []
        out = []
        for i in range(1, len(vals) - 1):
            if (abs(vals[i] - vals[i - 1]) >= delta and abs(vals[i + 1] - vals[i]) >= delta
                    and abs(vals[i + 1] - vals[i - 1]) < delta):
                out.append({"timestamp": _iso(numeric_points[i]["t"]), "value": vals[i]})
        return out

    @staticmethod
    def _quality(points: list[dict], start: datetime, end: datetime,
                 bucket_seconds: int) -> dict[str, Any]:
        window_s = max((end - start).total_seconds(), 0.0)
        if not points:
            return {"longest_gap_seconds": window_s, "unavailable_share": 0.0,
                    "frozen": False, "frozen_seconds": 0.0}
        gaps = [points[0]["t"] - start] + \
               [b["t"] - a["t"] for a, b in zip(points, points[1:])] + \
               [end - points[-1]["t"]]
        longest_gap = max(g.total_seconds() for g in gaps)
        unavail = 0.0
        frozen_run = 0.0
        run = 0.0
        prev_state: str | None = None
        for i, p in enumerate(points):
            seg_end = points[i + 1]["t"] if i + 1 < len(points) else end
            dur = max((seg_end - p["t"]).total_seconds(), 0.0)
            if p["state"] in UNAVAILABLE:
                unavail += dur
            if p["state"] == prev_state:
                run += dur
            else:
                run = dur
                prev_state = p["state"]
            frozen_run = max(frozen_run, run)
        # フリーズ判定: 同一値が「2 バケット分」かつ「窓の 50%」以上続いたら固着の疑い。
        freeze_threshold = max(2 * bucket_seconds, 0.5 * window_s)
        return {"longest_gap_seconds": longest_gap,
                "unavailable_share": (unavail / window_s) if window_s else 0.0,
                "frozen": frozen_run >= freeze_threshold and window_s > 0,
                "frozen_seconds": frozen_run}

    # ---- raw 掘り下げ ------------------------------------------------------
    async def get_history(self, entity_ids: list[str], start_s: str, end_s: str,
                          granularity: str = "raw") -> dict[str, Any]:
        if granularity not in GRANULARITIES:
            return {"entities": [], "errors": [{"code": "invalid_granularity",
                                                "message": f"granularity は {sorted(GRANULARITIES)} のいずれかです"}]}
        if not entity_ids or len(entity_ids) > self._s.history_max_entities:
            return {"entities": [], "errors": [{"code": "invalid_entities",
                                                "message": f"entity_ids は 1〜{self._s.history_max_entities} 件です（history_max_entities）"}]}
        start, end = parse_iso(start_s), parse_iso(end_s)
        if start is None or end is None or end <= start:
            return {"entities": [], "errors": [{"code": "invalid_window",
                                                "message": "start / end は ISO 時刻で、end は start より後です"}]}
        max_window = timedelta(days=self._s.history_max_days)
        clamped = (end - start) > max_window
        if clamped:
            start = end - max_window
        ok, errors = self._gate(entity_ids, need_full=True)
        out: list[dict[str, Any]] = []
        counts: dict[str, int] = {}
        bucket_s = GRANULARITIES[granularity]
        for eid, entry in ok.items():
            try:
                points, fetch_info = await self._fetch(entry, start, end)
            except HAError as e:
                errors.append({"entity_id": eid, "code": "ha_error", "message": str(e)})
                continue
            rows = self._rows(eid, points, bucket_s)
            truncated = len(rows) > self._s.history_max_points
            if truncated:
                rows = rows[: self._s.history_max_points]
            counts[eid] = len(rows)
            out.append({"entity_id": eid, "source": SOURCE, "points": rows,
                        "truncated": truncated, **fetch_info})
        self._audit.write("get_entity_history", None, "ok",
                          detail={"entity_ids": list(entity_ids),
                                  "start": _iso(start), "end": _iso(end),
                                  "granularity": granularity, "points": counts})
        return {"source": SOURCE,
                "window": {"start": _iso(start), "end": _iso(end),
                           "window_clamped": clamped},
                "entities": out, "errors": errors}

    @staticmethod
    def _rows(eid: str, points: list[dict], bucket_s: int | None) -> list[dict[str, Any]]:
        domain = eid.split(".", 1)[0]
        masked = domain == "input_text"

        def row(t: datetime, p: dict) -> dict[str, Any]:
            r: dict[str, Any] = {"t": _iso(t), "state": MASKED if masked else p["state"]}
            if p["attributes"] and not masked:
                r["attributes"] = p["attributes"]
            return r

        if bucket_s is None:
            return [row(p["t"], p) for p in points]
        # バケット内の最後の点を、そのバケット開始時刻で代表させる。
        by_bucket: dict[int, dict] = {}
        for p in points:
            key = int(p["t"].timestamp()) // bucket_s
            by_bucket[key] = p
        return [row(datetime.fromtimestamp(k * bucket_s, tz=timezone.utc), by_bucket[k])
                for k in sorted(by_bucket)]
