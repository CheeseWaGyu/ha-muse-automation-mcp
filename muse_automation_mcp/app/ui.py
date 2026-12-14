"""承認 UI（HA Ingress）。サーバー側レンダリングのみ・JavaScript なし。

アクセス制御:
  - アドオン: Supervisor（Ingress プロキシ）のアドレスからの接続だけ許可。HA がログイン済みユーザー
    （panel_admin: true で管理者のみ）を認証してから転送する。MCP の Bearer トークンでは入れない。
  - 単体: localhost 待受 + 承認用トークンによる HTTP Basic 認証（MCP トークンとは別）。
CSRF: 提案ごとの HMAC トークンをフォームに埋め込み、POST で検証する。
"""
from __future__ import annotations

import hashlib
import hmac
import html
import logging
import secrets
from datetime import datetime, timezone
from urllib.parse import parse_qs

import yaml
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import HTMLResponse, RedirectResponse, Response
from starlette.routing import Route

from .config import Settings
from .describe import (MODE_JA, describe_actions,
                       describe_condition, describe_list, describe_trigger,
                       entity_ref, helper_rows, summarize_automation,
                       summarize_script)
from .ha_client import HAClient, HAError
from .proposals import KIND_LABEL, PROPOSAL_ID_RE, ProposalService

log = logging.getLogger("muse.ui")

STATUS_LABEL = {"pending": "承認待ち", "approved": "承認・デプロイ済み", "rejected": "却下",
                "failed": "承認したがデプロイ失敗", "expired": "期限切れ"}

CSS = """
:root{color-scheme:light dark;--bg:#fff;--fg:#1c1c1e;--mut:#6b6b70;--card:#f4f4f6;--bd:#d8d8de;
--ok:#1a7f37;--ng:#c62828;--warn:#9a6700;--pri:#0b6bcb}
@media (prefers-color-scheme:dark){:root{--bg:#18181b;--fg:#ececf0;--mut:#9a9aa3;--card:#232328;--bd:#3a3a42;
--ok:#4cc26a;--ng:#ff7b72;--warn:#e3b341;--pri:#58a6ff}}
body{margin:0;padding:16px;background:var(--bg);color:var(--fg);font:15px/1.5 system-ui,sans-serif;max-width:860px}
h1{font-size:1.25rem;margin:.2em 0 .8em}h2{font-size:1.05rem;margin:1.2em 0 .4em}
a{color:var(--pri)}.card{background:var(--card);border:1px solid var(--bd);border-radius:10px;padding:12px 14px;margin:10px 0}
.mut{color:var(--mut);font-size:.85rem}.badge{display:inline-block;padding:1px 8px;border-radius:99px;border:1px solid var(--bd);font-size:.8rem}
.pending{color:var(--warn)}.approved{color:var(--ok)}.failed,.rejected,.expired{color:var(--ng)}
.k-deploy{color:var(--ok);border-color:var(--ok);font-weight:600}
.k-delete{color:var(--ng);border-color:var(--ng);font-weight:600}
.k-rollback{color:var(--warn);border-color:var(--warn);font-weight:600}
.k-script_deploy{color:var(--pri);border-color:var(--pri);font-weight:600}
.k-script_delete{color:var(--ng);border-color:var(--ng);border-style:dashed;font-weight:600}
.k-helper_deploy{color:#0e9594;border-color:#0e9594;font-weight:600}
.k-helper_delete{color:var(--ng);border-color:var(--ng);border-style:dotted;font-weight:600}
pre{background:var(--bg);border:1px solid var(--bd);border-radius:8px;padding:10px;overflow-x:auto;font-size:.82rem;white-space:pre-wrap;word-break:break-word}
button{font:inherit;padding:10px 18px;border-radius:8px;border:1px solid var(--bd);cursor:pointer;margin:4px 8px 4px 0}
button.ok{background:var(--ok);color:#fff;border-color:var(--ok)}button.ng{background:transparent;color:var(--ng);border-color:var(--ng)}
input[type=text]{font:inherit;width:100%;box-sizing:border-box;padding:8px;border-radius:8px;border:1px solid var(--bd);background:var(--bg);color:var(--fg)}
ul{padding-left:1.2em}.err{color:var(--ng)}.warn-note{color:var(--warn);font-weight:600}
ol{padding-left:1.4em}li{margin:.35em 0}li>ul,li>ol{margin:.2em 0}
.summary-card{border-left:4px solid var(--pri);font-size:1.02rem;line-height:1.7}
.warn-card{border-left:4px solid var(--warn)}
.danger-card{border-left:4px solid var(--ng)}
.ok-card{border-left:4px solid var(--ok)}
.ent code{font-size:.82em;color:var(--mut)}
.row-summary{margin-top:4px;line-height:1.6}
details{margin:10px 0}summary{cursor:pointer;color:var(--pri);font-weight:600;padding:6px 0}
.ent-card{padding:10px 14px}
.ent-head{display:flex;flex-wrap:wrap;gap:8px;align-items:baseline}
.ent-state{margin-left:auto}
table.kv{border-collapse:collapse;margin:8px 0}
table.kv th,table.kv td{text-align:left;padding:5px 14px 5px 0;vertical-align:top}
table.kv th{color:var(--mut);font-weight:600;white-space:nowrap}
.meta-line{line-height:1.9}
"""


def _esc(x) -> str:
    return html.escape("" if x is None else str(x), quote=True)


def _parse_time(value: str) -> datetime | None:
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None


def _fmt_time(value: str) -> str:
    dt = _parse_time(value)
    if dt is None:
        return str(value)[:16]
    return dt.strftime("%Y-%m-%d %H:%M") + (" UTC" if dt.tzinfo else "")


def _relative(value: str, *, future_label: str = "あと", past_label: str = "前") -> str:
    dt = _parse_time(value)
    if dt is None:
        return ""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    seconds = (dt - datetime.now(timezone.utc)).total_seconds()
    future = seconds >= 0
    seconds = abs(seconds)
    if seconds < 3600:
        amount = f"{max(1, round(seconds / 60))}分"
    elif seconds < 86400:
        amount = f"{seconds / 3600:.1f}".rstrip("0").rstrip(".") + "時間"
    else:
        amount = f"{seconds / 86400:.1f}".rstrip("0").rstrip(".") + "日"
    return f"{future_label}{amount}" if future else f"{amount}{past_label}"


def _page(title: str, body: str, base: str) -> HTMLResponse:
    doc = (f'<!doctype html><html lang="ja"><head><meta charset="utf-8">'
           f'<meta name="viewport" content="width=device-width,initial-scale=1">'
           f'<title>{_esc(title)}</title><style>{CSS}</style></head><body>'
           f'<p class="mut"><a href="{_esc(base)}/">← 一覧</a></p>{body}</body></html>')
    return HTMLResponse(doc, headers={
        "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; "
                                   "form-action 'self'; frame-ancestors 'self'; base-uri 'none'",
        "X-Content-Type-Options": "nosniff", "Cache-Control": "no-store",
        "Referrer-Policy": "no-referrer"})


class UIAuthMiddleware:
    def __init__(self, app, *, mode: str, allowed_clients: tuple[str, ...], approver_token: str = ""):
        self.app, self.mode = app, mode
        self.allowed, self.approver_token = allowed_clients, approver_token

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            if scope["type"] == "lifespan":
                await self.app(scope, receive, send)
            return
        client = (scope.get("client") or ("", 0))[0]
        if self.mode == "addon":
            ok = client in self.allowed  # Ingress 経由（Supervisor）以外は拒否
            resp = Response("Forbidden", status_code=403)
        else:
            import base64
            hdr = dict(scope.get("headers", [])).get(b"authorization", b"").decode("latin-1")
            ok = False
            if hdr.lower().startswith("basic "):
                try:
                    _, _, pw = base64.b64decode(hdr[6:]).decode().partition(":")
                    ok = hmac.compare_digest(pw.encode(), self.approver_token.encode())
                except Exception:
                    ok = False
            resp = Response("Unauthorized", status_code=401,
                            headers={"WWW-Authenticate": 'Basic realm="muse-approval"'})
        if not ok:
            log.warning("承認 UI への不正アクセスを拒否: client=%s", client)
            await resp(scope, receive, send)
            return
        await self.app(scope, receive, send)


def create_ui_app(settings: Settings, proposals: ProposalService, ha: HAClient,
                  approver_token: str = "", catalog=None) -> Starlette:
    # catalog: CatalogService（entity 説明文の表示用。無くても UI は動く）
    csrf_secret = secrets.token_bytes(32)  # プロセスごとに変わる（再起動後は画面の再読み込みが必要）

    def csrf(pid: str) -> str:
        return hmac.new(csrf_secret, pid.encode(), hashlib.sha256).hexdigest()

    def base_of(req: Request) -> str:
        raw = req.headers.get("x-ingress-path", "").rstrip("/")
        # 想定外の文字は無視（Ingress は /api/hassio_ingress/<token> を付ける）
        return raw if raw.replace("/", "").replace("_", "").replace("-", "").isalnum() else ""

    def actor_of(req: Request) -> str:
        h = req.headers
        return h.get("x-remote-user-display-name") or h.get("x-remote-user-name") \
            or h.get("x-remote-user-id") or "approver"

    async def form(req: Request) -> dict[str, str]:
        data = parse_qs((await req.body()).decode("utf-8", "replace"), keep_blank_values=True)
        return {k: v[0] for k, v in data.items()}

    def catalog_entries() -> dict:
        try:
            return catalog.allowlist() if catalog is not None else {}
        except Exception:
            return {}

    def proposal_summary(r: dict, names: dict, entries: dict) -> str:
        kind = r.get("kind", "deploy")
        d = r.get("definition") or {}
        if kind == "deploy":
            return summarize_automation(d, names, entries)
        if kind == "script_deploy":
            return summarize_script(d, names, entries)
        if kind == "helper_deploy":
            domain = str(r["automation_id"]).split(".", 1)[0]
            rows = dict(helper_rows(domain, d))
            return f'{_esc(rows.get("種類", domain))}ヘルパー「{_esc(d.get("name") or r["alias"])}」を作成します。'
        if kind in ("delete", "script_delete", "helper_delete"):
            noun = {"script_delete": "スクリプト", "helper_delete": "ヘルパー"}.get(kind, "オートメーション")
            return f'この{noun}を削除します（削除前にバックアップを取ります）。'
        if kind == "rollback":
            target = (r.get("payload") or {}).get("target")
            return ("直近の操作を取り消し、このオートメーションを削除します。" if target is None
                    else "直近の操作を取り消し、バックアップの定義で再作成します。")
        return ""

    async def index(req: Request) -> Response:
        base = base_of(req)
        recs = proposals.store.all()[:50]
        pend = [r for r in recs if r["status"] == "pending"]
        rest = [r for r in recs if r["status"] != "pending"]
        entries = catalog_entries()

        def row(r: dict) -> str:
            kind = r.get("kind", "deploy")
            summary = proposal_summary(r, {}, entries)
            expiry = (f' ・ 期限 {_esc(_fmt_time(r["expires_at"]))}（{_esc(_relative(r["expires_at"]))}）'
                      if r["status"] == "pending" else "")
            warns = len(r.get("warnings") or [])
            warn = f' ・ <span class="warn-note">警告 {warns}件</span>' if warns else ""
            return (f'<div class="card"><a href="{_esc(base)}/p/{_esc(r["proposal_id"])}">'
                    f'<b>{_esc(r["alias"])}</b></a> '
                    f'<span class="badge k-{_esc(kind)}">{_esc(KIND_LABEL.get(kind, kind))}</span> '
                    f'<span class="badge {_esc(r["status"])}">{_esc(STATUS_LABEL.get(r["status"], r["status"]))}</span>'
                    f'<div class="row-summary">{summary}</div>'
                    f'<div class="mut"><code>{_esc(r["automation_id"])}</code> ・ 提案 {_esc(_fmt_time(r["created_at"]))}'
                    f'（{_esc(_relative(r["created_at"]))}）{expiry}{warn}</div></div>')

        body = "<h1>Muse オートメーション承認</h1>"
        body += (f"<h2>承認待ち（{len(pend)}）</h2>"
                 + ("".join(map(row, pend)) or '<p class="mut">承認待ちの提案はありません</p>'))
        body += "<h2>履歴</h2>" + ("".join(map(row, rest)) or '<p class="mut">まだ履歴はありません</p>')
        return _page("Muse 承認", body, base)

    async def detail(req: Request) -> Response:
        base, pid = base_of(req), req.path_params["pid"]
        rec = proposals.store.get(pid) if PROPOSAL_ID_RE.match(pid) else None
        if rec is None:
            return _page("not found", "<h1>提案が見つかりません</h1>", base)
        names: dict[str, tuple] = {}
        try:
            for st in await ha.get_states():
                if st["entity_id"] in rec["referenced_entities"]:
                    ref_state = st.get("state")
                    if st["entity_id"].split(".", 1)[0] == "input_text":
                        # input_text の値は承認 UI でも表示しない（MCP 側のマスクと同方針。
                        # 2026-11-20 H2 再監査の補足対応）
                        ref_state = "***" if ref_state is not None else None
                    names[st["entity_id"]] = (st.get("attributes", {}).get("friendly_name"), ref_state)
        except HAError:
            pass
        entries = catalog_entries()
        d = rec["definition"]
        kind = rec.get("kind", "deploy")
        kind_label = KIND_LABEL.get(kind, kind)
        yml = lambda v: _esc(yaml.safe_dump(v, allow_unicode=True, sort_keys=False).rstrip())
        summary = proposal_summary(rec, names, entries)

        def entity_cards() -> str:
            if not rec["referenced_entities"]:
                return '<p class="mut">なし</p>'
            cards = []
            for e in rec["referenced_entities"]:
                friendly, state = names.get(e, (None, "?"))
                entry = entries.get(e)
                desc = getattr(entry, "description", None)
                tags = getattr(entry, "tags", ()) or ()
                head = entity_ref(e, names, entries)
                state_html = (f'<span class="badge ent-state">現在: {_esc(state)}</span>'
                              if state is not None else "")
                desc_html = ""
                if desc:
                    desc_html = (f'<details><summary>カタログの説明</summary>'
                                 f'<p>{_esc(desc)}</p></details>')
                elif entry is not None:
                    desc_html = '<p class="mut">カタログに説明文は未記入です</p>'
                else:
                    desc_html = '<p class="mut">カタログ未登録のエンティティです</p>'
                tag_html = (" ".join(f'<span class="badge">{_esc(t)}</span>' for t in tags)
                            if tags else "")
                cards.append(f'<div class="card ent-card"><div class="ent-head">{head}'
                             f'{state_html}</div>{desc_html}{tag_html}</div>')
            return "".join(cards)

        def yaml_details(label: str, value) -> str:
            return (f'<details><summary>{_esc(label)}</summary>'
                    f'<pre>{yml(value)}</pre></details>')

        def automation_sections(definition: dict) -> str:
            out = ('<h2>いつ（トリガー）</h2>'
                   + describe_list(definition.get("triggers") or definition.get("trigger"),
                                   describe_trigger, names, entries))
            conditions = definition.get("conditions") or definition.get("condition")
            if conditions:
                out += ('<h2>条件（すべて満たしたときだけ実行）</h2>'
                        + describe_list(conditions, describe_condition, names, entries))
            out += ('<h2>何をする（アクション）</h2>'
                    + describe_actions(definition.get("actions") or definition.get("action"),
                                       names, entries))
            mode = definition.get("mode")
            if mode:
                out += f'<p class="mut">実行モード: {_esc(MODE_JA.get(mode, mode))}</p>'
            return out

        warns = "".join(f'<li>{_esc(w["message"])}</li>' for w in rec["warnings"])
        expiry = (f' ・ 期限 {_esc(_fmt_time(rec["expires_at"]))}（{_esc(_relative(rec["expires_at"]))}）'
                  if rec["status"] == "pending" else "")
        body = (f'<h1>{_esc(rec["alias"])}</h1>'
                f'<p class="meta-line"><span class="badge {_esc(rec["status"])}">{_esc(STATUS_LABEL.get(rec["status"]))}</span> '
                f'<span class="badge k-{_esc(kind)}">{_esc(kind_label)}</span><br>'
                f'<span class="mut"><code>{_esc(rec["automation_id"])}</code> ・ '
                f'提案 {_esc(_fmt_time(rec["created_at"]))}（{_esc(_relative(rec["created_at"]))}）{expiry}</span></p>'
                f'<div class="card summary-card"><b>この提案で起きること</b><br>{summary}</div>')
        if d.get("description"):
            body += f'<p>{_esc(d.get("description"))}</p>'
        if warns:
            body += (f'<div class="card warn-card"><b>⚠ 警告（承認前に確認してください）</b>'
                     f'<ul>{warns}</ul></div>')
        body += '<h2>関係するエンティティ</h2>' + entity_cards()
        if kind == "deploy":
            body += automation_sections(d)
            body += yaml_details("定義全体（承認対象の全フィールド・YAML）", d)
            body += (f'<p class="mut">内容ハッシュ: <code>{_esc(rec["definition_hash"][:16])}…</code></p>')
            approve_text, approve_button = "この内容で HA にオートメーションを作成し、有効にします。", "承認してデプロイ"
        elif kind == "script_deploy":
            body += ('<h2>実行内容（sequence）</h2>'
                     + describe_actions(d.get("sequence"), names, entries))
            if d.get("fields"):
                rows = "".join(
                    f'<tr><th>{_esc(k)}</th><td>{_esc((v or {}).get("description") or "")}'
                    f'{"（必須）" if (v or {}).get("required") else ""}</td></tr>'
                    for k, v in d["fields"].items() if isinstance(v, dict))
                body += f'<h2>フィールド（引数）</h2><table class="kv">{rows}</table>'
            if d.get("mode"):
                body += f'<p class="mut">実行モード: {_esc(MODE_JA.get(d["mode"], d["mode"]))}</p>'
            body += yaml_details("定義全体（承認対象の全フィールド・YAML）", d)
            body += (f'<p class="mut">内容ハッシュ: <code>{_esc(rec["definition_hash"][:16])}…</code></p>')
            approve_text, approve_button = "この内容で HA にスクリプトを作成します。", "承認してスクリプトを作成"
        elif kind == "helper_deploy":
            domain = str(rec["automation_id"]).split(".", 1)[0]
            rows = "".join(f'<tr><th>{_esc(k)}</th><td>{_esc(v)}</td></tr>'
                           for k, v in helper_rows(domain, d))
            body += (f'<h2>作成されるヘルパー</h2><table class="kv">{rows}</table>'
                     + yaml_details("定義全体（YAML）", d)
                     + f'<p class="mut">entity_id: <code>{_esc(rec["automation_id"])}</code> ・ '
                       f'内容ハッシュ: <code>{_esc(rec["definition_hash"][:16])}…</code></p>')
            approve_text, approve_button = "この内容で HA にヘルパーを作成します。", "承認してヘルパーを作成"
        elif kind in ("delete", "script_delete", "helper_delete"):
            noun = {"script_delete": "スクリプト", "helper_delete": "ヘルパー"}.get(kind, "オートメーション")
            body += (
                f'<div class="card danger-card"><b>削除の確認</b>'
                f'<p>承認すると、この{noun}を削除します。削除前にバックアップを取ります。'
                '提案後に定義が変わっていた場合は削除しません。</p></div>'
                '<h2>削除対象の定義（提案時点）</h2>')
            if kind == "delete":
                body += automation_sections(d)
            elif kind == "script_delete":
                body += describe_actions(d.get("sequence"), names, entries)
            else:
                domain = str(rec["automation_id"]).split(".", 1)[0]
                rows = "".join(f'<tr><th>{_esc(k)}</th><td>{_esc(v)}</td></tr>'
                               for k, v in helper_rows(domain, d))
                body += f'<table class="kv">{rows}</table>'
            body += (yaml_details("定義全体（YAML）", d)
                     + f'<p class="mut">内容ハッシュ: <code>{_esc(rec["definition_hash"][:16])}…</code></p>')
            approve_text, approve_button = f"この{noun}を削除します。", "承認して削除"
        else:  # rollback
            payload = rec.get("payload") or {}
            target = payload.get("target")
            effect = ("直近の操作を取り消し、このオートメーションを削除します（作成前に戻します）。"
                        if target is None else
                        "直近の操作を取り消し、下記の定義で再作成します（既に存在する場合は実行しません）。")
            body += (
                '<h2>ロールバック内容</h2>'
                f'<div class="card danger-card"><p>{_esc(effect)}</p>'
                f'<p class="mut">対象バックアップ: {_esc(payload.get("backup_timestamp"))} '
                f'（{_esc(payload.get("backup_operation"))}）'
                '提案後に新しい操作があった場合は実行しません。</p></div>')
            if target is not None:
                body += '<h2>復元する定義</h2>' + automation_sections(target)
                body += yaml_details("復元する定義全体（YAML）", target)
            body += (f'<p class="mut">内容ハッシュ: <code>{_esc(rec["definition_hash"][:16])}…</code></p>')
            approve_text, approve_button = "このロールバックを実行します。", "承認してロールバック"
        if rec["status"] == "pending":
            body += (
                f'<div class="card ok-card"><form method="post" action="{_esc(base)}/p/{_esc(pid)}/approve">'
                f'<input type="hidden" name="csrf" value="{csrf(pid)}">'
                f'<input type="hidden" name="hash" value="{_esc(rec["definition_hash"])}">'
                f'<p><b>承認すると:</b> {_esc(approve_text)}</p>'
                f'<p>{summary}</p>'
                f'<button class="ok" type="submit">{_esc(approve_button)}</button></form></div>'
                f'<div class="card"><form method="post" action="{_esc(base)}/p/{_esc(pid)}/reject">'
                f'<input type="hidden" name="csrf" value="{csrf(pid)}">'
                f'<input type="text" name="reason" maxlength="500" placeholder="却下の理由（任意。Muse に伝わります）">'
                f'<button class="ng" type="submit">却下</button></form></div>')
        elif rec["status"] == "approved" and rec.get("result"):
            if kind in ("delete", "script_delete", "helper_delete"):
                body += '<p class="approved">削除済み</p>'
            elif kind == "rollback":
                body += f'<p class="approved">ロールバック済み: {_esc(rec["result"].get("result"))}</p>'
            else:
                body += f'<p class="approved">作成済み: <code>{_esc(rec["result"].get("entity_id"))}</code></p>'
        elif rec["status"] == "failed" and rec.get("result"):
            body += "<h2>失敗の内容</h2><pre>" + yml(rec["result"].get("errors")) + "</pre>"
        elif rec["status"] == "rejected" and rec.get("reason"):
            body += f'<p>却下理由: {_esc(rec["reason"])}</p>'
        # 実行結果の警告（成功扱いでも手動対応が要るもの。例: 台帳解除失敗時の復旧案内）を
        # 詳細画面でも必ず見せる（2026-11-20 監査対応）
        result_warnings = (rec.get("result") or {}).get("warnings") or []
        if result_warnings:
            body += '<h2>注意（手動対応が必要な場合があります）</h2>' + "".join(
                f'<p class="warn-note">⚠ {_esc(w)}</p>' for w in result_warnings)
        return _page(rec["alias"], body, base)

    async def decide(req: Request, action: str) -> Response:
        base, pid = base_of(req), req.path_params["pid"]
        f = await form(req)
        if not PROPOSAL_ID_RE.match(pid) or not hmac.compare_digest(f.get("csrf", "").encode(), csrf(pid).encode()):
            return Response("CSRF check failed. Reload the page.", status_code=403)
        if action == "approve":
            r = await proposals.approve(pid, f.get("hash", ""), actor_of(req))
        else:
            r = await proposals.reject(pid, f.get("reason", ""), actor_of(req))
        if r.get("error"):
            return _page("error", f'<h1 class="err">{_esc(r["error"])}</h1>', base)
        return RedirectResponse(f"{base}/p/{pid}", status_code=303)

    async def approve(req: Request) -> Response:
        return await decide(req, "approve")

    async def reject(req: Request) -> Response:
        return await decide(req, "reject")

    app = Starlette(routes=[
        Route("/", index),
        Route("/p/{pid}", detail),
        Route("/p/{pid}/approve", approve, methods=["POST"]),
        Route("/p/{pid}/reject", reject, methods=["POST"]),
    ])
    app.add_middleware(UIAuthMiddleware, mode=settings.mode,
                       allowed_clients=settings.ui_allowed_clients, approver_token=approver_token)
    return app
