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

処理量の上限: 1回の呼び出しの entity 数は history_max_entities で縛る。
取得は最大24時間のチャンクに分割して行い（v0.6.2）、チャンクを足すたびに
累積点数を数え、history_max_fetch_points を超えた時点で残りのチャンクの
取得を中止して entity 単位の history_too_dense エラーにする。切り捨てた
部分データで集計・返却は絶対にしない（部分集計が全期間の値に見える事故を
防ぐため）。超過の見込み量は最大で「上限を超えたチャンク1回分」まで。
history_max_fetch_points はチャンク分割取得の過程で効く処理上限であり、
単一の HA 応答サイズそのものの保証ではない。
v0.6.3（再々監査対応）: 密なチャンク（上限の 1/4 超の点を返したチャンク）が
あれば残りの窓のチャンク幅を半分にする（最小1時間）。超過の見込み量は
減るが、単一チャンクの応答サイズはそのチャンク幅内の HA 側の密度次第で
あり、厳密な保証にはならない。重複排除はチャンクの継ぎ目だけに限定する
（同一チャンク内の同一 (時刻, state) 点は、属性更新などの別イベントとして
保持する）。hours_back は有限な実数でなければ invalid_window エラーにする
（NaN / ±inf はクランプではなく拒否）。
数値集計の mean / median は点ベース（記録された変化点が等しく重みを持つ）。
継続時間で重み付けした平均は time_weighted_mean として別に返す。
"""
from __future__ import annotations

import logging
import math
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
MAX_THRESHOLDS = 5
FETCH_CHUNK = timedelta(hours=24)
MIN_FETCH_CHUNK = timedelta(hours=1)


class HistoryTooDenseError(Exception):
    """チャンク取得の途中で累積点数が処理上限を超えた（部分集計はしない）。"""

    def __init__(self, cap: int, seen_points: int):
        super().__init__(
            f"履歴が密です: {seen_points} 点で上限 {cap} 点を超えました")
        self.cap = cap
        self.seen_points = seen_points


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


def _finite_hours(hours_back: Any) -> float | None:
    """hours_back が実数（bool 除外）かつ有限なら float、そうでなければ None。

    NaN は timedelta 計算で例外になり、+inf はクランプで黙って最大期間に
    化けてしまうため、どちらも呼び出し側で invalid_window として拒否する。
    """
    if isinstance(hours_back, bool) or not isinstance(hours_back, (int, float)):
        return None
    value = float(hours_back)
    return value if math.isfinite(value) else None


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
    @staticmethod
    def _normalize(raw: list[dict], allowed_attrs: tuple[str, ...],
                   ) -> list[dict[str, Any]]:
        """HA の生エントリを {t, state, attributes} の点に正規化し時刻順にする。"""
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
        return points

    async def _fetch(self, entry: AllowEntry, start: datetime, end: datetime,
                     ) -> list[dict[str, Any]]:
        """正規化した点列 [{t: datetime, state: str, attributes: dict}] を時刻順で返す。

        属性はカタログの history.attributes に列挙されたキーだけに絞る。
        input_text は属性を一切付けない（状態値のマスクと同方針）。

        チャンク取得（v0.6.2、再監査対応）: 窓を最大24時間のチャンクに分け、
        チャンクごとに取得して累積する。累積点数が history_max_fetch_points を
        超えた時点で残りのチャンクは取得せず HistoryTooDenseError を送出する
        （呼び出し側は entity 単位の history_too_dense エラーにする）。
        切り捨てた部分データで集計・返却はしない。
        チャンク境界は HA API が両端 inclusive のため、境界上の点が重複し得る。
        重複排除は継ぎ目だけに限定する（v0.6.3）: 新しいチャンクの先頭点が
        直前チャンクまでの最後の点と (timestamp, state) が同一なら、それは
        境界点の二重取得として落とす。それ以外の同一 (timestamp, state) 点
        （同一チャンク内の繰り返し属性更新など）は別イベントとして保持する。
        適応的縮小（v0.6.3）: あるチャンクが上限の 1/4 超の点を返したら、
        残りの窓のチャンク幅を半分にする（最小1時間）。超過の見込み量は
        減るが、単一チャンクの応答サイズはそのチャンク幅内の HA 側密度次第
        であり、厳密な保証にはならない。
        """
        domain = entry.entity_id.split(".", 1)[0]
        allowed_attrs: tuple[str, ...] = () if domain == "input_text" else entry.history_attributes
        cap = self._s.history_max_fetch_points
        points: list[dict[str, Any]] = []
        chunk_span = FETCH_CHUNK
        chunk_start = start
        while chunk_start < end:
            chunk_end = min(chunk_start + chunk_span, end)
            raw = await self._ha.get_history(_iso(chunk_start), _iso(chunk_end),
                                             entry.entity_id,
                                             minimal=not allowed_attrs)
            new_points = self._normalize(raw, allowed_attrs)
            if points:
                last_key = (points[-1]["t"], points[-1]["state"])
                while new_points and (new_points[0]["t"], new_points[0]["state"]) == last_key:
                    new_points.pop(0)
            points.extend(new_points)
            if len(points) > cap:
                raise HistoryTooDenseError(cap, len(points))
            if len(new_points) > cap / 4 and chunk_span > MIN_FETCH_CHUNK:
                chunk_span = max(chunk_span / 2, MIN_FETCH_CHUNK)
            chunk_start = chunk_end
        points.sort(key=lambda p: p["t"])
        return points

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
        if thresholds is not None:
            bad = (not isinstance(thresholds, list)
                   or len(thresholds) > MAX_THRESHOLDS
                   or any(isinstance(t, bool) or not isinstance(t, (int, float))
                          or not math.isfinite(t) for t in thresholds))
            if bad:
                return {"entities": [], "errors": [{"code": "invalid_thresholds",
                                                    "message": f"thresholds は最大 {MAX_THRESHOLDS} 件の有限な数値です"}]}
        if not entity_ids or len(entity_ids) > self._s.history_max_entities:
            return {"entities": [], "errors": [{"code": "invalid_entities",
                                                "message": f"entity_ids は 1〜{self._s.history_max_entities} 件です（history_max_entities）"}]}
        hours_value = _finite_hours(hours_back)
        if hours_value is None:
            return {"entities": [], "errors": [{"code": "invalid_window",
                                                "message": "hours_back は有限な数値です"
                                                           "（NaN・無限大・数値でない値は受け付けません）"}]}
        max_hours = self._s.history_max_days * 24
        clamped = hours_value > max_hours
        hours = min(max(hours_value, 0), max_hours)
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
                points = await self._fetch(entry, start, end)
            except HistoryTooDenseError as e:
                errors.append({"entity_id": eid, "code": "history_too_dense",
                               "message": "履歴が密すぎるため集計しませんでした"
                                          "（部分データでの集計はしません）。"
                                          "期間を短くするか history_max_fetch_points を上げてください",
                               "cap": e.cap, "seen_points": e.seen_points})
                continue
            except HAError as e:
                errors.append({"entity_id": eid, "code": "ha_error", "message": str(e)})
                continue
            counts[eid] = len(points)
            ent = self._summarize_entity(eid, points, start, end,
                                         BUCKETS[bucket], thresholds or [])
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
        """バケット別の数値集計（単一パス、v0.6.2 で再監査対応）。

        点と保持区間をそれぞれ1回だけ走査し、バケット境界で区間を分割しながら
        バケット別アキュムレータ（点の count/sum、時間加重の sum/継続時間、
        min/max）へ配る。バケットごとに全点・全区間を再走査しない。
        mean はバケット内点ベース、time_weighted_mean は継続時間加重。
        min / max はバケットに重なった保持区間から求める。したがってバケット
        開始時点で継続中だった値（バケット内に変化点が無くても）や、バケット
        内で保持された全ての値が極値の候補になる。変化点の値自体も、その瞬間
        に保持される値として min / max に含める。
        """
        acc: dict[int, dict[str, Any]] = {}

        def acc_for(key: int) -> dict[str, Any]:
            return acc.setdefault(key, {"count": 0, "sum": 0.0, "wsum": 0.0,
                                        "wdur": 0.0, "min": None, "max": None})

        def add_extreme(a: dict[str, Any], v: float) -> None:
            a["min"] = v if a["min"] is None else min(a["min"], v)
            a["max"] = v if a["max"] is None else max(a["max"], v)

        for p in points:
            if p["state"] in UNAVAILABLE:
                continue
            try:
                v = float(p["state"])
            except ValueError:
                continue
            a = acc_for(int(p["t"].timestamp()) // bucket_seconds)
            a["count"] += 1
            a["sum"] += v
            add_extreme(a, v)
        for t0, t1, st in segments:
            if st in UNAVAILABLE:
                continue
            try:
                v = float(st)
            except ValueError:
                continue
            cur = t0
            while cur < t1:
                key = int(cur.timestamp()) // bucket_seconds
                bend = datetime.fromtimestamp((key + 1) * bucket_seconds,
                                              tz=timezone.utc)
                seg_end = min(t1, bend)
                dur = (seg_end - cur).total_seconds()
                if dur > 0:
                    a = acc_for(key)
                    a["wsum"] += v * dur
                    a["wdur"] += dur
                    add_extreme(a, v)
                cur = seg_end
        out: list[dict[str, Any]] = []
        for key in sorted(acc):
            b0 = max(datetime.fromtimestamp(key * bucket_seconds, tz=timezone.utc), start)
            b1 = min(datetime.fromtimestamp((key + 1) * bucket_seconds, tz=timezone.utc), end)
            if b1 <= b0:
                continue
            a = acc[key]
            if not a["count"] and not a["wdur"]:
                continue
            out.append({
                "start": _iso(b0),
                "mean": (a["sum"] / a["count"]) if a["count"]
                        else (a["wsum"] / a["wdur"] if a["wdur"] else None),
                "time_weighted_mean": (a["wsum"] / a["wdur"]) if a["wdur"] > 0 else None,
                "min": a["min"],
                "max": a["max"],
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
                points = await self._fetch(entry, start, end)
            except HistoryTooDenseError as e:
                errors.append({"entity_id": eid, "code": "history_too_dense",
                               "message": "履歴が密すぎるため返しませんでした"
                                          "（部分データは返しません）。"
                                          "期間を短くするか history_max_fetch_points を上げてください",
                               "cap": e.cap, "seen_points": e.seen_points})
                continue
            except HAError as e:
                errors.append({"entity_id": eid, "code": "ha_error", "message": str(e)})
                continue
            rows = self._rows(eid, points, bucket_s)
            truncated = len(rows) > self._s.history_max_points
            if truncated:
                rows = rows[: self._s.history_max_points]
            counts[eid] = len(rows)
            out.append({"entity_id": eid, "source": SOURCE, "points": rows,
                        "truncated": truncated})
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
