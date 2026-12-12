"""管理页后端入口：组装各业务服务，登记计划种类与 HTTP 接口。"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from .admin_corrections import AdminCorrectionService
from .admin_queries import AdminQueryService
from .catalog.admin import CatalogAdminService
from .catalog.batch_images import BatchImagesService
from .catalog.core import CatalogService
from .catalog.importer import CatalogImportService
from .catalog.sync import CatalogSyncService
from .config_admin import ConfigAdminService
from .diagnostics import DiagnosticsService
from .maintenance import MaintenanceService
from .member_detail import MemberDetailService
from .migration import MigrationService
from .pause import ServicePause
from .plans import PlanService
from .storage import SQLiteStorage
from .web.backups import BackupRoutes
from .web.batches import BatchRoutes
from .web.catalog import CatalogRoutes
from .web.config import ConfigRoutes
from .web.diagnostics import DiagnosticsRoutes
from .web.history import HistoryRoutes
from .web.members import MemberRoutes, ScopeRoutes
from .web.plans import PlanRoutes

PLUGIN_NAME = "astrbot_plugin_daily_bonds"
_DEFAULTS = Path(__file__).resolve().parents[1] / "resources" / "defaults"
_RESOURCES = (
    ScopeRoutes,
    MemberRoutes,
    ConfigRoutes,
    CatalogRoutes,
    BatchRoutes,
    HistoryRoutes,
    BackupRoutes,
    DiagnosticsRoutes,
    PlanRoutes,
)


class WebManager:
    """读接口直接查询；写操作先生成计划，核对后再提交。"""

    def __init__(self, context: Any, storage: SQLiteStorage) -> None:
        self.context = context
        self.storage = storage
        data_root = storage.database_path.parent
        # 以下四项由插件入口在运行时就绪后注入。
        self.runtime: Any = None
        self.llm: Any = None
        self.runtime_reset: Any = None
        self.config_saved: Any = None

        self.queries = AdminQueryService(storage)
        self.members = MemberDetailService(storage)
        self.catalog = CatalogAdminService(storage, data_root / "media")
        self.batch_images = BatchImagesService(storage, data_root)
        self.config = ConfigAdminService(storage, lambda: self.llm)
        self.maintenance = MaintenanceService(storage, data_root)
        self.migration = MigrationService(storage)
        self.diagnostics = DiagnosticsService(self)
        self.plans = PlanService(storage)
        self.pause = ServicePause()
        for kinds in (
            AdminCorrectionService(storage).plan_kinds(),
            self.catalog.plan_kinds(),
            self.batch_images.plan_kinds(),
            CatalogImportService(storage, data_root).plan_kinds(),
            CatalogSyncService(storage).plan_kinds(),
            CatalogService(storage, _DEFAULTS, data_root / "media").plan_kinds(),
            self.config.plan_kinds(
                self.batch_images.validate_defaults, self._after_config
            ),
            [
                self.pause.wrap(kind, during_review=True)
                if kind.name == "backup.restore"
                else kind
                for kind in self.maintenance.plan_kinds(self._after_replace)
            ],
            [
                self.pause.wrap(kind, during_review=False)
                for kind in self.migration.plan_kinds(self._after_replace)
            ],
        ):
            self.plans.register(kinds)

    def register(self) -> None:
        for resource in _RESOURCES:
            for path, handler, method, description in resource(self).routes():
                self.context.register_web_api(
                    f"/{PLUGIN_NAME}/{path}", handler, [method], description
                )

    def _after_config(self, result: dict[str, Any]) -> Any:
        """回收已关闭好感度评估的群缓冲。"""

        if self.config_saved is not None:
            return self.config_saved(result["scope_id"])
        return None

    def _after_replace(self, _result: dict[str, Any]) -> None:
        """数据库整体替换后，运行时缓存的周期与成员全部作废。"""

        if self.runtime_reset is not None:
            self.runtime_reset()
