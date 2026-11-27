"""履歴（証拠レイヤー、v0.6.0）のテスト。

- カタログの history.level 解析（未指定→off、不正→off）
- history_enabled によるツール公開の段階開放
- entity 単位の拒否理由（not_in_catalog / history_not_enabled / summary_only）
- 集計の計算（数値・閾値区間・バイナリ）、フリーズ／単点スパイク検出
- input_text のマスク、raw のレベルゲート、間引き、点数上限、期間クランプ
- 監査にはメタデータだけが残り、値が残らないこと
"""
import json
from dataclasses import replace
from datetime import datetime, timedelta, timezone

import pytest

from app.config import ConfigError, load_settings
from app.main import build_services
from app.tools import build_mcp
from tests.conftest import FakeHelperCollection

pytestmark = pytest.mark.anyio

CATALOG = """
entities:
  - entity_id: sensor.living_temp
    history: {level: full}
  - entity_id: binary_sensor.living_presence
    history: {level: summary}
  - entity_id: light.living_ceiling
  - entity_id: input_text.muse_note
    history: {level: full}
"""

HISTORY_TOOLS = {"summarize_entity_history", "get_entity_history"}


def _build(settings, ha, fake, **over):
    s = replace(settings, history_enabled=True, **over)
    return build_services(s, ha, helper_collection=FakeHelperCollection(fake)), s


@pytest.fixture
def hist_svc(settings, ha, fake):
    settings.catalog_path.write_text(CATALOG, encoding="utf-8")
    return _build(settings, ha, fake)


def seed(fake, eid, start, step_seconds, values, attributes=None):
    fake.history_data[eid] = [
        {"state": str(v),
         "last_changed": (start + timedelta(seconds=step_seconds * i)).isoformat(),
         **({"attributes": attributes} if attributes else {})}
        for i, v in enumerate(values)
    ]


def by_id(result):
    return {e["entity_id"]: e for e in result["entities"]}


def err_codes(result):
    return {e["entity_id"]: e["code"] for e in result["errors"] if "entity_id" in e}


# ------------------------------------------------------------------ カタログ解析
async def test_catalog_history_levels(hist_svc):
    svc, _ = hist_svc
    allow = svc.catalog.allowlist()
    assert allow["sensor.living_temp"].history_level == "full"
    assert allow["binary_sensor.living_presence"].history_level == "summary"
    assert allow["light.living_ceiling"].history_level == "off"  # 未指定は off


async def test_catalog_history_level_in_get_catalog(hist_svc, fake):
    svc, _ = hist_svc
    fake.states["input_text.muse_note"] = {"state": "x", "attributes": {}}
    r = await svc.catalog.get_catalog()
    by = {e["entity_id"]: e for e in r["entities"]}
    assert by["sensor.living_temp"]["history_level"] == "full"
    assert by["light.living_ceiling"]["history_level"] == "off"


async def test_catalog_invalid_history_falls_back_to_off(hist_svc, settings):
    svc, _ = hist_svc
    settings.catalog_path.write_text(
        "entities:\n"
        "  - entity_id: sensor.living_temp\n"
        "    history: {level: banana}\n"
        "  - entity_id: light.living_ceiling\n"
        "    history: yes\n",
        encoding="utf-8")
    allow = svc.catalog.allowlist()
    assert allow["sensor.living_temp"].history_level == "off"
    assert allow["light.living_ceiling"].history_level == "off"


async def test_catalog_history_attributes_parsed(hist_svc, settings):
    svc, _ = hist_svc
    settings.catalog_path.write_text(
        "entities:\n"
        "  - entity_id: sensor.living_temp\n"
        "    history: {level: full, attributes: [unit_of_measurement]}\n",
        encoding="utf-8")
    entry = svc.catalog.allowlist()["sensor.living_temp"]
    assert entry.history_attributes == ("unit_of_measurement",)


# ------------------------------------------------------------------ 設定と公開面
def test_history_config_defaults_and_env(tmp_path):
    base = {"HA_URL": "http://h:8123", "HA_TOKEN": "x" * 20}
    s = load_settings(base, tmp_path / "none.json")
    assert s.history_enabled is False
    assert s.history_max_days == 7
    assert s.history_max_points == 2000
    s = load_settings({**base, "HISTORY_ENABLED": "true", "HISTORY_MAX_DAYS": "3",
                       "HISTORY_MAX_POINTS": "50"}, tmp_path / "none.json")
    assert s.history_enabled is True
    assert s.history_max_days == 3
    assert s.history_max_points == 50
    with pytest.raises(ConfigError):
        load_settings({**base, "HISTORY_MAX_DAYS": "0"}, tmp_path / "none.json")


async def test_history_tools_gated_by_flag(settings, svc, hist_svc):
    names_off = {t.name for t in await build_mcp(settings, svc).list_tools()}
    assert not (HISTORY_TOOLS & names_off)
    hsvc, hs = hist_svc
    names_on = {t.name for t in await build_mcp(hs, hsvc).list_tools()}
    assert HISTORY_TOOLS <= names_on


# ------------------------------------------------------------------ 拒否理由
async def test_summarize_denial_reasons(hist_svc, fake):
    svc, _ = hist_svc
    seed(fake, "binary_sensor.living_presence", datetime.now(timezone.utc) - timedelta(hours=2),
         3600, ["on", "off", "on"])
    r = await svc.history.summarize(
        ["sensor.unknown_thing", "light.living_ceiling", "binary_sensor.living_presence"],
        hours_back=3)
    codes = err_codes(r)
    assert codes["sensor.unknown_thing"] == "not_in_catalog"
    assert codes["light.living_ceiling"] == "history_not_enabled"
    assert "binary_sensor.living_presence" in by_id(r)  # 他の entity は失敗させない


async def test_get_history_level_gating(hist_svc, fake):
    svc, _ = hist_svc
    now = datetime.now(timezone.utc)
    r = await svc.history.get_history(
        ["binary_sensor.living_presence", "light.living_ceiling", "sensor.nope"],
        (now - timedelta(hours=1)).isoformat(), now.isoformat())
    codes = err_codes(r)
    assert codes["binary_sensor.living_presence"] == "summary_only"
    assert codes["light.living_ceiling"] == "history_not_enabled"
    assert codes["sensor.nope"] == "not_in_catalog"
    assert r["entities"] == []


# ------------------------------------------------------------------ 集計
async def test_numeric_summary_and_threshold(hist_svc, fake):
    svc, _ = hist_svc
    base = datetime.now(timezone.utc) - timedelta(hours=2, minutes=30)
    seed(fake, "sensor.living_temp", base, 3600, [10, 20, 30])
    r = await svc.history.summarize(["sensor.living_temp"], hours_back=3, thresholds=[17.0])
    e = by_id(r)["sensor.living_temp"]
    assert e["kind"] == "numeric"
    assert e["count"] == 3 and e["min"] == 10 and e["max"] == 30
    assert e["mean"] == 20 and e["median"] == 20
    assert e["first"] == 10 and e["last"] == 30
    th = e["thresholds"][0]
    assert th["threshold"] == 17.0
    assert th["below_seconds"] == pytest.approx(3600, abs=5)
    assert len(th["intervals"]) == 1
    assert e["quality"]["frozen"] is False


async def test_binary_summary(hist_svc, fake):
    svc, _ = hist_svc
    base = datetime.now(timezone.utc) - timedelta(hours=2, minutes=30)
    seed(fake, "binary_sensor.living_presence", base, 3600, ["on", "off", "on"])
    r = await svc.history.summarize(["binary_sensor.living_presence"], hours_back=3)
    e = by_id(r)["binary_sensor.living_presence"]
    assert e["kind"] == "binary"
    assert e["transitions"] == 2
    assert e["duration_seconds"]["on"] == pytest.approx(5400, abs=10)
    assert e["duration_seconds"]["off"] == pytest.approx(3600, abs=10)
    assert e["daily_first_on"]  # 日ごとの初回 on がある


async def test_freeze_detection(hist_svc, fake):
    svc, _ = hist_svc
    base = datetime.now(timezone.utc) - timedelta(hours=71, minutes=30)
    seed(fake, "sensor.living_temp", base, 3600, [21.0] * 72)
    r = await svc.history.summarize(["sensor.living_temp"], hours_back=72, bucket="1h")
    e = by_id(r)["sensor.living_temp"]
    assert e["quality"]["frozen"] is True
    assert e["quality"]["frozen_seconds"] >= 71 * 3600


async def test_spike_detection(hist_svc, fake):
    svc, _ = hist_svc
    base = datetime.now(timezone.utc) - timedelta(hours=2, minutes=45)
    seed(fake, "sensor.living_temp", base, 1800, [20, 20.5, 20, 0, 20.5, 20, 20.5])
    r = await svc.history.summarize(["sensor.living_temp"], hours_back=3)
    e = by_id(r)["sensor.living_temp"]
    assert len(e["spikes"]) == 1
    assert e["spikes"][0]["value"] == 0


# ------------------------------------------------------------------ マスク
async def test_input_text_masked_everywhere(hist_svc, fake):
    svc, _ = hist_svc
    now = datetime.now(timezone.utc)
    seed(fake, "input_text.muse_note", now - timedelta(hours=2, minutes=30), 3600,
         ["top-secret-1", "top-secret-2", "top-secret-1"])
    r = await svc.history.summarize(["input_text.muse_note"], hours_back=3)
    dumped = json.dumps(r, ensure_ascii=False)
    assert "top-secret" not in dumped
    e = by_id(r)["input_text.muse_note"]
    assert e["kind"] == "masked" and e["transitions"] == 2
    r2 = await svc.history.get_history(
        ["input_text.muse_note"], (now - timedelta(hours=3)).isoformat(), now.isoformat())
    dumped2 = json.dumps(r2, ensure_ascii=False)
    assert "top-secret" not in dumped2
    pts = by_id(r2)["input_text.muse_note"]["points"]
    assert pts and all(p["state"] == "***" for p in pts)


# ------------------------------------------------------------------ raw 履歴
async def test_get_history_raw_and_attributes(hist_svc, settings, fake):
    svc, _ = hist_svc
    now = datetime.now(timezone.utc)
    seed(fake, "sensor.living_temp", now - timedelta(hours=2), 3600, [20, 21],
         attributes={"unit_of_measurement": "°C", "internal_id": 42})
    start, end = (now - timedelta(hours=3)).isoformat(), now.isoformat()
    r = await svc.history.get_history(["sensor.living_temp"], start, end)
    pts = by_id(r)["sensor.living_temp"]["points"]
    assert [p["state"] for p in pts] == ["20", "21"]
    assert all("attributes" not in p for p in pts)  # 許可が無ければ属性は付かない
    # カタログで属性を許可すると、そのキーだけが付く
    settings.catalog_path.write_text(
        "entities:\n  - entity_id: sensor.living_temp\n"
        "    history: {level: full, attributes: [unit_of_measurement]}\n",
        encoding="utf-8")
    r = await svc.history.get_history(["sensor.living_temp"], start, end)
    pts = by_id(r)["sensor.living_temp"]["points"]
    assert pts[0]["attributes"] == {"unit_of_measurement": "°C"}


async def test_get_history_downsampling(hist_svc, fake):
    svc, _ = hist_svc
    now = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0)
    start = now - timedelta(hours=2)
    seed(fake, "sensor.living_temp", start, 600, list(range(13)))  # 10分間隔・13点
    r = await svc.history.get_history(
        ["sensor.living_temp"], start.isoformat(), now.isoformat(), granularity="1h")
    pts = by_id(r)["sensor.living_temp"]["points"]
    assert len(pts) == 3  # 1時間バケット × 3
    assert pts[0]["state"] == "5"   # バケット内の最後の点
    assert pts[1]["state"] == "11"
    assert pts[2]["state"] == "12"


async def test_get_history_point_cap(settings, ha, fake):
    settings.catalog_path.write_text(CATALOG, encoding="utf-8")
    svc, _ = _build(settings, ha, fake, history_max_points=3)
    now = datetime.now(timezone.utc)
    seed(fake, "sensor.living_temp", now - timedelta(hours=2), 600, list(range(10)))
    r = await svc.history.get_history(
        ["sensor.living_temp"], (now - timedelta(hours=3)).isoformat(), now.isoformat())
    e = by_id(r)["sensor.living_temp"]
    assert len(e["points"]) == 3
    assert e["truncated"] is True


async def test_window_clamping(hist_svc, fake):
    svc, s = hist_svc
    r = await svc.history.summarize(["sensor.living_temp"], hours_back=24 * 30)
    assert r["window"]["window_clamped"] is True
    assert r["window"]["hours"] == s.history_max_days * 24
    now = datetime.now(timezone.utc)
    r2 = await svc.history.get_history(
        ["sensor.living_temp"], (now - timedelta(days=30)).isoformat(), now.isoformat())
    assert r2["window"]["window_clamped"] is True
    start = datetime.fromisoformat(r2["window"]["start"])
    assert (now - start) == pytest.approx(timedelta(days=s.history_max_days),
                                           abs=timedelta(seconds=2))


# ------------------------------------------------------------------ v0.6.1 監査対応
async def test_entities_per_call_cap(settings, ha, fake):
    settings.catalog_path.write_text(CATALOG, encoding="utf-8")
    svc, _ = _build(settings, ha, fake, history_max_entities=2)
    r = await svc.history.summarize(
        ["sensor.living_temp", "binary_sensor.living_presence", "light.living_ceiling"],
        hours_back=3)
    assert r["entities"] == []
    assert r["errors"][0]["code"] == "invalid_entities"
    now = datetime.now(timezone.utc)
    r2 = await svc.history.get_history(
        ["sensor.living_temp", "binary_sensor.living_presence", "light.living_ceiling"],
        (now - timedelta(hours=1)).isoformat(), now.isoformat())
    assert r2["entities"] == []
    assert r2["errors"][0]["code"] == "invalid_entities"


async def test_too_dense_rejected_both_tools(settings, ha, fake):
    """上限超過は切り捨て集計ではなく history_too_dense エラー（v0.6.2）。"""
    settings.catalog_path.write_text(CATALOG, encoding="utf-8")
    svc, _ = _build(settings, ha, fake, history_max_fetch_points=4)
    now = datetime.now(timezone.utc)
    seed(fake, "sensor.living_temp", now - timedelta(hours=2), 600, list(range(10)))
    r = await svc.history.summarize(["sensor.living_temp"], hours_back=3)
    assert by_id(r) == {}  # 部分データで集計しない
    err = [e for e in r["errors"] if e.get("entity_id") == "sensor.living_temp"][0]
    assert err["code"] == "history_too_dense"
    assert err["cap"] == 4 and err["seen_points"] == 10
    r2 = await svc.history.get_history(
        ["sensor.living_temp"], (now - timedelta(hours=3)).isoformat(), now.isoformat())
    assert by_id(r2) == {}  # 部分データは返さない
    err2 = [e for e in r2["errors"] if e.get("entity_id") == "sensor.living_temp"][0]
    assert err2["code"] == "history_too_dense"
    assert err2["cap"] == 4 and err2["seen_points"] == 10


async def test_too_dense_stops_fetching_further_chunks(settings, ha, fake):
    """上限を超えたら残りのチャンクは取得しない（先頭チャンクで打ち止め）。"""
    settings.catalog_path.write_text(CATALOG, encoding="utf-8")
    svc, _ = _build(settings, ha, fake, history_max_fetch_points=100)
    now = datetime.now(timezone.utc)
    # 72時間窓のうち最初の24時間チャンクだけで上限を超える密度にする
    seed(fake, "sensor.living_temp", now - timedelta(hours=71), 60,
         list(range(2000)))
    fake.calls.clear()
    r = await svc.history.summarize(["sensor.living_temp"], hours_back=72)
    err = [e for e in r["errors"] if e.get("entity_id") == "sensor.living_temp"][0]
    assert err["code"] == "history_too_dense"
    history_calls = [c for c in fake.calls if c[1].startswith("history/period")]
    assert len(history_calls) == 1  # 2つ目以降のチャンクは取りに行っていない


async def test_chunk_boundary_point_not_duplicated(hist_svc, fake):
    """チャンク境界（開始+24h）上の点は、両端 inclusive でも1回だけ数える。"""
    svc, _ = hist_svc
    start = datetime.now(timezone.utc).replace(microsecond=0) - timedelta(hours=48)
    end = start + timedelta(hours=48)
    seam = start + timedelta(hours=24)
    fake.history_data["sensor.living_temp"] = [
        {"state": "10", "last_changed": start.isoformat()},
        {"state": "20", "last_changed": seam.isoformat()},   # 境界上の点
        {"state": "30", "last_changed": (seam + timedelta(hours=12)).isoformat()},
        {"state": "40", "last_changed": (end - timedelta(hours=1)).isoformat()},
    ]
    r = await svc.history.get_history(
        ["sensor.living_temp"], start.isoformat(), end.isoformat())
    pts = by_id(r)["sensor.living_temp"]["points"]
    assert [p["state"] for p in pts] == ["10", "20", "30", "40"]  # 20 が重複しない
    times = [p["t"] for p in pts]
    assert times == sorted(times)  # 時系列順が保たれる


async def test_identical_points_within_chunk_preserved(hist_svc, fake):
    """同一チャンク内の同一 (時刻, state) 点は別イベントとして保持する（v0.6.3）。

    重複排除はチャンクの継ぎ目だけが対象。属性更新などで同じ state が
    同じ時刻に2回記録されても、片方を落としてはいけない。
    """
    svc, _ = hist_svc
    now = datetime.now(timezone.utc).replace(microsecond=0)
    t = (now - timedelta(hours=1)).isoformat()
    fake.history_data["sensor.living_temp"] = [
        {"state": "20", "last_changed": t},
        {"state": "20", "last_changed": t},  # 同一時刻・同一 state の別イベント
        {"state": "21", "last_changed": (now - timedelta(minutes=30)).isoformat()},
    ]
    r = await svc.history.get_history(
        ["sensor.living_temp"], (now - timedelta(hours=2)).isoformat(), now.isoformat())
    pts = by_id(r)["sensor.living_temp"]["points"]
    assert [p["state"] for p in pts] == ["20", "20", "21"]  # 両方残る


async def test_adaptive_chunk_shrink_after_dense_chunk(settings, ha, fake):
    """密なチャンクの後はチャンク幅が半分になる（v0.6.3、記録された窓で検証）。"""
    from urllib.parse import unquote
    settings.catalog_path.write_text(CATALOG, encoding="utf-8")
    svc, _ = _build(settings, ha, fake, history_max_fetch_points=400)
    start = datetime.now(timezone.utc).replace(microsecond=0) - timedelta(hours=72)
    end = start + timedelta(hours=72)
    rows = [{"state": str(20 + i % 5),
             "last_changed": (start + timedelta(seconds=576 * i)).isoformat()}
            for i in range(150)]  # 最初の24時間に150点（上限400の1/4超）
    rows += [{"state": "30", "last_changed": (start + timedelta(hours=30)).isoformat()},
             {"state": "31", "last_changed": (start + timedelta(hours=50)).isoformat()},
             {"state": "32", "last_changed": (start + timedelta(hours=70)).isoformat()}]
    fake.history_data["sensor.living_temp"] = rows
    fake.calls.clear()
    r = await svc.history.get_history(
        ["sensor.living_temp"], start.isoformat(), end.isoformat())
    pts = by_id(r)["sensor.living_temp"]["points"]
    assert len(pts) == 153  # 全点が返る（上限未満）
    starts = [datetime.fromisoformat(unquote(c[1][len("history/period/"):]))
              for c in fake.calls if c[1].startswith("history/period")]
    assert len(starts) == 5  # 24h + 12h × 4
    assert starts[1] - starts[0] == timedelta(hours=24)
    assert starts[2] - starts[1] == timedelta(hours=12)  # 縮小が効いている
    assert starts[3] - starts[2] == timedelta(hours=12)
    assert starts[4] - starts[3] == timedelta(hours=12)


async def test_hours_back_must_be_finite(hist_svc, fake):
    """hours_back の NaN / ±inf / 非数値は invalid_window（クランプしない、v0.6.3）。"""
    svc, _ = hist_svc
    base = datetime.now(timezone.utc) - timedelta(hours=1, minutes=30)
    seed(fake, "sensor.living_temp", base, 3600, [10, 20])
    for bad in (float("nan"), float("inf"), float("-inf"), "72", True, None):
        r = await svc.history.summarize(["sensor.living_temp"], hours_back=bad)
        assert r["entities"] == []
        assert r["errors"][0]["code"] == "invalid_window", bad
    r = await svc.history.summarize(["sensor.living_temp"], hours_back=3)
    assert "sensor.living_temp" in by_id(r)  # 有限な数値は通る
    # get_history 側も不正な窓は invalid_window（ISO として解釈できない値）
    now = datetime.now(timezone.utc)
    r2 = await svc.history.get_history(
        ["sensor.living_temp"], "not-a-time", now.isoformat())
    assert r2["errors"][0]["code"] == "invalid_window"


def test_finite_hours_helper():
    from app.history import _finite_hours
    assert _finite_hours(72) == 72.0
    assert _finite_hours(1.5) == 1.5
    assert _finite_hours(float("nan")) is None
    assert _finite_hours(float("inf")) is None
    assert _finite_hours(float("-inf")) is None
    assert _finite_hours("72") is None
    assert _finite_hours(True) is None
    assert _finite_hours(None) is None


async def test_thresholds_validation(hist_svc, fake):
    svc, _ = hist_svc
    base = datetime.now(timezone.utc) - timedelta(hours=1, minutes=30)
    seed(fake, "sensor.living_temp", base, 3600, [10, 20])
    for bad in ([1, 2, 3, 4, 5, 6], [float("nan")], [float("inf")], ["17"], [True]):
        r = await svc.history.summarize(["sensor.living_temp"], hours_back=3,
                                        thresholds=bad)
        assert r["entities"] == []
        assert r["errors"][0]["code"] == "invalid_thresholds", bad
    r = await svc.history.summarize(["sensor.living_temp"], hours_back=3,
                                    thresholds=[5.0, 15.0, 25.0, 35.0, 45.0])
    assert len(by_id(r)["sensor.living_temp"]["thresholds"]) == 5  # 5件までは通る


async def test_bucket_held_value_without_points(hist_svc, fake):
    """バケット内に変化点が無くても、継続中の値がそのバケットの min/max/mean。"""
    svc, _ = hist_svc
    aligned = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0)
    # 窓の前半に1点だけ置き、その値が窓の終わりまで継続する
    seed(fake, "sensor.living_temp", aligned - timedelta(hours=2), 3600, [42])
    r = await svc.history.summarize(["sensor.living_temp"], hours_back=3, bucket="1h")
    buckets = by_id(r)["sensor.living_temp"]["buckets"]
    # 点のあるバケットより後のバケット（点なし）でも 42 が保持値として出る
    later = [b for b in buckets
             if datetime.fromisoformat(b["start"]) > aligned - timedelta(hours=2)]
    assert later, "継続値だけのバケットがあるはず"
    for b in later:
        assert b["min"] == 42 and b["max"] == 42
        assert b["time_weighted_mean"] == pytest.approx(42.0)


async def test_bucket_carried_in_extreme(hist_svc, fake):
    """バケット開始時点の継続値が極値なら min/max に含まれる（従来バグの回帰）。"""
    svc, _ = hist_svc
    aligned = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0)
    # aligned-3h に 100、aligned-1h30m に 5。[-2h,-1h) のバケットは
    # 継続値 100 で始まり途中で 5 に落ちる → max は 100 でなければならない
    fake.history_data["sensor.living_temp"] = [
        {"state": "100", "last_changed": (aligned - timedelta(hours=3)).isoformat()},
        {"state": "5", "last_changed": (aligned - timedelta(hours=1, minutes=30)).isoformat()},
    ]
    r = await svc.history.summarize(["sensor.living_temp"], hours_back=4, bucket="1h")
    buckets = {b["start"]: b for b in by_id(r)["sensor.living_temp"]["buckets"]}
    target = buckets[(aligned - timedelta(hours=2)).isoformat()]
    assert target["max"] == 100
    assert target["min"] == 5


async def test_scale_20000_points_buckets_thresholds(hist_svc, fake):
    """20,000点級でも単一パス集計が完走し、妥当な値を返す（スケール確認）。"""
    svc, _ = hist_svc
    end = datetime.now(timezone.utc)
    start = end - timedelta(hours=72)
    step = timedelta(hours=72) / 20000
    fake.history_data["sensor.living_temp"] = [
        {"state": str(float(i % 97)),
         "last_changed": (start + step * i).isoformat()}
        for i in range(20000)
    ]
    # 49.75h / 15min = 200 バケット（上限ちょうど）。窓内の点は上限 fetch 20000 未満
    r = await svc.history.summarize(
        ["sensor.living_temp"], hours_back=49.75, bucket="15min",
        thresholds=[10.0, 30.0, 50.0, 70.0, 90.0])
    e = by_id(r)["sensor.living_temp"]
    assert e["kind"] == "numeric"
    assert e["count"] > 10000
    assert e["min"] == 0.0 and e["max"] == 96.0
    assert len(e["buckets"]) >= 190
    assert len(e["thresholds"]) == 5
    assert e["time_weighted_mean"] is not None


async def test_threshold_interval_cap(hist_svc, fake):
    svc, _ = hist_svc
    base = datetime.now(timezone.utc) - timedelta(hours=2, minutes=30)
    # 30秒おきに閾値の上下を繰り返し、未満区間を150個作る（上限100を超える）
    seed(fake, "sensor.living_temp", base, 30, [10, 30] * 150)
    r = await svc.history.summarize(["sensor.living_temp"], hours_back=3, thresholds=[17.0])
    th = by_id(r)["sensor.living_temp"]["thresholds"][0]
    assert len(th["intervals"]) == 100
    assert th["intervals_truncated"] is True


async def test_time_weighted_mean_held_value(hist_svc, fake):
    svc, _ = hist_svc
    base = datetime.now(timezone.utc) - timedelta(hours=2, minutes=30)
    # 10 が 1時間、20 が 1時間、30 が最後の約0.5時間続く → 時間加重は点平均(20)より小さい
    seed(fake, "sensor.living_temp", base, 3600, [10, 20, 30])
    r = await svc.history.summarize(["sensor.living_temp"], hours_back=3)
    e = by_id(r)["sensor.living_temp"]
    assert e["mean"] == 20  # 点ベース
    assert e["time_weighted_mean"] == pytest.approx((10 * 3600 + 20 * 3600 + 30 * 1800) / 9000,
                                                     abs=0.6)


async def test_below_fraction(hist_svc, fake):
    svc, _ = hist_svc
    base = datetime.now(timezone.utc) - timedelta(hours=2, minutes=30)
    seed(fake, "sensor.living_temp", base, 3600, [10, 20, 30])
    r = await svc.history.summarize(["sensor.living_temp"], hours_back=3, thresholds=[17.0])
    th = by_id(r)["sensor.living_temp"]["thresholds"][0]
    # カバー時間 2.5時間のうち 10 の区間 1時間が未満
    assert th["below_fraction"] == pytest.approx(3600 / 9000, abs=0.02)
    assert th["intervals_truncated"] is False


async def test_bucket_series_and_cap(hist_svc, fake):
    svc, _ = hist_svc
    base = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0) - timedelta(hours=3)
    seed(fake, "sensor.living_temp", base, 3600, [10, 20, 30])
    r = await svc.history.summarize(["sensor.living_temp"], hours_back=4, bucket="1h")
    e = by_id(r)["sensor.living_temp"]
    assert e["buckets"], "バケット別集計がある"
    for b in e["buckets"]:
        assert {"start", "mean", "time_weighted_mean", "min", "max"} <= set(b)
    # バケット数上限: 72時間 / 5分 = 864+1 > 200 → entity 単位エラー
    r2 = await svc.history.summarize(["sensor.living_temp"], hours_back=72, bucket="5min")
    assert by_id(r2) == {}
    codes = {er["entity_id"]: er["code"] for er in r2["errors"]}
    assert codes["sensor.living_temp"] == "bucket_limit_exceeded"


async def test_source_field_present(hist_svc, fake):
    svc, _ = hist_svc
    now = datetime.now(timezone.utc)
    seed(fake, "sensor.living_temp", now - timedelta(hours=1, minutes=30), 3600, [20, 21])
    r = await svc.history.summarize(["sensor.living_temp"], hours_back=3)
    assert r["source"] == "history_period"
    assert by_id(r)["sensor.living_temp"]["source"] == "history_period"
    r2 = await svc.history.get_history(
        ["sensor.living_temp"], (now - timedelta(hours=3)).isoformat(), now.isoformat())
    assert r2["source"] == "history_period"
    assert by_id(r2)["sensor.living_temp"]["source"] == "history_period"


def test_new_config_defaults_and_validation(tmp_path):
    base = {"HA_URL": "http://h:8123", "HA_TOKEN": "x" * 20}
    s = load_settings(base, tmp_path / "none.json")
    assert s.history_max_entities == 10
    assert s.history_max_fetch_points == 20000
    with pytest.raises(ConfigError):
        load_settings({**base, "HISTORY_MAX_ENTITIES": "0"}, tmp_path / "none.json")
    with pytest.raises(ConfigError):
        load_settings({**base, "HISTORY_MAX_FETCH_POINTS": "0"}, tmp_path / "none.json")
    # ハード上限（v0.6.2）: 範囲外は ConfigError
    for key, bad in (("HISTORY_MAX_DAYS", "31"), ("HISTORY_MAX_POINTS", "10001"),
                     ("HISTORY_MAX_ENTITIES", "51"),
                     ("HISTORY_MAX_FETCH_POINTS", "99"),
                     ("HISTORY_MAX_FETCH_POINTS", "100001")):
        with pytest.raises(ConfigError):
            load_settings({**base, key: bad}, tmp_path / "none.json")
    # ハード上限ちょうどは通る
    s = load_settings({**base, "HISTORY_MAX_DAYS": "30", "HISTORY_MAX_POINTS": "10000",
                       "HISTORY_MAX_ENTITIES": "50",
                       "HISTORY_MAX_FETCH_POINTS": "100000"}, tmp_path / "none.json")
    assert s.history_max_days == 30 and s.history_max_fetch_points == 100000


# ------------------------------------------------------------------ 監査
async def test_audit_logs_metadata_only(hist_svc, settings, fake):
    svc, s = hist_svc
    base = datetime.now(timezone.utc) - timedelta(hours=1, minutes=30)
    seed(fake, "sensor.living_temp", base, 3600, [99.9, 98.8])
    await svc.history.summarize(["sensor.living_temp"], hours_back=3)
    text = s.audit_path.read_text(encoding="utf-8")
    assert "summarize_entity_history" in text
    assert "sensor.living_temp" in text
    assert "99.9" not in text and "98.8" not in text  # 値は残さない
