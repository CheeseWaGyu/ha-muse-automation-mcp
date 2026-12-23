"""提案定義を、承認する人が読める日本語の説明に変換する（承認 UI 用）。

YAML の壁をそのまま出す代わりに「いつ・どんな条件で・何をするか」を
文と箇条書きで示す。変換できない形は黙って落とさず、キーと値を
そのまま短く示す（定義全体の YAML は UI 側で折りたたみ表示する）。

entity 参照は friendly_name + entity_id で示し、カタログ説明文が
あれば title 属性（ホバー）と参照エンティティ一覧の <details> で
読めるようにする。JavaScript は使わない（CSP default-src 'none'）。
"""
from __future__ import annotations

import html
from typing import Any

# names: entity_id -> (friendly_name, current_state)
Names = dict[str, tuple]
# catalog: entity_id -> AllowEntry 相当（description / tags 属性を持つ）
Catalog = dict[str, Any]

WEEKDAY_JA = {
    "mon": "月", "monday": "月", "tue": "火", "tuesday": "火",
    "wed": "水", "wednesday": "水", "thu": "木", "thursday": "木",
    "fri": "金", "friday": "金", "sat": "土", "saturday": "土",
    "sun": "日", "sunday": "日",
}

SERVICE_JA = {
    "turn_on": "オンにする", "turn_off": "オフにする",
    "toggle": "オン/オフを切り替える",
    "press": "押す", "open_cover": "開ける", "close_cover": "閉める",
    "lock": "施錠する", "unlock": "解錠する",
    "media_play": "再生する", "media_pause": "一時停止する",
    "media_stop": "停止する", "volume_set": "音量を設定する",
    "play_media": "メディアを再生する", "create": "作成する",
    "set_value": "値を設定する", "select_option": "選択肢を選ぶ",
    "start": "開始する", "pause": "一時停止する", "stop": "停止する",
    "return_to_base": "充電台へ戻す", "send_message": "メッセージを送る",
    "notify": "通知する", "reload": "再読み込みする",
}

MODE_JA = {
    "single": "単一実行（実行中は再実行しない）",
    "restart": "再起動（実行中なら止めて最初から）",
    "queued": "キュー（順番に実行）",
    "parallel": "並行実行",
}


def esc(x: Any) -> str:
    return html.escape("" if x is None else str(x), quote=True)


def _as_list(value: Any) -> list:
    if value is None:
        return []
    return value if isinstance(value, list) else [value]


def entity_ref(entity_id: str, names: Names, catalog: Catalog) -> str:
    friendly = (names.get(entity_id) or (None, None))[0]
    entry = catalog.get(entity_id)
    desc = getattr(entry, "description", None)
    title = f' title="{esc(desc)}"' if desc else ""
    if friendly and friendly != entity_id:
        return (f'<span class="ent"{title}><b>{esc(friendly)}</b> '
                f'<code>{esc(entity_id)}</code></span>')
    return f'<span class="ent"{title}><code>{esc(entity_id)}</code></span>'


def _entity_refs(value: Any, names: Names, catalog: Catalog) -> str:
    ids = [str(v) for v in _as_list(value)]
    if not ids:
        return "（対象なし）"
    return "、".join(entity_ref(e, names, catalog) for e in ids)


def _value(value: Any) -> str:
    if isinstance(value, bool):
        return "はい" if value else "いいえ"
    if isinstance(value, (list, tuple)):
        return "、".join(_value(v) for v in value)
    if isinstance(value, dict):
        return "、".join(f"{k}: {_value(v)}" for k, v in value.items())
    return str(value)


def _duration(value: Any) -> str:
    """delay / for の値を「5分」「30秒」のような読み方にする。"""
    if isinstance(value, (int, float)):
        seconds = float(value)
    elif isinstance(value, dict):
        seconds = (float(value.get("hours") or 0) * 3600
                   + float(value.get("minutes") or 0) * 60
                   + float(value.get("seconds") or 0)
                   + float(value.get("milliseconds") or 0) / 1000)
    elif isinstance(value, str) and ":" in value:
        parts = value.split(":")
        try:
            nums = [float(p) for p in parts]
        except ValueError:
            return value
        seconds = sum(n * 60 ** (len(nums) - 1 - i)
                      for i, n in enumerate(nums))
    else:
        return _value(value)
    if seconds == int(seconds):
        seconds = int(seconds)
    if isinstance(seconds, int) and seconds % 3600 == 0 and seconds >= 3600:
        return f"{seconds // 3600}時間"
    if isinstance(seconds, int) and seconds % 60 == 0 and seconds >= 60:
        return f"{seconds // 60}分"
    return f"{seconds}秒"


def _time_of_day(value: Any) -> str:
    text = str(value)
    return text[:5] if len(text) >= 5 and text[2:3] == ":" else text


def _weekdays(value: Any) -> str:
    days = [WEEKDAY_JA.get(str(d).lower(), str(d)) for d in _as_list(value)]
    if len(days) == 7:
        return "毎日"
    return "・".join(days) + "曜日" if days else ""


def _fallback(item: dict, kind_key: str) -> str:
    skip = (kind_key, "platform", "alias", "id", "enabled")
    rest = {k: v for k, v in item.items() if k not in skip}
    detail = "、".join(f"{k}: {_value(v)}" for k, v in rest.items())
    label = item.get(kind_key) or item.get("platform") or "?"
    return f"<code>{esc(label)}</code>" + (f"（{esc(detail)}）" if detail else "")


def describe_trigger(t: Any, names: Names, catalog: Catalog) -> str:
    if not isinstance(t, dict):
        return esc(_value(t))
    kind = t.get("trigger") or t.get("platform") or ""
    alias = f"（{esc(t['alias'])}）" if t.get("alias") else ""
    disabled = "【無効】" if t.get("enabled") is False else ""
    if kind == "state":
        parts = [_entity_refs(t.get("entity_id"), names, catalog)]
        if t.get("attribute"):
            parts.append(f"属性 <code>{esc(t['attribute'])}</code>")
        if t.get("from") is not None and t.get("to") is not None:
            parts.append(f"「{esc(_value(t['from']))}」から"
                         f"「{esc(_value(t['to']))}」に変わったとき")
        elif t.get("to") is not None:
            parts.append(f"「{esc(_value(t['to']))}」になったとき")
        elif t.get("from") is not None:
            parts.append(f"「{esc(_value(t['from']))}」から変わったとき")
        else:
            parts.append("状態が変わったとき")
        if t.get("for"):
            parts.append(f"（{_duration(t['for'])}続いたら）")
        return disabled + " ".join(parts) + alias
    if kind == "numeric_state":
        parts = [_entity_refs(t.get("entity_id"), names, catalog)]
        if t.get("attribute"):
            parts.append(f"属性 <code>{esc(t['attribute'])}</code>")
        if t.get("above") is not None:
            parts.append(f"{esc(_value(t['above']))} を上回ったとき")
        if t.get("below") is not None:
            parts.append(f"{esc(_value(t['below']))} を下回ったとき")
        if t.get("for"):
            parts.append(f"（{_duration(t['for'])}続いたら）")
        return disabled + " ".join(parts) + alias
    if kind == "time":
        at = t.get("at")
        if isinstance(at, str) and "." in at and ":" not in at:
            return (disabled + f"{entity_ref(at, names, catalog)} "
                    "の時刻になったとき" + alias)
        return disabled + f"毎日 {esc(_time_of_day(_value(at)))} になったとき" + alias
    if kind == "time_pattern":
        bits = []
        if t.get("hours") is not None:
            bits.append(f"{esc(_value(t['hours']))}時")
        if t.get("minutes") is not None:
            bits.append(f"{esc(_value(t['minutes']))}分")
        if t.get("seconds") is not None:
            bits.append(f"{esc(_value(t['seconds']))}秒")
        return disabled + "時刻パターン " + " ".join(bits) + " のとき" + alias
    if kind == "template":
        return (disabled + "テンプレートが真になったとき: "
                f"<code>{esc(t.get('value_template'))}</code>" + alias)
    if kind == "sun":
        event = {"sunrise": "日の出", "sunset": "日の入り"}.get(
            str(t.get("event")), str(t.get("event")))
        offset = f"（オフセット {esc(_value(t['offset']))}）" if t.get("offset") else ""
        return disabled + f"{esc(event)}のとき{offset}" + alias
    if kind == "event":
        if t.get("event_type") == "mobile_app_notification_action":
            action = (t.get("event_data") or {}).get("action") \
                if isinstance(t.get("event_data"), dict) else None
            return (disabled + "スマホ通知のボタン "
                    f"<code>{esc(action)}</code> が押されたとき" + alias)
        return (disabled + f"イベント <code>{esc(t.get('event_type'))}</code> "
                "が発生したとき" + alias)
    if kind == "zone":
        zone = _entity_refs(t.get("zone"), names, catalog)
        event = {"enter": "入ったとき", "leave": "出たとき"}.get(
            str(t.get("event")), "出入りしたとき")
        return (disabled + f"{_entity_refs(t.get('entity_id'), names, catalog)} が "
                f"{zone} に{event}" + alias)
    if kind == "homeassistant":
        event = {"start": "起動したとき", "shutdown": "終了するとき"}.get(
            str(t.get("event")), str(t.get("event")))
        return disabled + f"Home Assistant が{esc(event)}" + alias
    if kind in ("device", "mqtt", "webhook", "tag", "calendar",
                "persistent_notification"):
        label = {"device": "デバイス", "mqtt": "MQTT", "webhook": "Webhook",
                 "tag": "タグ", "calendar": "カレンダー",
                 "persistent_notification": "通知"}[kind]
        return disabled + f"{label}トリガー " + _fallback(t, "trigger") + alias
    return disabled + _fallback(t, "trigger") + alias


def describe_condition(c: Any, names: Names, catalog: Catalog) -> str:
    if not isinstance(c, dict):
        return esc(_value(c))
    kind = c.get("condition") or ""
    if kind in ("and", "or", "not"):
        label = {"and": "次のすべてを満たす", "or": "次のいずれかを満たす",
                 "not": "次を満たさない"}[kind]
        inner = "".join(
            f"<li>{describe_condition(x, names, catalog)}</li>"
            for x in _as_list(c.get("conditions")))
        return f"{label}:<ul>{inner}</ul>"
    if kind == "state":
        parts = [_entity_refs(c.get("entity_id"), names, catalog)]
        if c.get("attribute"):
            parts.append(f"属性 <code>{esc(c['attribute'])}</code>")
        parts.append(f"が「{esc(_value(c.get('state')))}」")
        if c.get("for"):
            parts.append(f"（{_duration(c['for'])}以上続いている）")
        return " ".join(parts)
    if kind == "numeric_state":
        parts = [_entity_refs(c.get("entity_id"), names, catalog)]
        if c.get("attribute"):
            parts.append(f"属性 <code>{esc(c['attribute'])}</code>")
        if c.get("above") is not None:
            parts.append(f"が {esc(_value(c['above']))} より大きい")
        if c.get("below") is not None:
            parts.append(f"が {esc(_value(c['below']))} より小さい")
        return " ".join(parts)
    if kind == "time":
        bits = []
        if c.get("weekday"):
            bits.append(_weekdays(c["weekday"]))
        if c.get("after"):
            bits.append(f"{_time_of_day(c['after'])} 以降")
        if c.get("before"):
            bits.append(f"{_time_of_day(c['before'])} より前")
        return "時刻が " + "、".join(bits) if bits else "時刻条件"
    if kind == "template":
        return f"テンプレートが真: <code>{esc(c.get('value_template'))}</code>"
    if kind == "sun":
        bits = []
        if c.get("after"):
            bits.append(f"{esc(c['after'])} の後")
        if c.get("before"):
            bits.append(f"{esc(c['before'])} の前")
        return "太陽の位置が " + "、".join(bits) if bits else "太陽条件"
    if kind == "zone":
        return (f"{_entity_refs(c.get('entity_id'), names, catalog)} が "
                f"{_entity_refs(c.get('zone'), names, catalog)} の中")
    if kind == "trigger":
        return f"トリガー <code>{esc(_value(c.get('id')))}</code> で起動した場合"
    return _fallback(c, "condition")


def _target_entities(action: dict) -> list[str]:
    target = action.get("target") or {}
    ids: list[str] = []
    if isinstance(target, dict):
        ids.extend(str(v) for v in _as_list(target.get("entity_id")))
    data = action.get("data") or {}
    if isinstance(data, dict) and data.get("entity_id"):
        ids.extend(str(v) for v in _as_list(data["entity_id"]))
    return ids


def _data_summary(action: dict) -> str:
    data = action.get("data") or {}
    if not isinstance(data, dict):
        return ""
    items = {k: v for k, v in data.items() if k != "entity_id"}
    if not items:
        return ""
    return "（" + "、".join(f"{k}: {_value(v)}" for k, v in items.items()) + "）"


def describe_action(a: Any, names: Names, catalog: Catalog) -> str:
    if not isinstance(a, dict):
        return esc(_value(a))
    alias = f"（{esc(a['alias'])}）" if a.get("alias") else ""
    disabled = "【無効】" if a.get("enabled") is False else ""
    service = a.get("action") or a.get("service")
    if service:
        _domain, _, svc = str(service).partition(".")
        verb = SERVICE_JA.get(svc)
        targets = _target_entities(a)
        target_html = "、".join(entity_ref(e, names, catalog) for e in targets)
        target = a.get("target") or {}
        extra_targets = []
        if isinstance(target, dict):
            for key, label in (("device_id", "デバイス"), ("area_id", "エリア"),
                               ("floor_id", "フロア"), ("label_id", "ラベル")):
                if target.get(key):
                    extra_targets.append(f"{label} {esc(_value(target[key]))}")
        if target_html and extra_targets:
            target_html += "、" + "、".join(extra_targets)
        elif extra_targets:
            target_html = "、".join(extra_targets)
        data = esc(_data_summary(a))
        svc_code = f' <span class="mut"><code>{esc(service)}</code></span>'
        if verb and target_html:
            return f"{disabled}{target_html} を{verb}{data}{alias}{svc_code}"
        if verb:
            return f"{disabled}{verb}{data}{alias}{svc_code}"
        head = f"{target_html} に対して " if target_html else ""
        return f"{disabled}{head}<code>{esc(service)}</code> を実行{data}{alias}"
    if "delay" in a:
        return f"{disabled}{_duration(a['delay'])}待つ{alias}"
    if "wait_template" in a:
        timeout = f"（上限 {_duration(a['timeout'])}）" if a.get("timeout") else ""
        return (f"{disabled}条件が真になるまで待つ: "
                f"<code>{esc(a['wait_template'])}</code>{timeout}{alias}")
    if "wait_for_trigger" in a:
        inner = "".join(
            f"<li>{describe_trigger(t, names, catalog)}</li>"
            for t in _as_list(a["wait_for_trigger"]))
        return f"{disabled}次のトリガーまで待つ:<ul>{inner}</ul>{alias}"
    if "choose" in a:
        branches = []
        for i, branch in enumerate(_as_list(a["choose"]), 1):
            if not isinstance(branch, dict):
                continue
            conds = "".join(
                f"<li>{describe_condition(c, names, catalog)}</li>"
                for c in _as_list(branch.get("conditions")))
            seq = describe_actions(branch.get("sequence"), names, catalog)
            branches.append(
                f"<li>分岐{i}: 条件<ul>{conds or '<li>（なし）</li>'}</ul>なら{seq}</li>")
        default = ""
        if a.get("default"):
            default = ("<li>どれにも当てはまらなければ"
                       f"{describe_actions(a['default'], names, catalog)}</li>")
        return f"{disabled}条件で分岐:{alias}<ul>{''.join(branches)}{default}</ul>"
    if "if" in a:
        conds = "".join(
            f"<li>{describe_condition(c, names, catalog)}</li>"
            for c in _as_list(a["if"]))
        out = (f"{disabled}もし条件<ul>{conds}</ul>を満たせば"
               f"{describe_actions(a.get('then'), names, catalog)}")
        if a.get("else"):
            out += f"、そうでなければ{describe_actions(a['else'], names, catalog)}"
        return out + alias
    if "repeat" in a:
        rep = a["repeat"] if isinstance(a["repeat"], dict) else {}
        if rep.get("count") is not None:
            head = f"{esc(_value(rep['count']))}回繰り返す"
        elif rep.get("while") is not None:
            conds = "".join(
                f"<li>{describe_condition(c, names, catalog)}</li>"
                for c in _as_list(rep["while"]))
            head = f"条件を満たす間繰り返す:<ul>{conds}</ul>"
        elif rep.get("until") is not None:
            conds = "".join(
                f"<li>{describe_condition(c, names, catalog)}</li>"
                for c in _as_list(rep["until"]))
            head = f"条件を満たすまで繰り返す:<ul>{conds}</ul>"
        elif rep.get("for_each") is not None:
            head = f"各要素について繰り返す（{esc(_value(rep['for_each']))}）"
        else:
            head = "繰り返す"
        return (f"{disabled}{head}{alias}"
                f"{describe_actions(rep.get('sequence'), names, catalog)}")
    if "parallel" in a:
        return (f"{disabled}並行して実行:{alias}"
                f"{describe_actions(a['parallel'], names, catalog)}")
    if "sequence" in a:
        return (f"{disabled}順に実行:{alias}"
                f"{describe_actions(a['sequence'], names, catalog)}")
    if "stop" in a:
        return f"{disabled}ここで止める（{esc(_value(a['stop']))}）{alias}"
    if "variables" in a:
        return f"{disabled}変数を設定: {esc(_value(a['variables']))}{alias}"
    if "condition" in a:
        return (f"{disabled}条件を満たさなければここで止める: "
                f"{describe_condition(a, names, catalog)}{alias}")
    if "event" in a:
        return f"{disabled}イベント <code>{esc(a['event'])}</code> を発行{alias}"
    if "device_id" in a:
        return f"{disabled}デバイス操作 " + _fallback(a, "domain") + alias
    return disabled + _fallback(a, "action") + alias


def describe_actions(actions: Any, names: Names, catalog: Catalog) -> str:
    items = _as_list(actions)
    if not items:
        return '<p class="mut">（なし）</p>'
    return "<ol>" + "".join(
        f"<li>{describe_action(a, names, catalog)}</li>"
        for a in items) + "</ol>"


def describe_list(items: Any, fn, names: Names, catalog: Catalog) -> str:
    values = _as_list(items)
    if not values:
        return '<p class="mut">（なし）</p>'
    return "<ul>" + "".join(
        f"<li>{fn(v, names, catalog)}</li>" for v in values) + "</ul>"


def summarize_automation(d: dict, names: Names, catalog: Catalog) -> str:
    triggers = _as_list(d.get("triggers") or d.get("trigger"))
    conditions = _as_list(d.get("conditions") or d.get("condition"))
    actions = _as_list(d.get("actions") or d.get("action"))
    when = (describe_trigger(triggers[0], names, catalog)
            if triggers else "（トリガーなし）")
    if len(triggers) > 1:
        when += f" など{len(triggers)}件のトリガーのいずれか"
    cond = "、条件を満たしていれば" if conditions else ""
    what = (describe_action(actions[0], names, catalog)
            if actions else "（アクションなし）")
    if len(actions) > 1:
        what += f" など{len(actions)}件のアクション"
    return f"{when}{cond}、{what}。"


def summarize_script(d: dict, names: Names, catalog: Catalog) -> str:
    sequence = _as_list(d.get("sequence"))
    what = (describe_action(sequence[0], names, catalog)
            if sequence else "（空）")
    if len(sequence) > 1:
        what += f" など{len(sequence)}件のアクション"
    return f"実行すると、{what}。"


HELPER_DOMAIN_JA = {
    "input_boolean": "スイッチ（オン/オフ）", "input_number": "数値",
    "input_text": "テキスト", "input_select": "選択肢",
    "input_datetime": "日時", "counter": "カウンター",
    "timer": "タイマー", "schedule": "スケジュール",
}

_HELPER_LABELS = {
    "name": "名前", "icon": "アイコン", "initial": "初期値",
    "min": "最小値", "max": "最大値", "step": "刻み",
    "unit_of_measurement": "単位", "mode": "入力方式",
    "options": "選択肢", "pattern": "入力パターン",
    "min_length": "最小文字数", "max_length": "最大文字数",
    "has_date": "日付あり", "has_time": "時刻あり", "duration": "長さ",
    "restore": "再起動時に復元", "editable": "UIで編集可能",
}

_WEEKDAYS = ("monday", "tuesday", "wednesday", "thursday",
             "friday", "saturday", "sunday")


def helper_rows(domain: str, d: dict) -> list[tuple[str, str]]:
    rows: list[tuple[str, str]] = [
        ("種類", HELPER_DOMAIN_JA.get(domain, domain))]
    for key, label in _HELPER_LABELS.items():
        if key in d and d[key] is not None:
            value = _duration(d[key]) if key == "duration" else _value(d[key])
            rows.append((label, value))
    for day in _WEEKDAYS:
        if d.get(day):
            spans = "、".join(
                f"{_time_of_day(s.get('from'))}–{_time_of_day(s.get('to'))}"
                for s in _as_list(d[day]) if isinstance(s, dict))
            rows.append((f"{WEEKDAY_JA[day]}曜日", spans))
    known = set(_HELPER_LABELS) | {"id"} | set(WEEKDAY_JA)
    for key, value in d.items():
        if key not in known and value is not None:
            rows.append((key, _value(value)))
    return rows
