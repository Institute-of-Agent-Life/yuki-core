"""Admission for one trusted Python plugin in an isolated API 10 worker.

Only the current discovery can authorize a load. A worker restart requires
discovery and approval again. The audit store never supplies live grants.
"""
from pathlib import Path

from yuki.plugin_host.approval import PluginApprovalService, PluginApprovalStore
from yuki.plugin_host.extension_registry import ExtensionRegistry
from yuki.plugin_host.loader import PluginLoader
from yuki.plugin_host.manifest import load_manifest
from yuki.plugin_host.models import PluginStatus
from yuki_plugin_sdk.errors import ManifestValidationError
from yuki_plugin_sdk.permissions import PluginPermission


class Admission:
    def __init__(self, directory: Path, store: PluginApprovalStore, version: str):
        self.directory = directory
        self.version = version
        self.service = PluginApprovalService(store)
        self.manifest = None
        self.approval = None
        self.status = PluginStatus.INVALID
        self._generation = 0

    def discover(self):
        self._generation += 1
        self.approval = self.manifest = None
        self.status = PluginStatus.INVALID
        try:
            self.manifest = load_manifest(self.directory, yuki_version=self.version)
        except ManifestValidationError:
            return self.status
        self.status = PluginStatus.PENDING_APPROVAL
        return self.status

    def _current(self, digest):
        if self.manifest is None:
            raise PermissionError("discover a valid plugin first")
        try:
            current = load_manifest(self.directory, yuki_version=self.version)
        except ManifestValidationError:
            current = None
        if current is None or current.manifest_hash != self.manifest.manifest_hash:
            self.discover()
            raise PermissionError("manifest changed")
        if current.manifest_hash != digest:
            raise PermissionError("stale approval request")
        return current

    async def approve(self, digest: str, actor: str, permissions: tuple[PluginPermission, ...]):
        manifest = self._current(digest)
        if self.status != PluginStatus.PENDING_APPROVAL or not isinstance(permissions, tuple):
            raise PermissionError("explicit permissions required for a pending plugin")
        generation = self._generation
        record = await self.service.approve(manifest, approved_by=actor, permissions=permissions)
        self._current(digest)
        if generation != self._generation or self.status != PluginStatus.PENDING_APPROVAL:
            raise PermissionError("discovery or approval changed")
        self.approval = record
        self.status = PluginStatus.APPROVED

    async def enable(self, digest: str):
        manifest = self._current(digest)
        if self.status != PluginStatus.APPROVED or self.approval is None:
            raise PermissionError("current approval required")
        generation = self._generation
        registry = ExtensionRegistry()
        registrar = registry.registrar(manifest.id, self.approval.approved_permissions)
        loaded = PluginLoader().load(self.directory, manifest)
        try:
            await loaded.instance.register(registrar)
            self._current(digest)
            if generation != self._generation or self.status != PluginStatus.APPROVED:
                raise PermissionError('discovery or approval changed')
            self.status = PluginStatus.REGISTERED
            return loaded, registry
        except BaseException:
            PluginLoader.unload(loaded)
            raise
