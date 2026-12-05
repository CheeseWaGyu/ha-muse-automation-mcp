"""カタログ許可リスト（YAML）と、HA の状態・area / floor / label との照合。

area / floor / label の正本は Home Assistant 本体（Area / Label Registry）であり、
カタログ YAML では保持しない（旧 `area:` キーは廃止され、あっても無視する）。
カタログが持つのは「どの entity を AI に見せてよいか」の許可リストと、
description / tags / history のようなカタログ固有の付加情報だけである。
area による絞り込みは発見・担当範囲の切り分けのためのものであり、
操作権限の判定ではない（権限は Varco-JIT 側が担う）。

現在値（state）は返さない（v0.7.5 で除去）。カタログの役割は entity の
存在と付加情報を教えることまでで、値の読み取りは Varco-JIT の Grant が担う。
カタログ登録だけで値が読めてしまうと、Grant の用途別分離・取消が迂回される
（2026-12-05、ネットワーク監視用 entity で実際に発生し、オーナーが指摘）。
サーバー内部では実在確認と friendly_name / device_class 等の属性取得に
states を使うが、state の値そのものは応答に含めない。input_text のマスクも
この方針に吸収された（値自体を返さないため、全ドメインで不要になった）。
"""
from __future__ import annotations

import json
import logging
import re
import time
from dataclasses import dataclass
from pathlib import Path

from .ha_client import HAClient, HAError
from .yamlcache import YamlFile

log = logging.getLogger("muse.catalog")
ENTITY_ID_RE = re.compile(r"^[a-z0-9_]+\.[a-z0-9_]+$")


MAX_DESCRIPTION_LEN = 1000

# 履歴（証拠レイヤー）の許可レベル。「参照できる」と「履歴を見せてよい」は別の許可。
# 未指定・不正値はすべて off（fail-safe）。
HISTORY_LEVELS = ("off", "summary", "full")


def _parse_history(it: dict, i: int) -> tuple[str, tuple[str, ...]]:
    """`history:` キーを (level, attributes) に正規化する。不正な形は off に倒す。"""
    raw = it.get("history")
    if raw is None:
        return "off", ()
    if not isinstance(raw, dict):
        log.warning("entities[%d] の history を無視: マップである必要があります", i)
        return "off", ()
    level = raw.get("level", "off")
    if level not in HISTORY_LEVELS:
        log.warning("entities[%d] の history.level を無視: 不正な値 %r（off として扱います）", i, level)
        level = "off"
    attrs = raw.get("attributes") or []
    if not isinstance(attrs, list):
        log.warning("entities[%d] の history.attributes を無視: リストである必要があります", i)
        attrs = []
    return level, tuple(str(a) for a in attrs if isinstance(a, str))


@dataclass(frozen=True)
class AllowEntry:
    entity_id: str
    tags: tuple[str, ...] = ()
    # YAML コメントは読み手（Muse）に届かないため、「この entity が具体的に何か」を
    # 自然言語で渡す説明はコメントではなく値として持つ。get_catalog がそのまま返す。
    description: str | None = None
    history_level: str = "off"
    history_attributes: tuple[str, ...] = ()


@dataclass(frozen=True)
class EntityOrg:
    """HA Registry 由来の所属情報（area / floor / labels）。すべて読み取り専用。"""
    area_id: str | None = None
    area_name: str | None = None
    floor_id: str | None = None
    floor_name: str | None = None
    labels: tuple[tuple[str, str | None], ...] = ()  # (label_id, label_name)


EMPTY_ORG = EntityOrg()


def _parse(raw) -> dict[str, AllowEntry]:
    if raw is None:
        return {}
    items = raw.get("entities") if isinstance(raw, dict) else None
    if not isinstance(items, list):
        raise ValueError("entity_catalog.yaml は `entities:` リストを持つ必要があります")
    out: dict[str, AllowEntry] = {}
    for i, it in enumerate(items):
        if not isinstance(it, dict) or not isinstance(it.get("entity_id"), str):
            log.warning("entities[%d] を無視: entity_id が必要です", i)
            continue
        eid = it["entity_id"].strip()
        if not ENTITY_ID_RE.match(eid):
            log.warning("entities[%d] を無視: entity_id の形式が不正: %r", i, eid)
            continue
        if "area" in it:
            # 廃止（v0.7.0）: area の正本は HA 本体。YAML の値は無視する。
            log.info("entities[%d] の area キーは廃止のため無視します（HA の Area 設定が正本）: %s", i, eid)
        tags = it.get("tags") or []
        if not isinstance(tags, list):
            tags = [tags]
        description = it.get("description")
        if description is not None and not isinstance(description, str):
            log.warning("entities[%d] を部分的に無視: description は文字列である必要があります", i)
            description = None
        if isinstance(description, str):
            description = description.strip()
            if len(description) > MAX_DESCRIPTION_LEN:
                log.warning("entities[%d] の description を %d 文字に切り詰めました", i, MAX_DESCRIPTION_LEN)
                description = description[:MAX_DESCRIPTION_LEN]
            description = description or None
        level, hist_attrs = _parse_history(it, i)
        out[eid] = AllowEntry(eid, tuple(str(t) for t in tags),
                              description, history_level=level, history_attributes=hist_attrs)
    return out


# 所属情報（area / floor / label）は滅多に変わらないため短時間キャッシュする。
ORG_CACHE_TTL_SECONDS = 60.0

# 所属情報は entity ごとに引くのではなく、area / label の側から一括で引く
# （v0.7.3）。旧方式（entity ごとに area_id(e) / labels(e) を呼ぶ）では実機で
# 全件 null になる問題が確認されたため、areas() / area_entities() と
# labels() / label_entities() による集合側の取得に切り替えた。
# area_entities は「area に直接割り当てられた entity」と「その area の
# device から継承した entity」の両方を含む（HA 公式ドキュメント）。
# テンプレート内では dict のインプレース更新（dict.update）を使わないこと。
# HA の Jinja は ImmutableSandboxedEnvironment で、既知のミュータブルオブジェクトの
# 変更は SecurityError になる（実機で v0.7.3 の一括取得が全件失敗した原因）。
# namespace 変数への「新しいリストの再束縛」（ns.rows = ns.rows + [...]）は
# 変更ではなく再代入なので許可される、HA テンプレートの標準パターンを使う。
# 返却形式は JSON の行リスト: area 側は [entity_id, area_id, area_name, floor_id, floor_name]、
# label 側は [entity_id, label_id, label_name]。
AREAS_TEMPLATE = (
    "{% set ns = namespace(rows=[]) %}"
    "{% for aid in areas() %}"
    "{% set an = area_name(aid) %}"
    "{% set fid = floor_id(aid) %}"
    "{% set fn = floor_name(aid) %}"
    "{% for e in area_entities(aid) %}"
    "{% set ns.rows = ns.rows + [[e, aid, an, fid, fn]] %}"
    "{% endfor %}"
    "{% endfor %}"
    "{{ ns.rows | tojson }}"
)
LABELS_TEMPLATE = (
    "{% set ns = namespace(rows=[]) %}"
    "{% for lid in labels() %}"
    "{% set ln = label_name(lid) %}"
    "{% for e in label_entities(lid) %}"
    "{% set ns.rows = ns.rows + [[e, lid, ln]] %}"
    "{% endfor %}"
    "{% endfor %}"
    "{{ ns.rows | tojson }}"
)


class CatalogService:
    def __init__(self, path: Path, ha: HAClient):
        self._file = YamlFile(path, _parse, {})
        self._ha = ha
        # area 側と label 側は独立にキャッシュする（片方の失敗が他方を巻き込まない）
        self._area_map_cache: tuple[float, dict] | None = None
        self._label_map_cache: tuple[float, dict] | None = None

    def allowlist(self) -> dict[str, AllowEntry]:
        return self._file.get()

    async def _fetch_rows(self, template: str, kind: str) -> list | None:
        """集合側テンプレートを描画して行リストで返す。失敗時は None（キャッシュしない）。"""
        try:
            raw = json.loads(await self._ha.render_template(template))
        except (HAError, ValueError) as e:
            log.warning("%s の取得に失敗: %s", kind, e)
            return None
        if not isinstance(raw, list):
            log.warning("%s の取得結果が list ではありません: %r", kind, type(raw))
            return None
        return raw

    async def _area_map(self) -> dict:
        """entity_id -> [area_id, area_name, floor_id, floor_name]（HA 全体分）。"""
        now = time.monotonic()
        if self._area_map_cache is not None:
            ts, cached = self._area_map_cache
            if now - ts < ORG_CACHE_TTL_SECONDS:
                return cached
        rows = await self._fetch_rows(AREAS_TEMPLATE, "area")
        if rows is None:
            return {}
        out = {}
        for row in rows:
            if isinstance(row, (list, tuple)) and len(row) >= 5 and isinstance(row[0], str):
                out[row[0]] = [row[1], row[2], row[3], row[4]]
        self._area_map_cache = (now, out)
        return out

    async def _label_map(self) -> dict:
        """entity_id -> [[label_id, label_name], ...]（HA 全体分）。"""
        now = time.monotonic()
        if self._label_map_cache is not None:
            ts, cached = self._label_map_cache
            if now - ts < ORG_CACHE_TTL_SECONDS:
                return cached
        rows = await self._fetch_rows(LABELS_TEMPLATE, "label")
        if rows is None:
            return {}
        out: dict[str, list] = {}
        for row in rows:
            if isinstance(row, (list, tuple)) and len(row) >= 3 and isinstance(row[0], str):
                out.setdefault(row[0], []).append([row[1], row[2]])
        self._label_map_cache = (now, out)
        return out

    async def _lookup_org(self, entity_ids: list[str]) -> dict[str, EntityOrg]:
        """area 側・label 側の一括マップから、要求された entity 分の所属情報を組む。

        どちらか一方の取得が失敗しても、もう一方は返す（失敗した側は未所属扱い、
        キャッシュはされないので次回再取得される）。
        """
        if not entity_ids:
            return {}
        area_map = await self._area_map()
        label_map = await self._label_map()
        out: dict[str, EntityOrg] = {}
        for eid in entity_ids:
            a = area_map.get(eid)
            area_id = area_name = floor_id = floor_name = None
            if isinstance(a, (list, tuple)) and len(a) >= 4:
                area_id, area_name, floor_id, floor_name = a[0], a[1], a[2], a[3]
            labels = tuple(
                (str(pair[0]), str(pair[1]) if len(pair) > 1 and pair[1] else None)
                for pair in (label_map.get(eid) or [])
                if isinstance(pair, (list, tuple)) and pair
            )
            out[eid] = EntityOrg(
                area_id=area_id or None, area_name=area_name or None,
                floor_id=floor_id or None, floor_name=floor_name or None,
                labels=labels,
            )
        return out

    async def _collect(self) -> list[dict]:
        """許可リスト ∩ HA 実在の entity に所属情報を付けた内部表現の一覧。"""
        allow = self.allowlist()
        if not allow:
            return []
        states = {s["entity_id"]: s for s in await self._ha.get_states()}
        present = [e for e in allow if e in states]  # 許可リスト ∩ HA 実在
        orgs = await self._lookup_org(present)
        items = []
        for eid in present:
            items.append({
                "entry": allow[eid],
                "state": states[eid],
                "org": orgs.get(eid, EMPTY_ORG),
            })
        return items

    async def get_catalog(
        self,
        domains: list[str] | None = None,
        areas: list[str] | None = None,
        tags: list[str] | None = None,
        include_attributes: bool = True,
        area_ids: list[str] | None = None,
        labels: list[str] | None = None,
        label_ids: list[str] | None = None,
        group_by: str | None = None,
    ) -> dict:
        dset = {d.lower() for d in domains} if domains else None
        aset = {a.lower() for a in areas} if areas else None
        aidset = {a.lower() for a in area_ids} if area_ids else None
        tset = {t.lower() for t in tags} if tags else None
        lset = {x.lower() for x in labels} if labels else None
        lidset = {x.lower() for x in label_ids} if label_ids else None

        entities = []
        for it in await self._collect():
            entry, st, org = it["entry"], it["state"], it["org"]
            eid = entry.entity_id
            attrs = st.get("attributes") or {}
            if dset and eid.split(".", 1)[0] not in dset:
                continue
            if aset and (org.area_name or "").lower() not in aset:
                continue
            if aidset and (org.area_id or "").lower() not in aidset:
                continue
            if tset and not ({t.lower() for t in entry.tags} & tset):
                continue
            if lset and not ({(n or "").lower() for _, n in org.labels} & lset):
                continue
            if lidset and not ({lid.lower() for lid, _ in org.labels} & lidset):
                continue
            # state（現在値）は返さない。返却リストに載っていること自体が
            # 「許可リストにあり、HA に実在する」ことの確認になる（v0.7.5）。
            # 値を読みたい場合は Varco-JIT の Grant 経由で行うこと。
            item = {
                "entity_id": eid,
                "friendly_name": attrs.get("friendly_name"),
                "description": entry.description,
                "area": org.area_name,
                "area_id": org.area_id,
                "floor_id": org.floor_id,
                "floor_name": org.floor_name,
                "labels": [{"id": lid, "name": name} for lid, name in org.labels],
                "tags": list(entry.tags),
                "history_level": entry.history_level,
            }
            if include_attributes:
                item["device_class"] = attrs.get("device_class")
                item["unit_of_measurement"] = attrs.get("unit_of_measurement")
            entities.append(item)

        if group_by == "area":
            groups: dict[str | None, dict] = {}
            for e in entities:
                g = groups.get(e["area_id"])
                if g is None:
                    g = groups[e["area_id"]] = {
                        "area": e["area"], "area_id": e["area_id"],
                        "floor_id": e["floor_id"], "floor_name": e["floor_name"],
                        "count": 0, "entities": [],
                    }
                g["entities"].append(e)
                g["count"] += 1
            ordered = sorted(groups.values(),
                               key=lambda g: (g["area_id"] is None, (g["area"] or "").lower()))
            return {"count": len(entities), "group_by": "area", "groups": ordered}
        if group_by not in (None, ""):
            log.warning("group_by の不正な値を無視: %r", group_by)
        return {"count": len(entities), "entities": entities}

    async def list_areas(self) -> dict:
        """カタログ掲載 entity の area 一覧（部屋担当エージェントの担当範囲の発見用）。

        返すのは所属の集計だけであり、操作権限の付与ではない。
        未割り当て（HA で area 未設定）の entity は unassigned に分けて返す。
        """
        areas: dict[str, dict] = {}
        unassigned = {"count": 0, "entity_ids": []}
        for it in await self._collect():
            entry, org = it["entry"], it["org"]
            eid = entry.entity_id
            if org.area_id is None:
                unassigned["count"] += 1
                unassigned["entity_ids"].append(eid)
                continue
            a = areas.get(org.area_id)
            if a is None:
                a = areas[org.area_id] = {
                    "area_id": org.area_id, "area": org.area_name,
                    "floor_id": org.floor_id, "floor_name": org.floor_name,
                    "count": 0, "domains": {}, "entity_ids": [],
                }
            a["count"] += 1
            dom = eid.split(".", 1)[0]
            a["domains"][dom] = a["domains"].get(dom, 0) + 1
            a["entity_ids"].append(eid)
        ordered = sorted(areas.values(), key=lambda a: (a["area"] or "").lower())
        return {"count": len(ordered), "areas": ordered, "unassigned": unassigned}
