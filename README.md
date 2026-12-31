# ha-muse-automation-mcp

Home Assistant のオートメーションを **「追加専用」** でデプロイするための専用 MCP サーバーです。
AI エージェント（Muse）は HA の長期アクセストークン（LLAT）を持たず、この MCP サーバーの Bearer トークンで
`muse_` で始まるオートメーションを**提案**するだけです。**デプロイされるのは、あなたが HA の承認画面（Ingress）で承認したときだけ**です。

- プロトコル: MCP Streamable HTTP、パス `/mcp/v1`（既定ポート `8099`）
- 公開: Tailscale Service（HTTPS）。HA の 8123 は公開しません
- 実装: Python 3.12+ / 公式 `mcp` SDK（FastMCP, **1.x 系にピン留め**）/ httpx / pydantic / PyYAML

承認画面（「Muse 承認」パネル、v0.7.6 で読みやすく改良）では、各提案が
「いつ・どんな条件で・何をするか」の平易な日本語で表示されます。一覧にも
要約文と期限までの残り時間が出て、詳細では関係する entity の現在値と
カタログ説明文（折りたたみ）を確認できます。定義全体の YAML も
折りたたみで残してあり、承認対象の全フィールドをそのまま確認できます。

## ツール（最大 20 個: オートメーション 8 + スクリプト 5 + ヘルパー 5 + 履歴 2）

| ツール | 種別 | 内容 |
|---|---|---|
| `get_entity_catalog` | 読取 | 許可リストの entity だけをフィルタして返す |
| `list_catalog_areas` | 読取 | カタログ掲載 entity の area（部屋）別集計と未割り当て一覧（v0.7.0） |
| `validate_automation` | 読取 | 検証のみ（書き込みなし） |
| `preview_deployment` | 読取 | 検証 + 正規化済み定義・ID・予測 entity_id |
| `list_managed_automations` | 読取 | ID が `muse_` で始まるものの一覧 |
| `deploy_automation` | 提案 | 検証して「承認待ちの提案」を作るだけ（HA には書き込まない） |
| `delete_managed_automation` | 提案 | `muse_` のみの「削除の承認待ち提案」を作るだけ（承認時に削除前バックアップ） |
| `rollback_deployment` | 提案 | 直近操作の取り消しの「承認待ち提案」を作るだけ |
| `validate_script` | 読取 | スクリプト定義の検証のみ（書き込みなし）。sequence はオートメーションの actions と同じ検証（カタログ＋ポリシー） |
| `preview_script` | 読取 | 検証 + 正規化済み定義・ID・確定 entity_id（`script.<id>`） |
| `list_managed_scripts` | 読取 | 管理台帳に作成記録があり config で読み戻せるスクリプトの一覧（接頭辞だけのものは `unverified_count` に計上） |
| `deploy_script` | 提案 | スクリプト作成の「承認待ち提案」を作るだけ（`scripts_enabled` + `deploy_enabled` のときだけ公開。承認時に作成され台帳に記録） |
| `delete_managed_script` | 提案 | 台帳にあるスクリプトの「削除の承認待ち提案」を作るだけ（同条件で公開。承認時に削除前バックアップ） |
| `validate_helper` | 読取 | ヘルパー定義（共通 {id?, icon?} + ドメイン固有キー、`domain` 引数）の検証のみ |
| `preview_helper` | 読取 | 検証 + 正規化済み定義・確定 entity_id（`<domain>.<id>`） |
| `list_managed_helpers` | 読取 | 管理台帳に作成記録があり実体と state があるヘルパーの一覧 |
| `deploy_helper` | 提案 | ヘルパー作成の「承認待ち提案」を作るだけ（`helpers_enabled` + `deploy_enabled` のときだけ公開） |
| `delete_managed_helper` | 提案 | 台帳にあるヘルパーの「削除の承認待ち提案」を作るだけ（同条件で公開） |
| `summarize_entity_history` | 読取 | 承認済み entity の履歴をサーバー側で集計して返す（`history_enabled` のときだけ公開。下記「履歴」参照） |
| `get_entity_history` | 読取 | 承認済み（level: full）entity の履歴の変化点を返す（同条件で公開） |

**承認・却下は MCP ツールにありません**（Muse からは実行できません）。
書込系 3 ツールは `DEPLOY_ENABLED=true` のときだけ公開されます（**既定は無効**。無効時はツール一覧にも出ません）。
汎用 HA API プロキシ・任意サービス呼び出し・ファイル読み書き・シェル実行のツールはありません。

### Area / Floor / Label（v0.7.0）

各 entity には、Home Assistant 本体の Area / Label Registry 由来の所属情報が付きます。
**正本は HA 本体のみ**で、カタログ YAML では保持しません（旧 `area:` キーは廃止され、
あっても無視されます）。部屋の割り当てや label の付け外しは HA の
「設定 > エリア・ラベル・ゾーン」で行ってください。

- `get_entity_catalog` の各要素に `area`（名前）/ `area_id` / `floor_id` / `floor_name` /
  `labels`（`[{id, name}]`）が付きます。HA で未設定なら area は null、labels は空です
- フィルタ追加: `area_ids`（安定 ID）/ `labels`（名前）/ `label_ids`（ID）。
  既存の `areas`（名前）フィルタも引き続き使えます
- `group_by="area"` で area ごとにグループ化して返します（未割り当ては最後）
- 新ツール `list_catalog_areas`: area 別の件数・domain 内訳・entity_id 一覧と、
  未割り当て（unassigned）を分けて返します。部屋担当エージェントが全カタログを
  読み込む前に自分の担当範囲（area_id）を発見するためのものです

area / label による絞り込みは**発見と担当範囲の切り分け**のためのものであり、
操作権限の判定ではありません。どの entity を直接操作できるかの権限は、
従来どおり Varco-JIT の grant が担います。

**認可に関する明示（外部監査 2026-12-03 への回答）**: `list_catalog_areas` は全 area の
件数と entity_id を返し、`area_ids` フィルタも呼び出し元の担当 area を検証しません。
これは意図した設計です。本サーバーの認証は単一の Bearer トークンで、閲覧範囲は
「カタログ掲載 entity 全体」が単位であり、area はその中での整理軸に過ぎません
（カタログ外の entity は従来どおり一切返りません）。将来、部屋担当エージェントごとに
別トークンを発行して**閲覧範囲自体**を area で制限したくなった場合は、トークンと
許可 area の対応をサーバー側で検証する認可レイヤーが別途必要です。現行の area 機能を
その境界として流用しないでください。

**HA への負荷と取得方式（v0.7.1〜v0.7.3）**: 所属情報は 60 秒キャッシュします
（area / label の変更反映は最大 60 秒遅れます）。取得は entity ごとではなく、
`areas()` / `area_entities()` と `labels()` / `label_entities()` で area・label の
側から一括で行う2リクエストだけです（v0.7.3）。旧方式（entity ごとに
`area_id(e)` / `labels(e)` を呼ぶ）は実機で全件 null になる問題が確認されたため
廃止しました。area 側と label 側は独立に取得・キャッシュされ、片方が失敗しても
もう片方は返ります（失敗した側はキャッシュされず、次回再取得されます）。

### 現在値（state）を返さない（v0.7.5）

`get_entity_catalog` は各 entity の現在値（`state`）を**返しません**（v0.7.5 で除去）。
カタログの役割は「どの entity が存在し、オートメーションから参照できるか」と
付加情報（description / area / labels / history_level）を教えることまでで、
値の読み取りは Varco-JIT の Grant が担います。以前は state を返していたため、
カタログに登録しただけで（Grant の承認なしに）現在値が読めてしまい、Grant の
用途別分離や取消が迂回される状態でした（2026-12-05、ネットワーク監視用 entity で
実際に発生し、オーナーが指摘）。返却リストに載っていること自体が「許可リストに
あり、HA に実在する」ことの確認になります。サーバー内部では実在確認と属性
（friendly_name / device_class / unit_of_measurement）の取得に states を使いますが、
state の値は応答に含めません。これに伴い、従来の `input_text` の state マスクは
不要になりました（値は全ドメインで返しません）。

### 履歴（証拠レイヤー、v0.6.0 / 監査対応 v0.6.1 / 再監査対応 v0.6.2 / 再々監査対応 v0.6.3）

オートメーション設計の根拠として、**所有者が承認した entity の履歴だけ**を読むための読み取り専用ツールです。
Varco 等の外部連携は使わず、HA 公式の history API を Supervisor 経由で読みます。承認は3層です。

**データ源の範囲（v0.6.1 で明示）**: データ源は HA の短期履歴（history/period API）のみです。
長期統計（recorder statistics）経路は実装しておらず、将来課題です。実効期間は
min(`history_max_days`, HA の recorder 保持期間) で、`history_max_days` を大きくしても
長期統計に切り替わることはありません。両ツールの結果には出典として `source: "history_period"` が付きます。

1. **カタログ（entity 単位）**: `entity_catalog.yaml` の各 entity に `history: {level: off|summary|full, attributes: [...]}` を書きます。
   「オートメーションから参照できる」と「履歴を見せてよい」は別の許可で、**未指定は off**（履歴は一切読めません）。
   不正な level や形は off に倒れます。`get_entity_catalog` の各 entity に `history_level` が付きます。
   `attributes` は変化点に含めてよい属性の列挙で、既定は空（属性は渡しません）。
2. **アドオン設定（マスタースイッチ）**: `history_enabled`（既定 false。OFF の間は履歴ツール自体が一覧に出ません）、
   `history_max_days`（既定 7、遡れる上限）、`history_max_points`（既定 2000、1 entity あたりの返却点数上限）。
   環境変数 `HISTORY_ENABLED` / `HISTORY_MAX_DAYS` / `HISTORY_MAX_POINTS` でも指定できます。
   **処理量の上限（v0.6.1 / v0.6.2）**: 返却サイズだけでなく処理量自体も縛ります。`history_max_entities`
   （既定 10、1回の呼び出しで扱う entity 数の上限。超過は呼び出し全体のエラー）、
   `history_max_fetch_points`（既定 20000、後述のチャンク取得の過程で効く処理上限）。
   環境変数 `HISTORY_MAX_ENTITIES` / `HISTORY_MAX_FETCH_POINTS` でも指定できます。
   設定値にはハード上限があります（`history_max_days` ≤30、`history_max_points` ≤10000、
   `history_max_entities` ≤50、`history_max_fetch_points` は 100〜100000。範囲外は起動時エラー）。
   **チャンク取得と拒否の意味論（v0.6.2）**: 取得は最大24時間のチャンクに分割して行い、
   チャンクを足すたびに累積点数を数えます。累積が `history_max_fetch_points` を超えた時点で
   残りのチャンクは取得せず、その entity は `history_too_dense` エラー（上限と、
   その時点で見た点数を含む）になります。**切り捨てた部分データで集計したり
   点を返したりはしません**（部分集計が全期間の値に見えるのを防ぐため）。
   超過の見込み量は最大で「上限を超えたチャンク1回分」までです。なお
   `history_max_fetch_points` はチャンク分割取得の過程で効く**処理上限**であり、
   単一の HA 応答（1チャンク分）のサイズそのものを保証するものではありません。
   **適応的縮小と継ぎ目だけの重複排除（v0.6.3）**: あるチャンクが上限の 1/4 超の
   点を返したら、残りの窓のチャンク幅を半分にします（最小1時間）。これで
   超過の見込み量は減りますが、単一チャンクの応答サイズはそのチャンク幅内の
   HA 側の密度次第であり、厳密な保証にはなりません。チャンク境界の重複排除は
   継ぎ目だけに限定します（新しいチャンクの先頭点が直前チャンクまでの最後の
   点と同一の場合のみ落とす）。同一チャンク内の同一（時刻, state）点は、
   属性更新などの別イベントとして保持します。
   また `hours_back` は有限な数値でなければならず、NaN・無限大・数値でない値は
   `invalid_window` エラーになります（無限大をクランプで最大期間に化けさせない）。
3. **リクエスト単位**: 期間・粒度は上限でクランプされ、`window_clamped` で知らせます。
   監査ログには entity_id・期間・粒度・件数だけを残し、**値は残しません**。

- `summarize_entity_history(entity_ids, hours_back=72, bucket="1h", thresholds=None)`:
  生ログではなくサーバー側集計を返します。数値センサーは count / min / max / 平均 / 中央値 / 最初 / 最後と、
  thresholds を渡した場合は「閾値未満だった秒数・区間・**時間割合 `below_fraction`**（数値として
  カバーできた時間に対する比率、0〜1。区間リストは100件で打ち切り `intervals_truncated` で知らせます）」。
  thresholds は**最大5件**までで、有限な数値以外（NaN・無限大・数値でない値）はエラーになります。
  **統計の意味（v0.6.1 で明示）**: `mean` / `median` は**点ベース**です（記録された各変化点が等しい重み。
  変化が多い時間帯の値が強く反映されます）。状態が続いた時間で重み付けした平均は
  **`time_weighted_mean`** として別に返します（unavailable / unknown の区間は重みから除外）。
  `bucket` を指定すると数値センサーにはバケット別の集計 `buckets`（バケットごとの点ベース mean /
  time_weighted_mean / min / max）も付きます（バケット数は上限200、超過は entity 単位で
  `bucket_limit_exceeded` エラー）。バケットの min / max は、そのバケットに重なった**保持区間**から
  求めます。バケット開始時点で継続中だった値や、バケット内で保持された全ての値が対象です
  （バケット内に変化点が無いバケットでも、継続中の値が min / max / 平均になります）。バイナリ・カテゴリ状態は状態ごとの滞在時間と遷移回数
  （バイナリは日ごとの初回 on・最終 off も）。データ品質として最長欠測ギャップ、unavailable の割合、
  **フリーズ検出**（同一値が「2バケット分」かつ「窓の50%」以上継続）、**単点スパイク検出**
  （前後が近いのに単独で大きく外れた点）も返します。対象外の entity は全体を失敗させず、
  entity 単位で `not_in_catalog` / `history_not_enabled` を返します。
- `get_entity_history(entity_ids, start, end, granularity="raw")`:
  level: **full** の entity だけが対象です（summary は `summary_only` エラー）。
  granularity は raw / 5min / 1h で、5min・1h はバケット内の最後の点に間引きます。
  返すのは state と時刻（＋カタログで許可された属性）だけです。点数が上限を超えたら `truncated: true` で打ち切ります。
- **マスク**: `input_text` の値は履歴でも一切返しません。集計では遷移回数だけ、raw では全点を `"***"` にします
  （カタログ・ヘルパー一覧のマスク方針と同一）。
- **実効上限**: 通常履歴は HA の recorder 保持期間（既定10日）で消えるため、`history_max_days` を
  それより大きくしても、残っている範囲までしか返りません（長期統計への自動切替はありません）。

### スクリプト／ヘルパー拡張（段階導入）

ヘルパー／スクリプト作成は本アドオンの拡張として段階導入します（新規アドオンは作りません）。
Phase S1（v0.2.0、監査対応 v0.2.1）ではスクリプトの読み取り・検証のみでした。
Phase S2（v0.3.0）で作成系 `deploy_script` / `delete_managed_script` を追加しました。アドオン設定
`scripts_enabled`（環境変数 `SCRIPTS_ENABLED`、既定 false）と `deploy_enabled` の両方が ON のときだけ
公開され、どちらも承認待ち提案を作るだけです。承認時の作成は「検証 → 不在確認 → check_config → 作成 →
読み戻し照合 → entity 出現確認」を単一ロックで直列化し、失敗時は削除してロールバックします。作成成功時に
管理台帳へ記録し、削除は台帳にあるものだけ（提案時点の定義を固定し、変わっていれば実行しません）。
承認 UI の一覧・詳細では種別バッジ（作成／削除／ロールバック／スクリプト作成／スクリプト削除）が
色分け表示されます。

S2 監査対応（v0.3.2）: `notify` ドメインを高影響ドメイン（lock / alarm_control_panel と同格）にしました。
同ドメインの対象を指定しても既定では拒否され、`extra_allowed_services` への完全なサービス名の明示
（例: `notify.mobile_app_my_phone`）でのみ許可されます（ワイルドカード `notify.*` は効きません）。
あわせて、台帳登録失敗時に先行保存された作成バックアップへ失敗を明示する記録（`script_deploy_failed`）を
残すこと、削除後の台帳解除が失敗しても削除自体は成功として返し警告と監査に復旧方法を残すことを追加しました。

S2 監査対応（v0.3.1）: 承認時にも `scripts_enabled` を再確認し、OFF の間はスクリプト提案を実行しません
（提案は消費されず、再有効化すれば承認できます）。スクリプト削除は、提案時・承認時の双方で現在定義を
台帳の作成時ハッシュと照合し、作成後に手動変更された定義は削除を拒否します（引き継ぎ＝台帳再登録は未実装）。
バックアップはリソース別（オートメーション: `backups/<id>/` 従来どおり、スクリプト: `backups/script/<id>/`）。
作成後のバックアップ／台帳保存が失敗した場合は HA 上の定義をロールバックし、できない場合は
復旧情報（script_id・手動削除が必要な旨）を監査ログとエラーに残します。
Phase H1（v0.4.0）で `input_boolean` の作成系を追加しました。ヘルパーは REST config API が無いため、
アドオン内から Home Assistant の WebSocket API（StorageCollection: `input_boolean/list|create|delete`）を
使います（認証はアドオン形態では SUPERVISOR_TOKEN のまま。HA トークンは Muse 側に置きません）。
作成・削除の安全策はスクリプトと同型です（承認フロー、台帳必須の削除、台帳ハッシュ照合、
記録込みトランザクションとロールバック、バックアップは `backups/helper/<id>/` に分離、
承認時の `helpers_enabled` 再確認）。entity_id を確定させるため、ヘルパーの表示名は ID と同一に固定します。
対応ドメインは H1 では input_boolean のみで、他ドメイン（input_number 等）は H2 で拡張します。
WebSocket は応答が失われても HA 側で処理が完了していることがあるため、作成・削除コマンドの例外は
即失敗とせず、実体を再照会して結果を確定します（v0.4.1、外部監査対応）。削除側: 実体の消失で成功を
確定し、確認不能なら台帳を触らず `delete_outcome_unknown` と復旧手順を返します。一覧取得の失敗も
「0件」と区別し、`list_managed_helpers` の `errors` で返します。
作成側の補償削除は、作成応答に含まれる StorageCollection の item ID で「今回の作成物」と
証明できる場合だけ行います（v0.4.2、追加監査対応）。再照会した実体の item ID が明確に異なる
場合は他者の同名ヘルパーと確認できるため残し（警告付き）、作成応答を失った／応答に item ID が
無い場合は今回の作成物かどうか自体が分からないため、他者のものと断定もせず `outcome_unknown`
として手動確認に回します（v0.4.3 で分類を是正: item ID 不明は foreign ではなく unknown）。
Phase H2（v0.5.0）で対応ドメインを単純ヘルパー全般へ拡張しました: `input_boolean` / `input_number` /
`input_text` / `input_select` / `input_datetime` / `counter` / `timer` / `schedule`。ツールは
`domain` 引数（既定 `input_boolean`）を取り、定義キーはドメインごとに検証します（例: input_number は
min/max/step/initial/unit_of_measurement/mode、schedule は曜日ごとの {from, to} 時間帯で重なりを禁止）。
定義の正規化（既定値補完・数値の正規化・schedule の時間帯ソート）は作成時と実体からの読み戻しで
同一の関数を通すため、HA が既定値を保存するかどうかに依らず定義ハッシュが安定します。
H2 の外部監査対応（v0.5.1）: (P1) `list_managed_helpers` は `input_text` の現在値を返しません
（`mode=password` や個人情報の手入力があり得るため `"***"` にマスク。他ドメインの state は従来どおり）。
(P2) 検証エラーがある場合は正規化処理に進まず検証結果を返します（不正な schedule 定義で
`KeyError` 等の例外にならないようにし、正規化側の schedule 処理も防御的にしました）。
あわせて `input_text.pattern` に200文字の上限を追加しました。
H2 再監査対応（v0.5.2）: (P1) `get_entity_catalog` でも `input_text` の state を `"***"` に
マスクし、カタログ経由の迂回を塞ぎました（方針: このサーバーの MCP ツールは input_text の
現在値を一切返さない）。(P2) pattern は長さ制限に加えて構造検査を行い、入れ子の量指定子
（`(a+)+` 等）と後方参照を拒否します（完全な ReDoS 検出ではありませんが、古典的な指数爆発の
形を作成時点で弾きます）。(P2 低) schedule / input_select の正規化は型を検査してから処理し、
想定外の実体形状（iterable でない値、型の混在）でも例外になりません。
H2 再監査2回目対応（v0.5.3）: (P2) pattern の検査を「安全な部分集合」の許可制に改めました。
量指定子は単一の原子（文字・文字クラス・.）にだけ付けられ、グループへの繰り返しは
曖昧な選択肢の繰り返し（`(a|aa)+`）も含めて一切受け付けません。後方参照と先読み・後読みも
不可です。この範囲では照合のバックトラッキングが爆発しません。構造検査に使う内部パーサー
（`re._parser`、非公開 API）が使えない環境では、検査なしで通さず fail-closed で pattern 自体を
拒否します。(補足) 承認 UI の提案詳細で参照先 entity の現在値を表示する箇所でも、`input_text`
は `"***"` にマスクし、サーバーのどの画面・ツールからも input_text の現在値を出さない方針に
統一しました。
実機テストでの修正（v0.5.4）: schedule の曜日キーは HA 2026.11 の形式に合わせてフルネーム
（`monday` 〜 `sunday`）にしました。短縮形（`mon` 等）を送ると HA の `schedule/create` が
`invalid_format` で失敗します（HA core の `homeassistant/components/schedule/const.py`
@2026.11.0 の `CONF_ALL_DAYS` で裏取り済み）。なお input_number は実機で作成・
`definition_changed_since_creation=false` を確認済みです。
定義読み戻し（v0.5.5）: 読み取り専用ツール `get_automation_definition` を追加しました。
管理対象（`muse_` 始まり）のオートメーションについて、HA の config API に保存されている
現在の定義をそのまま返し、定義中の `entity_id` 参照の一覧（`referenced_entities`）も付けます。
entity の改名などで参照が古いままになっていないかの確認に使います。管理対象外の ID は
`not_managed` で拒否し、HA への書き込みは一切行いません。内部的には削除提案の
スナップショット用に既にある読み取り経路（`Deployer.current_definition`）をそのまま使います。
作成したヘルパー／スクリプトは `entity_catalog.yaml` に自動追加されません（カタログ入りは所有者の判断）。

2026-11-20 の外部監査への対応（v0.2.1）:
- **管理対象の判定**: `script.muse_*` という接頭辞だけを根拠にしません。管理台帳（`managed_scripts.json`、
  S2 の作成成功時に記録）＋ config API での読み戻し ＋ states の存在がそろったものだけを管理対象とし、
  接頭辞だけ一致するものは `unverified_count` として件数だけ返します。定義が作成後に変わったものは
  `definition_changed_since_creation` フラグで知らせます（S2 の削除・復元はこの照合で書き込みを止めます）。
- **ID 上限の統一**: 検証器・管理判定とも全体最大 100 文字（`muse_` ＋ 95 文字）に統一し、境界値テストを追加。
- **作成の排他制御**: HAClient の create 系（不在確認→POST）をロックで直列化しました。S2 の deployer でも
  承認→作成→読み戻し→ロールバックを単一ロックで直列化します。
- **テンプレート方針**: テンプレートの entity 参照チェックは静的解析（ベストエフォート）であり安全境界では
  ありません。preview はその旨の注記を返し、S2 の承認画面でも警告（`template_partial_analysis`）を
  明示する前提で承認する運用とします。

## ディレクトリ構成

```
.
├── repository.yaml              # アドオンリポジトリ定義
├── muse_automation_mcp/         # ← HA アドオン本体（単体起動も同じコード）
│   ├── config.yaml / Dockerfile / run.sh
│   ├── requirements.txt         # 依存はピン留め
│   ├── entity_catalog.sample.yaml / policy.sample.yaml
│   └── app/                     # config, auth, ha_client, catalog, policy, validation, deployer, proposals, scripts, helpers, history, ui, backup, audit, tools, main
├── tests/                       # モック HA を使う単体テスト（204 件）
└── docs/                        # DESIGN.md / VERIFICATION.md / NOTES.md
```

## インストール

### A. HA アドオン（推奨）

1. このリポジトリを GitHub に push します（`repository.yaml` と `config.yaml` は CheeseWaGyu 用に設定済み）。
2. HA: 設定 → アドオン → アドオンストア → 右上「…」→ リポジトリ → このリポジトリの URL を追加。
3. 「Muse Automation MCP」をインストールして起動します。HA Core へは Supervisor 経由
   （`http://supervisor/core/api`、`SUPERVISOR_TOKEN`）でアクセスするため **LLAT は不要**です。
4. アドオン専用ディレクトリ（ホスト側 `/addon_configs/<リポジトリハッシュ>_muse_automation_mcp/`、
   コンテナ内 `/config`）に `entity_catalog.yaml` を作成します（下記「カタログ許可リスト」）。

### B. 単体常駐（フォールバック）

HA 外のマシン（Raspberry Pi 等）で、同じコードを環境変数で切り替えて動かします。

```bash
cd muse_automation_mcp
python3.12 -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt

# HA 専用ユーザーの LLAT を 0600 のファイルに置く（環境変数 HA_TOKEN でも可）
install -m 600 /dev/null ./ha_token && vi ./ha_token

export HA_URL=http://homeassistant:8123
export HA_TOKEN_FILE=$PWD/ha_token
export CONFIG_DIR=$PWD/config DATA_DIR=$PWD/data
mkdir -p config && cp entity_catalog.sample.yaml config/entity_catalog.yaml   # 実 ID に編集
python -m app.main
```

> **注意（通信の暗号化）**: 単体形態では HA トークンを `HA_URL` へ Bearer で送ります。上記の
> `http://homeassistant:8123` のような平文 HTTP は、HA と同一ホスト上、または Tailscale 等の
> 暗号化された閉域ネットワーク内でのみ使ってください。信頼できないネットワークを経由する場合は
> `https://` のエンドポイントを使ってください（起動時にも警告ログが出ます）。

systemd 例（`/etc/systemd/system/muse-automation-mcp.service`）:

```ini
[Service]
WorkingDirectory=/opt/ha-muse-automation-mcp/muse_automation_mcp
Environment=HA_URL=http://homeassistant:8123 HA_TOKEN_FILE=/etc/muse/ha_token
Environment=CONFIG_DIR=/var/lib/muse/config DATA_DIR=/var/lib/muse/data
ExecStart=/opt/ha-muse-automation-mcp/.venv/bin/python -m app.main
Restart=on-failure
User=muse
```

主な環境変数: `HA_URL` `HA_TOKEN` `HA_TOKEN_FILE` `MCP_TOKEN` `MCP_TOKEN_FILE` `PORT`(8099) `MCP_PATH`(/mcp/v1)
`UI_HOST` `UI_PORT`(8100) `APPROVER_TOKEN_FILE` `PROPOSAL_TTL_HOURS`(24) `MAX_PENDING_PROPOSALS`(20)
`CONFIG_DIR` `DATA_DIR` `CATALOG_PATH` `POLICY_PATH` `DEPLOY_ENABLED` `BACKUP_GENERATIONS`(20) `LOG_LEVEL`。
アドオンでは `deploy_enabled` / `backup_generations` / `log_level` を設定画面から変更できます（環境変数が優先）。

## 承認フロー（Ingress）

```
Muse: deploy_automation ─▶ 検証 OK なら「承認待ち提案」を保存（HA には何も書かない）
あなた: HA サイドバー「Muse 承認」─▶ 内容（トリガー / 条件 / アクション / 関係 entity）を確認
        ├ 承認 ─▶ 再検証 → 不在確認 → check_config → 作成 → 読み戻し確認 → 完了
        └ 却下（理由は任意）─▶ 何も作られない
Muse: list_managed_automations の `proposals` で承認待ち / 承認済み / 却下（理由つき）/ 失敗を確認
```

- **承認 UI は MCP とは別ポート（8100）・別アプリ**です。アドオンでは `ports` に出さず Ingress 経由のみで、
  Supervisor（172.30.32.2）以外からの接続は 403。HA にログインした管理者（`panel_admin: true`）だけがサイドバーに表示されます。
  MCP の Bearer トークンでは入れません。
- **削除・ロールバックも同じ承認制です**。`delete_managed_automation` / `rollback_deployment` も提案を作るだけで、
  承認されるまで実行されません。削除提案は提案時点の定義を、ロールバック提案は対象バックアップを固定し、
  承認時にどちらかが変わっていれば実行しません。ロールバックでは、現在の定義が対象バックアップの `after`
  （その操作直後の定義）と一致することも、照合と実行を同じ排他制御の中で確認します。提案後に HA 上で
  手動編集された定義が、承認で削除されることはありません。
- 提案は不変です。承認ボタンは「あなたが見た内容のハッシュ」を送り、保存済みの提案と一致する場合だけ進みます。
  承認時にも検証を**やり直す**ため、承認までの間に entity が消える等の変化があれば失敗します（失敗は履歴に残り、Muse にも見えます）。
- 提案の有効期限は既定 24 時間（`proposal_ttl_hours`）。期限切れは承認できません。承認待ちの上限は 20 件。
- フォームには CSRF トークンを埋め込み、画面は JavaScript なし・CSP 付きです。承認者名（HA ユーザー）は監査ログに残ります。
- 単体形態では、承認 UI は `127.0.0.1:8100` で待ち受け、HTTP Basic 認証（ユーザー名は任意、パスワードは
  `$CONFIG_DIR/approver_token`。MCP トークンとは別に自動生成）で保護します。リモートから使う場合は SSH ポートフォワード等で転送してください。
- 承認 UI は `DEPLOY_ENABLED=true` のときだけ起動します。

## Tailscale Service として公開する

公開するのは MCP のポート（8099）だけです。承認 UI（8100）は Tailscale に出しません。
本サーバーは「指定ポートで HTTP を待ち受ける」だけです。HTTPS 化は Tailscale 側で行います。
Music Assistant の FastMCP Server と同じ手順で、転送先だけ本サーバーのポートにします。

1. Tailscale 管理画面で Service（例: `svc:ha-automation`）を作成します。
2. サーバーが動くホストで、その Service を `http://127.0.0.1:8099`（アドオンならホストの 8099）へ転送します
   （例: `tailscale serve --service=svc:ha-automation --https=443 http://127.0.0.1:8099`。
   コマンド形式は Tailscale のバージョンで異なるため、Music Assistant で使った手順に合わせてください）。
3. MCP クライアント（Muse）には次を設定します。
   - URL: `https://ha-automation.<tailnet名>.ts.net/mcp/v1`
   - ヘッダ: `Authorization: Bearer <MCP トークン>`

パスは転送時にそのまま渡されます（サーバー側は `/mcp/v1` で受けます。変える場合は `MCP_PATH`）。

## MCP トークンの確認・再生成

- 起動時にトークンが未設定なら、32 バイトの乱数を生成し **権限 0600** で `mcp_token` ファイルに保存します。
  ログには「生成した」という事実とファイルの場所だけを出し、トークン実物は出しません。
- 保存先: アドオン `/config/mcp_token`（ホスト側 `/addon_configs/<...>_muse_automation_mcp/mcp_token`）、
  単体 `$CONFIG_DIR/mcp_token`（`MCP_TOKEN_FILE` で変更可）。
- **確認**: アドオンは File editor / Samba / SSH アドオンで上記ファイルを開きます。単体は `cat "$CONFIG_DIR/mcp_token"`。
- **再生成（ローテーション）**: サーバーを停止 → `mcp_token` を削除 → 起動（新しいトークンが生成される）→
  Muse 側のトークンを更新。旧トークンは即座に無効になります。
- 環境変数 `MCP_TOKEN`（32 文字以上）で明示指定することもできます（その場合ファイルは使われません）。
- 認証は全リクエスト・全パスで `Authorization: Bearer` を検証し、不一致・欠落は 401（定数時間比較）。

## カタログ許可リスト

`entity_catalog.yaml`（編集は再起動なしで次のリクエストから反映）:

```yaml
entities:
  - entity_id: light.living_room_ceiling   # 必須
    area: リビング                          # 任意（HA で area が取れない場合の手動付与／上書き）
    tags: [lighting]                       # 任意
```

- ここに載っていない entity は、HA に実在してもカタログに出ず、オートメーションからの参照も **すべて検証エラー**です。
- ファイルが無い／空／壊れている場合は許可リストが空として扱われ、検証はすべて失敗します（fail-closed）。
- `entity_catalog.sample.yaml` の ID は **実在しないダミー** です。起動時に設定ディレクトリへサンプルが自動コピーされます。

## ポリシー（任意: `policy.yaml`）

既定の許可: 対象 entity と同じドメインのサービス（`light.turn_on` で light を操作等）と
`persistent_notification.create/dismiss`。それ以外（`homeassistant.turn_on`、`script.*` 等）や
`webhook` / `event` トリガーは、`policy.yaml` の `extra_allowed_services` / `extra_allowed_trigger_types` に
**明示した場合のみ**許可されます。例外として、スマホ通知のボタン押下で発火する
`event` トリガー（`event_type: mobile_app_notification_action`、`event_data.action` の明示が必須）だけは
v0.7.7 から既定で許可されます（アクション付き通知のはい/いいえボタン用）。
特定アドオンのイベントだけを通したい場合は、`extra_allowed_trigger_types` に `event` と書く
（全 event_type 許可）代わりに、`extra_allowed_event_types` に正確な event_type を列挙できます
（完全一致のみ、ワイルドカード入りは設定エラーで fail-closed。v0.7.8 から）。また `lock.*` / `alarm_control_panel.*`（物理的に影響が大きい）と
`notify.*`（通知先によっては HA から外部へ送信できるため）は、同ドメインでも既定では許可されず、
`extra_allowed_services` にサービス単位（例: `lock.unlock`、`notify.mobile_app_my_phone`）で明示した場合のみ許可されます。
この3ドメインではワイルドカード（`lock.*`、`notify.*` 等）は効きません。完全なサービス名だけが有効です。
カタログに lock / alarm / notify の entity を載せただけでは許可されません。`cover.*`（カーテン等）は同ドメイン許可のままです。
個別に止めたいサービスは `denied_services`（fnmatch パターン可）に書けます。拒否は許可判定より優先し、
同ドメインの既定許可・`extra_allowed_services`・既定許可サービスより先に効きます。
`extra_allowed_services` / `denied_services` / `extra_allowed_trigger_types` / `extra_allowed_event_types` は必ずリスト形式で書いてください
（1件でも `["..."]` 形式）。文字列のまま書くと設定エラーになり、**policy.yaml の読み込みに失敗した場合は
既定許可には戻らず、すべてのサービスとトリガーを拒否する fail-closed 状態**になります
（検証エラー `policy_load_failed`）。ファイル自体が無い場合は通常の既定ポリシーです。

**信頼境界について（正直な範囲）:** 同ドメイン既定許可は「カタログに載せた entity のドメインのサービス」を
許可する設計です。カタログ自体が所有者の許可リストであり、カタログ外の entity は対象にできません。
ただし、承認された定義が実行されたとき、その HA サービス自体が持つ外部連携（クラウド統合など）までは
このアドオンでは防げません。外部連携を持つ統合の entity をカタログに載せることは、そのドメインの
サービス実行を許可することと同義です。載せたまま個別に止めたい場合は `denied_services` を使ってください。
`homeassistant.restart/stop`、`shell_command.*` などは既定で禁止です。
詳細は `policy.sample.yaml`。

## DEPLOY_ENABLED の切り替え

- アドオン: 設定画面の `deploy_enabled` を ON → 再起動。
- 単体: `export DEPLOY_ENABLED=true`（または `false`）→ 再起動。
- 既定 `false`。無効時は `deploy_automation` / `delete_managed_automation` / `rollback_deployment` がツール一覧に出ません。
  まず読取系だけで運用し、問題なければ段階的に有効化してください。

## 定義の書き方

HA 2024.10+ 記法: `alias`（必須）, `description`, `triggers`, `conditions`, `actions`, `mode`。
**旧記法（`trigger`/`condition`/`action`、`platform`、`service`）は警告つきで正規化して受け付けます**
（`warnings` に `legacy_normalized` が出ます）。新旧が混在して矛盾する場合はエラーです。
ID はサーバーが `muse_<alias の slug>_<ランダム 6 桁>` で生成します。指定する場合は `id: muse_xxx`（`^muse_[a-z0-9_]+$`、全体で最大 100 文字。検証器と管理対象判定で共通の上限です）。

## テスト

```bash
pip install -r requirements-dev.txt
pytest -q          # 204 件。認証 / カタログ / 検証 / create-only / ロールバック / ツール公開面 / 承認フロー / 履歴集計
```

## 関連ドキュメント

- [docs/DESIGN.md](docs/DESIGN.md) 設計概要と解釈
- [docs/VERIFICATION.md](docs/VERIFICATION.md) 実機での動作確認手順
- [docs/NOTES.md](docs/NOTES.md) 割り切り事項・利用者への確認事項
