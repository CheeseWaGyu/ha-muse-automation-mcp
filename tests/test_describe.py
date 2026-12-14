"""承認 UI の平易な説明文（app/describe.py）のテスト。"""
import re
from types import SimpleNamespace

from app.describe import (describe_actions, describe_condition,
                          describe_list, describe_trigger, helper_rows,
                          summarize_automation, summarize_script)

NAMES = {
    "binary_sensor.living_presence": ("リビング在室", "off"),
    "light.living_ceiling": ("リビング天井灯", "off"),
    "device_tracker.phone": ("スマホ", "home"),
}
CATALOG = {
    "binary_sensor.living_presence": SimpleNamespace(
        description="リビングの在室センサー。onが在室。", tags=("presence",)),
}


def text(html_text: str) -> str:
    return re.sub(r"<[^>]+>", "", html_text)


def test_state_trigger_reads_as_sentence():
    out = describe_trigger(
        {"trigger": "state", "entity_id": "binary_sensor.living_presence",
         "to": "on", "for": {"minutes": 5}}, NAMES, CATALOG)
    assert "リビング在室" in text(out)
    assert "「on」になったとき" in text(out)
    assert "5分続いたら" in text(out)
    # カタログ説明文は title 属性で読める
    assert 'title="リビングの在室センサー。onが在室。"' in out


def test_time_and_numeric_triggers():
    assert "毎日 07:30" in text(describe_trigger(
        {"trigger": "time", "at": "07:30:00"}, NAMES, {}))
    out = text(describe_trigger(
        {"trigger": "numeric_state", "entity_id": "sensor.temp",
         "above": 25}, NAMES, {}))
    assert "sensor.temp" in out and "25 を上回ったとき" in out


def test_conditions_nested_and_time():
    out = text(describe_condition(
        {"condition": "and", "conditions": [
            {"condition": "state", "entity_id": "device_tracker.phone",
             "state": "home"},
            {"condition": "time", "after": "08:00:00", "before": "22:00:00",
             "weekday": ["mon", "tue", "wed", "thu", "fri"]},
        ]}, NAMES, {}))
    assert "次のすべてを満たす" in out
    assert "スマホ" in out and "「home」" in out
    assert "月・火・水・木・金曜日" in out and "08:00 以降" in out


def test_actions_service_delay_choose():
    out = text(describe_actions([
        {"action": "light.turn_on",
         "target": {"entity_id": "light.living_ceiling"}},
        {"delay": {"minutes": 3}},
        {"choose": [{"conditions": [
            {"condition": "state", "entity_id": "device_tracker.phone",
             "state": "home"}],
            "sequence": [{"action": "light.turn_off",
                          "target": {"entity_id": "light.living_ceiling"}}]}],
         "default": [{"action": "persistent_notification.create",
                      "data": {"title": "t", "message": "m"}}]},
    ], NAMES, {}))
    assert "リビング天井灯" in out and "オンにする" in out
    assert "light.turn_on" in out
    assert "3分待つ" in out
    assert "条件で分岐" in out and "分岐1" in out
    assert "どれにも当てはまらなければ" in out
    assert "オフにする" in out


def test_unknown_shapes_are_not_dropped():
    out = text(describe_trigger(
        {"trigger": "mqtt", "topic": "home/door", "payload": "open"},
        NAMES, {}))
    assert "MQTT" in out and "home/door" in out
    out = text(describe_actions(
        [{"action": "custom.do_thing", "data": {"x": 1}}], NAMES, {}))
    assert "custom.do_thing" in out and "x: 1" in out


def test_html_is_escaped():
    out = describe_trigger(
        {"trigger": "template",
         "value_template": "<script>alert(1)</script>"}, NAMES, {})
    assert "<script>" not in out and "&lt;script&gt;" in out


def test_summaries():
    d = {
        "triggers": [{"trigger": "state",
                      "entity_id": "binary_sensor.living_presence",
                      "to": "on"}],
        "conditions": [{"condition": "state",
                        "entity_id": "device_tracker.phone",
                        "state": "home"}],
        "actions": [{"action": "light.turn_on",
                     "target": {"entity_id": "light.living_ceiling"}},
                    {"delay": 30}],
    }
    out = text(summarize_automation(d, NAMES, {}))
    assert "「on」になったとき" in out
    assert "条件を満たしていれば" in out
    assert "オンにする" in out and "2件のアクション" in out
    out = text(summarize_script({"sequence": d["actions"]}, NAMES, {}))
    assert out.startswith("実行すると、")


def test_helper_rows_schedule_and_number():
    rows = dict(helper_rows("schedule", {
        "name": "朝", "monday": [{"from": "07:00:00", "to": "08:00:00"}],
        "saturday": [{"from": "09:00:00", "to": "10:00:00"}]}))
    assert rows["種類"] == "スケジュール"
    assert rows["月曜日"] == "07:00–08:00"
    assert rows["土曜日"] == "09:00–10:00"
    rows = dict(helper_rows("input_number", {
        "name": "閾値", "min": 0, "max": 100, "step": 1,
        "unit_of_measurement": "lx"}))
    assert rows["最小値"] == "0" and rows["単位"] == "lx"


def test_describe_list_empty():
    assert "（なし）" in describe_list([], describe_trigger, NAMES, {})


# ------------------------------------------------------------------ 承認 UI 統合
import httpx
import pytest

from app.ui import create_ui_app
from tests.conftest import good_automation

pytestmark_ui = pytest.mark.anyio


@pytest.mark.anyio
async def test_ui_detail_shows_plain_language_summary(settings, svc, ha):
    p = await svc.proposals.propose(good_automation(
        actions=[{"action": "light.turn_on",
                  "target": {"entity_id": "light.living_ceiling"}}]))
    app = create_ui_app(settings, svc.proposals, ha, "", catalog=svc.catalog)
    transport = httpx.ASGITransport(app=app, client=("172.30.32.2", 1234))
    async with httpx.AsyncClient(transport=transport,
                                 base_url="http://ui") as c:
        index = (await c.get("/")).text
        page = (await c.get(f"/p/{p['proposal_id']}")).text
    # 一覧にも要約文が出る
    assert "「on」になったとき" in index
    # 詳細: 要約カード + いつ/何をする + カタログ説明 + 折りたたみ YAML
    assert "この提案で起きること" in page
    assert "いつ（トリガー）" in page
    assert "何をする（アクション）" in page
    assert "オンにする" in page
    assert "カタログの説明" in page
    assert "リビングの天井照明" in page
    assert "<details><summary>定義全体" in page
    assert "承認すると" in page
