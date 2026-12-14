"""エントリポイント: python -m app.main"""
from __future__ import annotations

import asyncio
import contextlib
import logging
import shutil
import signal
import sys
from pathlib import Path

import uvicorn

from .audit import AuditLog
from .auth import (BearerAuthMiddleware, TokenError, load_or_create_approver_token,
                   load_or_create_token)
from .backup import BackupStore
from .catalog import CatalogService
from .config import ConfigError, Settings, load_settings
from .deployer import Deployer
from .ha_client import HAClient
from .helpers import (HelperDeployer, HelperLedger, HelperManager, HelperValidator,
                      WSHelperCollection, websocket_url)
from .history import HistoryService
from .policy import PolicyLoader
from .proposals import ProposalService
from .scripts import ScriptDeployer, ScriptLedger, ScriptManager
from .tools import Services, build_mcp
from .ui import create_ui_app
from .validation import AutomationValidator, ScriptValidator

log = logging.getLogger("muse")


def build_services(settings: Settings, ha: HAClient, helper_collection=None) -> Services:
    catalog = CatalogService(settings.catalog_path, ha)
    policy = PolicyLoader(settings.policy_path)
    validator = AutomationValidator(ha, catalog, policy)
    deployer = Deployer(settings, ha, validator, AuditLog(settings.audit_path),
                        BackupStore(settings.backup_dir, settings.backup_generations))
    script_validator = ScriptValidator(ha, catalog, policy)
    script_ledger = ScriptLedger(settings.data_dir / "managed_scripts.json")
    script_manager = ScriptManager(ha, script_validator, ledger=script_ledger)
    # バックアップはリソース別に分ける（2026-11-20 監査対応）: オートメーションは従来の
    # backup_dir/<id>/（既存の実機バックアップと互換のため移さない）、スクリプトは
    # backup_dir/script/<id>/。同 ID の別リソースで世代管理が混ざらないようにする。
    script_backups = BackupStore(settings.backup_dir / "script", settings.backup_generations)
    script_deployer = ScriptDeployer(settings, ha, script_validator, deployer._audit,
                                     script_backups, script_ledger)
    # ヘルパー（H1: input_boolean）: StorageCollection は WebSocket 経由。
    # 接続は利用時に遅延するので、ここではクライアント object を作るだけ。
    collection = helper_collection or WSHelperCollection(
        websocket_url(settings.ha_api_base), settings.ha_token)
    helper_validator = HelperValidator(ha, collection)
    helper_ledger = HelperLedger(settings.data_dir / "managed_helpers.json")
    helper_manager = HelperManager(ha, collection, helper_validator, ledger=helper_ledger)
    helper_backups = BackupStore(settings.backup_dir / "helper", settings.backup_generations)
    helper_deployer = HelperDeployer(settings, ha, collection, helper_validator,
                                     deployer._audit, helper_backups, helper_ledger)
    proposals = ProposalService(settings, validator, deployer, deployer._audit,
                                script_validator=script_validator,
                                script_deployer=script_deployer,
                                helper_validator=helper_validator,
                                helper_deployer=helper_deployer)
    history = HistoryService(settings, catalog, ha, deployer._audit)
    return Services(catalog, deployer, validator, proposals,
                    script_validator=script_validator, script_manager=script_manager,
                    script_deployer=script_deployer,
                    helper_validator=helper_validator, helper_manager=helper_manager,
                    helper_deployer=helper_deployer, history=history)


def create_app(settings: Settings, ha: HAClient | None = None, svc: Services | None = None):
    """MCP 用アプリ（Bearer 認証）。承認 UI は別ポート・別アプリ（create_ui_app）。"""
    token = load_or_create_token(settings)
    ha = ha or HAClient(settings.ha_api_base, settings.ha_token)
    mcp = build_mcp(settings, svc or build_services(settings, ha))
    app = mcp.streamable_http_app()
    app.add_middleware(BearerAuthMiddleware, token=token)
    return app


class _Server(uvicorn.Server):
    """シグナルは main 側でまとめて処理する（複数サーバー同時起動のため）。"""

    @contextlib.contextmanager
    def capture_signals(self):
        yield


async def _serve_all(servers: list[_Server]) -> None:
    loop = asyncio.get_running_loop()

    def stop() -> None:
        for s in servers:
            s.should_exit = True

    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, stop)
    await asyncio.gather(*(s.serve() for s in servers))


def _copy_samples(settings: Settings) -> None:
    """編集用のサンプルを設定ディレクトリへ置く（本番ファイルは作らない＝許可リストは空のまま）。"""
    here = Path(__file__).resolve().parent.parent
    settings.config_dir.mkdir(parents=True, exist_ok=True)
    for name in ("entity_catalog.sample.yaml", "policy.sample.yaml"):
        src, dst = here / name, settings.config_dir / name
        if src.exists() and not dst.exists():
            shutil.copy(src, dst)


def main() -> None:
    try:
        settings = load_settings()
    except ConfigError as e:
        print(f"設定エラー: {e}", file=sys.stderr)
        sys.exit(2)
    logging.basicConfig(level=settings.log_level.upper(),
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    for noisy in ("httpx", "httpcore"):
        logging.getLogger(noisy).setLevel(logging.WARNING)

    _copy_samples(settings)
    ha = HAClient(settings.ha_api_base, settings.ha_token)
    svc = build_services(settings, ha)
    try:
        app = create_app(settings, ha, svc)
        approver = load_or_create_approver_token(settings) \
            if settings.deploy_enabled and settings.mode != "addon" else ""
    except TokenError as e:
        log.error("%s", e)
        sys.exit(2)
    log.info("起動: %s / deploy_enabled=%s / scripts_enabled=%s / helpers_enabled=%s / history_enabled=%s / path=%s",
             settings, settings.deploy_enabled, settings.scripts_enabled,
             settings.helpers_enabled, settings.history_enabled, settings.mcp_path)
    if settings.mode == "standalone" and settings.ha_api_base.startswith("http://"):
        log.warning("HA への接続が平文 HTTP です。HA トークンが暗号化されずに送られるため、"
                    "同一ホストまたは Tailscale 等の閉域ネットワーク内でのみ使用してください")
    if not settings.catalog_path.exists():
        log.warning("%s がありません。許可リストは空（すべて拒否）です。サンプルをコピーして編集してください",
                    settings.catalog_path)

    def cfg(a, host, port):
        return uvicorn.Config(a, host=host, port=port, log_level="warning", access_log=False)

    servers = [_Server(cfg(app, settings.host, settings.port))]
    if settings.deploy_enabled:  # 承認 UI はデプロイ有効時のみ（別ポート・別認証）
        ui = create_ui_app(settings, svc.proposals, ha, approver, catalog=svc.catalog)
        servers.append(_Server(cfg(ui, settings.ui_host, settings.ui_port)))
        log.info("承認 UI: %s:%s（%s）", settings.ui_host, settings.ui_port,
                 "Ingress" if settings.mode == "addon" else "Basic 認証・承認用トークン")
    asyncio.run(_serve_all(servers))


if __name__ == "__main__":
    main()
