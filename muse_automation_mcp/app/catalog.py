"""カタログ許可リスト（YAML）と、HA の状態・area / floor / label との照合。

area / floor / label の正本は Home Assistant 本体（Area / Label Registry）であり、
カタログ YAML では保持しない（旧 `area:` キーは廃止され、あっても無視する）。
カタログが持つのは「どの entity を AI に見せてよいか」の許可リストと、
description / tags / history のようなカタログ固有の付加情報だけである。
area による絞り込みは発見・担当範囲の切り分けのためのものであり、
操作権限の判定ではない（権限は Varco-JIT 側が担う）。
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


# 所属情報（area / floor / label）は滅多に変わらないため短時間キャッシュし、
# Template API への要求は ORG_CHUNK 件ずつに分割する（大規模カタログでの
# HA 負荷対策、外部監査 2026-12-03 の指摘への対応）。
ORG_CACHE_TTL_SECONDS = 60.0
ORG_CHUNK_SIZE = 100


class CatalogService:
    def __init__(self, path: Path, ha: HAClient):
        self._file = YamlFile(path, _parse, {})
        self._ha = ha
        self._org_cache: tuple[float, tuple[str, ...], dict[str, EntityOrg]] | None = None

    def allowlist(self) -> dict[str, AllowEntry]:
        return self._file.get()

    async def _lookup_org(self, entity_ids: list[str]) -> dict[str, EntityOrg]:
        """REST の template API で area / floor / labels を引く。

        ID は検証済みの安全な文字だけ。labels(e) は label_id のリストを返すため、
        名前は label_ids と並行に label_names（同じ順序）として受け取り Python 側で組にする。
        取得に失敗した場合は空（すべて未所属）として扱い、カタログ自体は返す。
        要求は ORG_CHUNK_SIZE 件ずつに分割し、結果は ORG_CACHE_TTL_SECONDS 秒
        キャッシュする（同一 entity 集合に対する再取得を避ける）。
        ただしチャンクが1つでも失敗したら、不完全な結果を正常な結果として
        キャッシュしない（外部監査 2026-12-03 第2報への対応）: キャッシュは
        更新せず、従来の全体失敗時と同じく全件未所属（空）を返す。
        """
        if not entity_ids:
            return {}
        key = tuple(entity_ids)
        now = time.monotonic()
        if self._org_cache is not None:
            ts, cached_key, cached = self._org_cache
            if cached_key == key and now - ts < ORG_CACHE_TTL_SECONDS:
                return cached
        out: dict[str, EntityOrg] = {}
        for start in range(0, len(entity_ids), ORG_CHUNK_SIZE):
            chunk = entity_ids[start:start + ORG_CHUNK_SIZE]
            part = await self._lookup_org_chunk(chunk)
            if part is None:
                log.warning("area / label の取得が一部失敗したため、結果をキャッシュせず全件未所属として扱います")
                return {}
            out.update(part)
        self._org_cache = (now, key, out)
        return out

    async def _lookup_org_chunk(self, entity_ids: list[str]) -> dict[str, EntityOrg] | None:
        """1チャンク分の所属情報を引く。失敗時は None（呼び出し元が判定する）。"""
        ids_literal = ",".join(f'"{e}"' for e in entity_ids)
        per_entity = (
            '"{{ e }}": {'
            '"area_id": {{ area_id(e) | tojson }}, '
            '"area_name": {{ area_name(e) | tojson }}, '
            '"floor_id": {{ floor_id(e) | tojson }}, '
            '"floor_name": {{ floor_name(e) | tojson }}, '
            '"label_ids": {{ labels(e) | tojson }}, '
            '"label_names": {{ labels(e) | map(\'label_name\') | list | tojson }}'
            '}'
        )
        tpl = (
            "{" + "{% for e in [" + ids_literal + "] %}"
            + per_entity +
            "{% if not loop.last %},{% endif %}"
            "{% endfor %}" + "}"
        )
        try:
            raw = json.loads(await self._ha.render_template(tpl))
        except (HAError, ValueError) as e:
            log.warning("area / label の取得に失敗: %s", e)
            return None
        out: dict[str, EntityOrg] = {}
        if not isinstance(raw, dict):
            log.warning("area / label の取得結果が dict ではありません: %r", type(raw))
            return None
        for eid, v in raw.items():
            if not isinstance(v, dict):
                continue
            label_ids = v.get("label_ids") or []
            label_names = v.get("label_names") or []
            labels = tuple(
                (str(lid), str(label_names[i]) if i < len(label_names) and label_names[i] else None)
                for i, lid in enumerate(label_ids) if isinstance(lid, str)
            )
            out[eid] = EntityOrg(
                area_id=v.get("area_id") or None,
                area_name=v.get("area_name") or None,
                floor_id=v.get("floor_id") or None,
                floor_name=v.get("floor_name") or None,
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
            state_value = st.get("state")
            if eid.split(".", 1)[0] == "input_text":
                # input_text の値は秘密情報になり得る（mode=password 等）ため返さない。
                # list_managed_helpers 側のマスクと同方針（2026-11-20 H2 再監査 P1:
                # カタログ経由の迂回を塞ぐ）
                state_value = "***" if state_value is not None else None
            item = {
                "entity_id": eid,
                "friendly_name": attrs.get("friendly_name"),
                "description": entry.description,
                "area": org.area_name,
                "area_id": org.area_id,
                "floor_id": org.floor_id,
                "floor_name": org.floor_name,
                "labels": [{"id": lid, "name": name} for lid, name in org.labels],
                "state": state_value,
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
