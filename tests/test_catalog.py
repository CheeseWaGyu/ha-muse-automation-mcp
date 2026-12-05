import pytest

pytestmark = pytest.mark.anyio


async def test_only_allowlisted_and_existing(svc):
    r = await svc.catalog.get_catalog()
    ids = {e["entity_id"] for e in r["entities"]}
    assert ids == {"light.living_ceiling", "sensor.living_temp", "binary_sensor.living_presence"}
    assert "light.secret_bedroom" not in ids   # HA にあるが許可リスト外
    assert "light.ghost" not in ids            # 許可リストにあるが HA に無い
    assert "automation.my_legacy" not in ids


async def test_fields_and_area(svc):
    r = await svc.catalog.get_catalog()
    by = {e["entity_id"]: e for e in r["entities"]}
    # area / floor / labels はすべて HA（template）由来。YAML の area は無視される
    # （conftest の CATALOG_YAML では light.living_ceiling に area: リビング が
    #   残っているが、HA 側の値と一致しているのは HA 由来のため）
    assert by["light.living_ceiling"]["area"] == "リビング"
    assert by["light.living_ceiling"]["area_id"] == "living"
    assert by["light.living_ceiling"]["floor_id"] == "first"
    assert by["light.living_ceiling"]["floor_name"] == "1階"
    assert by["light.living_ceiling"]["labels"] == [{"id": "lighting_main", "name": "Main Lighting"}]
    assert by["sensor.living_temp"]["area"] == "リビング"          # HA（template）由来
    assert by["sensor.living_temp"]["labels"] == [{"id": "climate", "name": "Climate"}]
    assert by["sensor.living_temp"]["device_class"] == "temperature"
    assert by["sensor.living_temp"]["unit_of_measurement"] == "°C"
    # 現在値（state）は返さない（v0.7.5）。値の読み取りは Varco-JIT の Grant の役割で、
    # カタログ登録だけでは読めないこと。リストに載ること自体が実在確認になる
    assert all("state" not in e for e in r["entities"])
    assert by["binary_sensor.living_presence"]["area"] is None
    assert by["binary_sensor.living_presence"]["area_id"] is None
    assert by["binary_sensor.living_presence"]["labels"] == []


async def test_yaml_area_is_ignored(svc, settings):
    """カタログ YAML の area: は廃止。HA の Area 設定だけが返る。"""
    settings.catalog_path.write_text(
        "entities:\n"
        "  - entity_id: sensor.living_temp\n"
        "    area: 存在しない部屋\n", encoding="utf-8")
    r = await svc.catalog.get_catalog()
    by = {e["entity_id"]: e for e in r["entities"]}
    assert by["sensor.living_temp"]["area"] == "リビング"  # HA 由来
    assert by["sensor.living_temp"]["area_id"] == "living"


async def test_area_and_label_filters(svc):
    r = await svc.catalog.get_catalog(area_ids=["living"])
    assert {e["entity_id"] for e in r["entities"]} == {"light.living_ceiling", "sensor.living_temp"}
    r = await svc.catalog.get_catalog(area_ids=["kitchen"])
    assert r["entities"] == []
    r = await svc.catalog.get_catalog(labels=["climate"])
    assert [e["entity_id"] for e in r["entities"]] == ["sensor.living_temp"]
    r = await svc.catalog.get_catalog(label_ids=["lighting_main"])
    assert [e["entity_id"] for e in r["entities"]] == ["light.living_ceiling"]
    r = await svc.catalog.get_catalog(area_ids=["living"], labels=["climate"])  # AND
    assert [e["entity_id"] for e in r["entities"]] == ["sensor.living_temp"]


def test_org_templates_avoid_inplace_mutation():
    """HA の ImmutableSandboxedEnvironment では dict.update 等のインプレース変更が
    SecurityError になる（v0.7.3 の実機全件失敗の原因）。テンプレートに含めない。"""
    from app.catalog import AREAS_TEMPLATE, LABELS_TEMPLATE
    for tpl in (AREAS_TEMPLATE, LABELS_TEMPLATE):
        assert ".update(" not in tpl and ".append(" not in tpl and ".extend(" not in tpl
        assert "ns.rows = ns.rows +" in tpl  # 再束縛パターンであること


async def test_org_lookup_is_bulk_and_cached(svc, fake):
    """v0.7.3: 所属情報は area / label の集合側から一括取得し、TTL キャッシュする。"""
    def template_calls():
        return [c for c in fake.calls if c[1] == "template"]

    fake.calls.clear()
    await svc.catalog.get_catalog()
    await svc.catalog.get_catalog()
    assert len(template_calls()) == 2  # area 側 + label 側の2回だけ。2回目は両方キャッシュ


async def test_org_partial_failure_is_not_cached(svc, fake):
    """監査対応 (v0.7.2) + v0.7.3: 片側の取得が失敗しても、もう片側は返る。

    失敗した側は未所属扱いになり、キャッシュされない（次回再取得される）。
    成功した側は通常どおりキャッシュされる。
    """
    fake.org_fail_marker = "label_entities"  # label 側だけ失敗させる
    svc.catalog._area_map_cache = None
    svc.catalog._label_map_cache = None
    r = await svc.catalog._lookup_org(["sensor.living_temp"])
    assert r["sensor.living_temp"].area_id == "living"   # area 側は返る
    assert r["sensor.living_temp"].labels == ()          # label 側は未所属扱い
    assert svc.catalog._label_map_cache is None          # 失敗した側はキャッシュされない
    assert svc.catalog._area_map_cache is not None       # 成功した側はキャッシュされる

    fake.org_fail_marker = None
    r = await svc.catalog._lookup_org(["sensor.living_temp"])
    assert r["sensor.living_temp"].labels == (("climate", "Climate"),)  # 再取得で復旧
    assert svc.catalog._label_map_cache is not None


async def test_group_by_area(svc):
    r = await svc.catalog.get_catalog(group_by="area")
    assert r["count"] == 3 and r["group_by"] == "area"
    groups = r["groups"]
    assert groups[0]["area_id"] == "living" and groups[0]["count"] == 2
    assert groups[-1]["area_id"] is None and groups[-1]["count"] == 1  # 未割り当ては最後
    assert groups[-1]["entities"][0]["entity_id"] == "binary_sensor.living_presence"


async def test_list_areas(svc):
    r = await svc.catalog.list_areas()
    assert r["count"] == 1
    (a,) = r["areas"]
    assert a["area_id"] == "living" and a["area"] == "リビング"
    assert a["floor_name"] == "1階" and a["count"] == 2
    assert a["domains"] == {"light": 1, "sensor": 1}
    assert set(a["entity_ids"]) == {"light.living_ceiling", "sensor.living_temp"}
    assert r["unassigned"] == {"count": 1, "entity_ids": ["binary_sensor.living_presence"]}


async def test_filters(svc):
    r = await svc.catalog.get_catalog(domains=["light"])
    assert [e["entity_id"] for e in r["entities"]] == ["light.living_ceiling"]
    r = await svc.catalog.get_catalog(areas=["リビング"])
    assert {e["entity_id"] for e in r["entities"]} == {"light.living_ceiling", "sensor.living_temp"}
    r = await svc.catalog.get_catalog(tags=["presence"])
    assert [e["entity_id"] for e in r["entities"]] == ["binary_sensor.living_presence"]
    r = await svc.catalog.get_catalog(domains=["sensor"], tags=["lighting"])  # AND
    assert r["entities"] == []


async def test_include_attributes_false(svc):
    r = await svc.catalog.get_catalog(include_attributes=False)
    assert all("device_class" not in e and "unit_of_measurement" not in e for e in r["entities"])


async def test_description_is_returned_as_value(svc):
    """YAML の description がコメントではなく値として返ること。未記入は None。"""
    r = await svc.catalog.get_catalog()
    by = {e["entity_id"]: e for e in r["entities"]}
    assert by["light.living_ceiling"]["description"] == "リビングの天井照明。オン／オフできる。"
    # 前後の空白は除去される
    assert by["sensor.living_temp"]["description"] == "リビングの室温センサー（前後の空白は除去される）"
    assert by["binary_sensor.living_presence"]["description"] is None
    # description は HA 属性ではないので include_attributes=False でも返る
    r2 = await svc.catalog.get_catalog(include_attributes=False)
    by2 = {e["entity_id"]: e for e in r2["entities"]}
    assert by2["light.living_ceiling"]["description"] == "リビングの天井照明。オン／オフできる。"


async def test_missing_or_broken_file_is_empty(svc, settings):
    settings.catalog_path.write_text("{{{ not yaml", encoding="utf-8")
    assert (await svc.catalog.get_catalog())["entities"] == []
    settings.catalog_path.unlink()
    assert (await svc.catalog.get_catalog())["entities"] == []


async def test_no_state_value_in_catalog(svc, settings, fake):
    """v0.7.5: カタログは現在値を一切返さない（全ドメイン共通）。

    旧仕様では input_text だけ "***" マスクで、他ドメインは平文だったため、
    カタログ登録だけで Varco-JIT Grant を迂回して値が読めた。秘密値を持つ
    input_text と通常センサーの両方で、値も state キー自体も出ないことを確認する。
    """
    import json as _json
    fake.states["input_text.muse_note"] = {
        "state": "catalog-secret", "attributes": {"friendly_name": "Note"}}
    settings.catalog_path.write_text(
        "entities:\n"
        "  - entity_id: input_text.muse_note\n"
        "  - entity_id: sensor.living_temp\n", encoding="utf-8")
    r = await svc.catalog.get_catalog()
    dumped = _json.dumps(r, ensure_ascii=False)
    assert "catalog-secret" not in dumped
    assert "21.5" not in dumped  # sensor.living_temp の現在値も出ない
    assert all("state" not in e for e in r["entities"])
    assert {e["entity_id"] for e in r["entities"]} == {
        "input_text.muse_note", "sensor.living_temp"}  # 実在確認としては返る
