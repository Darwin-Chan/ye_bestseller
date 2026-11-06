"""Read-only loader and validator for the sales-analysis UI fixture."""
from __future__ import annotations

import copy
import hashlib
import json
from dataclasses import dataclass
from pathlib import Path


class FixtureValidationError(ValueError):
    """The supplied fixture is not safe to use as a test-only data source."""


REQUIRED_FILES = (
    "fixture-manifest.json",
    "checksums.json",
    "data/sku-input.json",
    "data/model-program-state.json",
    "data/manual-groups.json",
    "data/page-snapshot.json",
    "data/observations.json",
)


@dataclass(frozen=True)
class FixtureBundle:
    root: Path
    manifest: dict
    sku_input: dict
    model_state: dict
    manual_groups: dict
    page_snapshot: dict
    observations: dict
    checksums: dict

    @property
    def fixture_id(self) -> str:
        return self.manifest["fixture_id"]

    @property
    def asset_root(self) -> Path:
        return self.root / "assets"

    def asset_path(self, relative_path: str) -> Path:
        """Resolve one fixture asset without allowing traversal outside assets/."""
        if not isinstance(relative_path, str) or not relative_path:
            raise FixtureValidationError("本地图片路径无效")
        candidate = Path(relative_path)
        if candidate.is_absolute() or candidate.anchor or ".." in candidate.parts:
            raise FixtureValidationError("本地图片路径越界")
        if candidate.parts and candidate.parts[0].lower() == "assets":
            candidate = Path(*candidate.parts[1:])
        resolved = (self.asset_root / candidate).resolve()
        try:
            resolved.relative_to(self.asset_root.resolve())
        except ValueError:
            raise FixtureValidationError("本地图片路径越界") from None
        if not resolved.is_file():
            raise FixtureValidationError("本地图片不存在")
        return resolved

    def clone(self) -> dict:
        return {
            "manifest": copy.deepcopy(self.manifest),
            "sku_input": copy.deepcopy(self.sku_input),
            "model_state": copy.deepcopy(self.model_state),
            "manual_groups": copy.deepcopy(self.manual_groups),
            "page_snapshot": copy.deepcopy(self.page_snapshot),
            "observations": copy.deepcopy(self.observations),
        }


def _read_json(root: Path, relative: str) -> dict:
    try:
        return json.loads((root / relative).read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise FixtureValidationError(f"fixture 缺少必需文件：{relative}") from None
    except (OSError, json.JSONDecodeError) as exc:
        raise FixtureValidationError(f"fixture 文件无法读取：{relative}（{exc}）") from None


def _identity_set(records: list[dict]) -> set[str]:
    return {record.get("identity") for record in records if isinstance(record, dict)}


def _validate_checksums(root: Path, checksums: dict) -> None:
    files = checksums.get("files")
    if checksums.get("schema") != 1 or not isinstance(files, dict):
        raise FixtureValidationError("fixture checksums.json 格式无效")
    for relative, expected in files.items():
        path = root / relative
        if not path.is_file():
            raise FixtureValidationError(f"fixture checksum 文件不存在：{relative}")
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        if digest != expected:
            raise FixtureValidationError(f"fixture checksum 不匹配：{relative}")


def load_fixture(root: str | Path) -> FixtureBundle:
    root = Path(root).expanduser().resolve()
    if not root.is_dir():
        raise FixtureValidationError(f"fixture 目录不存在：{root}")
    for relative in REQUIRED_FILES:
        if not (root / relative).is_file():
            raise FixtureValidationError(f"fixture 缺少必需文件：{relative}")

    manifest = _read_json(root, "fixture-manifest.json")
    checksums = _read_json(root, "checksums.json")
    sku_input = _read_json(root, "data/sku-input.json")
    model_state = _read_json(root, "data/model-program-state.json")
    manual_groups = _read_json(root, "data/manual-groups.json")
    page_snapshot = _read_json(root, "data/page-snapshot.json")
    observations = _read_json(root, "data/observations.json")

    if manifest.get("test_only") is not True:
        raise FixtureValidationError("fixture 未声明 test_only=true")
    if manifest.get("llm_allowed") is not False:
        raise FixtureValidationError("fixture 未声明 llm_allowed=false")
    if manifest.get("production_write_allowed") is not False:
        raise FixtureValidationError("fixture 未声明 production_write_allowed=false")
    if manifest.get("model_state_is_replayable") is not True:
        raise FixtureValidationError("fixture 未声明模型状态可回放")

    records = page_snapshot.get("sku_records", [])
    model_sets = model_state.get("sets", [])
    manual = manual_groups.get("groups", [])
    expected_incomplete = set(manifest.get("incomplete_candidate_sets", []))
    if len(records) != 600 or manifest.get("sku_count") != 600:
        raise FixtureValidationError("fixture SKU 数量不是 600")
    if len(model_sets) != 34 or manifest.get("candidate_set_count") != 34:
        raise FixtureValidationError("fixture 候选集数量不是 34")
    if len(manual) != 305 or manifest.get("manual_group_count") != 305:
        raise FixtureValidationError("fixture 人工组数量不是 305")
    if {item.get("set_id") for item in model_sets if item.get("complete") is False} != expected_incomplete:
        raise FixtureValidationError("fixture 未完成候选集状态不一致")

    record_ids = _identity_set(records)
    model_ids = {
        member.get("identity")
        for candidate in model_sets
        for member in candidate.get("members", [])
        if isinstance(member, dict)
    }
    manual_ids = {
        member
        for group in manual
        for member in group.get("members", [])
        if isinstance(member, str)
    }
    if record_ids != model_ids:
        raise FixtureValidationError("fixture 页面 SKU 与模型成员未完全对齐")
    if record_ids != manual_ids:
        raise FixtureValidationError("fixture 页面 SKU 与人工组成员未完全对齐")

    for record in records:
        product = record.get("product", {})
        asset = product.get("asset_path")
        if asset:
            try:
                FixtureBundle(root, manifest, sku_input, model_state, manual_groups,
                              page_snapshot, observations, checksums).asset_path(asset)
            except FixtureValidationError:
                raise
        if not isinstance(record.get("inventory_observations", []), list):
            raise FixtureValidationError("fixture 库存观测字段格式无效")
        if not isinstance(record.get("snapshot_observations", []), list):
            raise FixtureValidationError("fixture 页面观测字段格式无效")

    _validate_checksums(root, checksums)
    return FixtureBundle(root, manifest, sku_input, model_state, manual_groups,
                         page_snapshot, observations, checksums)
