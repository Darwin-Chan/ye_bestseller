"""In-memory analysis service backed only by the validated UI fixture."""
from __future__ import annotations

import copy
import hashlib
import threading
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from uuid import uuid4

from .fixture import FixtureBundle
from .sku_grouping import edit_group as edit_sku_group
from .sku_grouping import identity, refresh as refresh_sku


class FixtureWriteForbidden(PermissionError):
    """Raised when a test-mode request would write production state."""


def _member_ref(member: dict) -> dict:
    return {key: member[key] for key in ("shop_key", "offer_id", "sku_id")}


def _date_points(record: dict, start: str, end: str) -> list[dict]:
    """Return only observed points; missing days are deliberately not synthesized."""
    rows = [row for row in record.get("inventory_observations", [])
            if start <= str(row.get("date", "")) <= end and row.get("stock") is not None]
    rows.sort(key=lambda row: str(row.get("date", "")))
    points = []
    previous = None
    for row in rows:
        stock = row.get("stock")
        sales = max(previous - stock, 0) if previous is not None else 0
        color = "green" if previous is None or stock <= previous else "red"
        points.append({"date": row["date"], "stock": stock, "sales": sales,
                       "color": color, "actual": True})
        previous = stock
    return points


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _image_mime(path: Path) -> str:
    """Detect fixture image content because content-addressed assets have no suffix."""
    header = path.read_bytes()[:16]
    if header.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if header.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if header.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if header[:4] == b"RIFF" and header[8:12] == b"WEBP":
        return "image/webp"
    if header.lstrip().startswith(b"<svg") or b"<svg" in header:
        return "image/svg+xml"
    return "application/octet-stream"


class FixtureAnalysisService:
    """Small service adapter implementing the formal page's API contract.

    It intentionally has no database, matcher, model client, draft store, or output
    directory. State is process-local and starts over from the fixture on restart.
    """

    test_mode = True

    def __init__(self, bundle: FixtureBundle):
        self.bundle = bundle
        self._lock = threading.RLock()
        self._snapshots: dict[str, dict] = {}
        self._jobs: dict[str, dict] = {}
        self._members = self._make_members()
        self._model_snapshot = self._make_model_snapshot()

    def _make_members(self) -> dict[str, dict]:
        members = {}
        for record in self.bundle.page_snapshot["sku_records"]:
            product = copy.deepcopy(record.get("product", {}))
            model = copy.deepcopy(record.get("model_state", {}))
            page_rows = record.get("snapshot_observations", [])
            latest_page = max(page_rows, key=lambda row: str(row.get("collected_at", ""))) if page_rows else None
            member = {
                "identity": record["identity"],
                "shop_key": product.get("shop_key", ""),
                "offer_id": product.get("offer_id", ""),
                "sku_id": product.get("sku_id", ""),
                "product_name": product.get("product_name", ""),
                "raw_sku_name": product.get("raw_sku_name", ""),
                "display_name": product.get("product_name") or product.get("offer_id", ""),
                "product_url": product.get("product_url", ""),
                "merchant_code": product.get("merchant_code"),
                "merchant_codes": product.get("merchant_codes", []),
                "code_ambiguous": product.get("code_ambiguous", False),
                "single_sku": product.get("single_sku"),
                "image_hash": product.get("image_hash"),
                "image_source": product.get("image_source", ""),
                "image_error": product.get("image_error"),
                "observed_at": product.get("observed_at"),
                "observed_date": product.get("observed_date"),
                "observation_complete": product.get("observation_complete"),
                "observation_sku_count": product.get("observation_sku_count"),
                "matching_input": copy.deepcopy(product.get("matching_input")),
                "evidence_note": product.get("evidence_note", ""),
                "image_observed_at": product.get("image_observed_at"),
                "page_observation": copy.deepcopy(latest_page),
                "page_observation_missing": latest_page is None,
                "page_status": latest_page.get("page_status") if latest_page else None,
                "stock": latest_page.get("sku_stock") if latest_page else None,
                "price": latest_page.get("sku_price") if latest_page else None,
                "candidate_groups": [],
                "sales": 0,
                "points": [],
                "shape_switches": [],
                "_inventory": copy.deepcopy(record.get("inventory_observations", [])),
                "_snapshot_observations": copy.deepcopy(record.get("snapshot_observations", [])),
            }
            member.update({key: value for key, value in model.items()
                           if key in {"matching_state", "matching_note", "grouping_basis",
                                      "model_work", "candidate_groups"}})
            asset = product.get("asset_path")
            if asset:
                path = self.bundle.asset_path(asset)
                mime = _image_mime(path)
                import base64
                member["image_data"] = f"data:{mime};base64,{base64.b64encode(path.read_bytes()).decode('ascii')}"
            else:
                member["image_data"] = None
            members[record["identity"]] = member
        return members

    def _group(self, group_id: str, member_ids: list[str], *, confirmed=False,
               manual=False, excluded=False) -> dict:
        members = [_member_ref(self._members[key]) for key in member_ids if key in self._members]
        return {"id": group_id, "members": members, "confirmed": confirmed,
                "adjusted": False, "excluded_group": excluded,
                "manual_reason": "人工排除" if excluded else "", "sales": 0,
                "shop_count": 0, "product_count": 0, "sku_count": len(members),
                "status": "已确认" if confirmed else "待确认", "representative": members[0] if members else None,
                "points": [], "products": [], "merchant_codes": [], "code_conflict": False,
                "grouping_basis": "人工归组" if manual else "暂时独立",
                "added_members": [], "evidence_changed": False,
                "manual_membership": manual, "image_grouping": False}

    def _make_model_snapshot(self) -> dict:
        """Merge candidate-set model groups by connected SKU identity."""
        parent = {key: key for key in self._members}

        def find(key):
            while parent[key] != key:
                parent[key] = parent[parent[key]]
                key = parent[key]
            return key

        def union(left, right):
            left, right = find(left), find(right)
            if left != right:
                parent[right] = left

        for candidate in self.bundle.model_state["sets"]:
            for group in candidate.get("groups", []):
                ids = [item.get("identity") for item in group.get("members", []) if item.get("identity") in parent]
                for key in ids[1:]:
                    union(ids[0], key)
        components = {}
        for key in self._members:
            components.setdefault(find(key), []).append(key)
        groups = []
        for index, ids in enumerate(sorted(components.values(), key=lambda values: values[0]), 1):
            group = self._group(f"model-{index:03d}", ids)
            group["grouping_basis"] = "模型 / 程序回放"
            groups.append(group)
        snapshot = self._base_snapshot("model", "2000-01-01", "2000-01-02", groups)
        for member in snapshot["members"]:
            baseline = self._members[identity(member)]
            member.update({key: copy.deepcopy(baseline.get(key)) for key in
                           ("matching_state", "matching_note", "grouping_basis", "model_work", "candidate_groups")})
        refresh_sku(snapshot)
        return snapshot

    def _base_snapshot(self, state: str, start: str, end: str, groups: list[dict]) -> dict:
        members = [copy.deepcopy(member) for member in self._members.values()]
        for member in members:
            member["points"] = _date_points(member, start, end)
            member["sales"] = sum(point["sales"] for point in member["points"])
            member.pop("_inventory", None)
            member.pop("_snapshot_observations", None)
        snapshot = {"id": "", "start": start, "end": end,
                    "frozen_at": self.bundle.page_snapshot.get("default_test_date", "") + "T00:00:00+00:00",
                    "members": members, "products": [], "shops": copy.deepcopy(self.bundle.page_snapshot.get("shops", [])),
                    "groups": groups, "ranking": [], "matching": {"total": 0}, "dirty": False,
                    "saved_at": None, "member_kind": "sku", "fixture_state": state,
                    "candidate_sets": copy.deepcopy(self.bundle.model_state["sets"]),
                    "incomplete_candidate_sets": list(self.bundle.manifest["incomplete_candidate_sets"]),
                    "limitations": ["测试模式不调用 LLM；模型 / 程序结果来自 fixture 回放"]}
        return snapshot

    def _apply_dates(self, snapshot: dict, start: str, end: str) -> None:
        for member in snapshot["members"]:
            source = self._members[identity(member)]
            member["points"] = _date_points(source, start, end)
            member["sales"] = sum(point["sales"] for point in member["points"])

    def _manual_snapshot(self, start: str, end: str) -> dict:
        groups = []
        for group in self.bundle.manual_groups["groups"]:
            ids = [key for key in group.get("members", []) if key in self._members]
            item = self._group(group["group_id"], ids, confirmed=True, manual=True)
            item["manual_reason"] = "人工参考组"
            groups.append(item)
        snapshot = self._base_snapshot("manual", start, end, groups)
        for member in snapshot["members"]:
            member["matching_state"] = "manual"
            member["matching_note"] = "来自 fixture 人工参考组"
            member["grouping_basis"] = "人工归组"
            member["candidate_groups"] = []
        refresh_sku(snapshot)
        return snapshot

    def _refresh(self, snapshot: dict) -> None:
        refresh_sku(snapshot)
        snapshot["dirty"] = True
        snapshot["fixture_state"] = "manual-edited"

    def settings(self):
        page = self.bundle.page_snapshot
        return {"full_capture_weekday": 1, "machine": "fixture", "member_kind": "sku",
                "test_mode": True, "fixture_id": self.bundle.fixture_id,
                "sku_count": 600, "candidate_set_count": 34, "manual_group_count": 305,
                "default_test_date": page.get("default_test_date"),
                "available_dates": page.get("available_dates", []),
                "incomplete_candidate_sets": self.bundle.manifest["incomplete_candidate_sets"],
                "llm_allowed": False, "production_write_allowed": False}

    def coverage(self, day):
        date.fromisoformat(day)
        rows = {}
        for record in self.bundle.page_snapshot["sku_records"]:
            for observation in record.get("inventory_observations", []):
                if observation.get("date") == day and observation.get("stock") is not None:
                    key = observation.get("shop_key", "")
                    bucket = rows.setdefault(key, {"shop_key": key, "shop_name": observation.get("shop_name", ""), "products": set(), "skus": 0})
                    bucket["products"].add(observation.get("offer_id"))
                    bucket["skus"] += 1
        return [{**row, "products": len(row["products"])} for row in rows.values()]

    def start_job(self, start, end, acknowledged=False):
        date.fromisoformat(start)
        date.fromisoformat(end)
        if start > end:
            raise ValueError("结束日期不能早于开始日期")
        analysis_id = uuid4().hex
        snapshot = self._manual_snapshot(start, end)
        snapshot["id"] = analysis_id
        with self._lock:
            self._snapshots[analysis_id] = snapshot
            self._jobs[analysis_id] = {"id": analysis_id, "state": "ready", "phases": ["冻结测试数据", "回放模型 / 程序状态"],
                                       "phase_index": 2, "start": start, "end": end, "products": 600,
                                       "eligible": 600, "todo": 0, "judged": 0, "failed": 0,
                                       "blocked": 0, "cached_hits": 0, "error": "", "retry": False,
                                       "stop_requested": False, "elapsed_sec": 0, "eta_text": ""}
        return {"id": analysis_id, "state": "ready"}

    def job_state(self, analysis_id):
        with self._lock:
            if analysis_id not in self._jobs:
                raise ValueError("分析已不存在")
            return copy.deepcopy(self._jobs[analysis_id])

    def wait_terminal(self, analysis_id, timeout=None):
        return self.job_state(analysis_id)

    def request_stop(self, analysis_id, *, reason=None):
        return self.job_state(analysis_id)

    def start(self, start, end, acknowledged=False):
        accepted = self.start_job(start, end, acknowledged)
        return self.get(accepted["id"])

    def get(self, analysis_id):
        with self._lock:
            if analysis_id not in self._snapshots:
                raise ValueError("分析已不存在，请重新选择日期")
            return copy.deepcopy(self._snapshots[analysis_id])

    def _snapshot(self, analysis_id):
        try:
            return self._snapshots[analysis_id]
        except KeyError:
            raise ValueError("分析已不存在，请重新选择日期") from None

    def confirm_groups(self, analysis_id, group_ids):
        return self._set_confirmation(analysis_id, group_ids, True)

    def withdraw_groups(self, analysis_id, group_ids):
        return self._set_confirmation(analysis_id, group_ids, False)

    def confirm(self, analysis_id, group_id):
        return self.confirm_groups(analysis_id, [group_id])

    def withdraw(self, analysis_id, group_id):
        return self.withdraw_groups(analysis_id, [group_id])

    def _set_confirmation(self, analysis_id, group_ids, confirmed):
        if not isinstance(group_ids, list) or not group_ids:
            raise ValueError("请选择有效同款组")
        with self._lock:
            snapshot = copy.deepcopy(self._snapshot(analysis_id))
            targets = {group["id"] for group in snapshot["groups"] if group["id"] in set(group_ids)}
            if targets != set(group_ids):
                raise ValueError("同款组不存在")
            if not confirmed:
                affected = {identity(member) for group in snapshot["groups"] if group["id"] in targets
                            for member in group["members"]}
                self._restore_model_closure(snapshot, affected)
                self._refresh(snapshot)
                self._snapshots[analysis_id] = snapshot
                return copy.deepcopy(snapshot)
            for group in snapshot["groups"]:
                if group["id"] in targets:
                    group["confirmed"] = confirmed
                    group["status"] = "已确认" if confirmed else "待确认"
                    group["adjusted"] = True
            self._refresh(snapshot)
            self._snapshots[analysis_id] = snapshot
            return copy.deepcopy(snapshot)

    def _restore_model_closure(self, snapshot: dict, affected: set[str]) -> None:
        """Restore complete model groups for a withdrawn human group's member closure."""
        model_groups = [group for group in self._model_snapshot["groups"]
                        if affected.intersection(identity(member) for member in group["members"])]
        closure = {identity(member) for group in model_groups for member in group["members"]}
        kept = [group for group in snapshot["groups"]
                if not closure.intersection(identity(member) for member in group["members"])]
        restored = [copy.deepcopy(group) for group in model_groups]
        for group in restored:
            group["confirmed"] = False
            group["adjusted"] = False
            group["status"] = "待确认"
            group["grouping_basis"] = "模型 / 程序回放"
        snapshot["groups"] = kept + restored
        by_id = {identity(member): member for member in snapshot["members"]}
        for key in closure:
            baseline = self._model_snapshot["members"]
            source = next((item for item in baseline if identity(item) == key), None)
            if source is not None:
                by_id[key].update({field: copy.deepcopy(source.get(field)) for field in
                                   ("matching_state", "matching_note", "grouping_basis", "candidate_groups", "model_work")})

    def _edit_confirmation(self, analysis_id, operation, *args):
        with self._lock:
            snapshot = copy.deepcopy(self._snapshot(analysis_id))
            operation(snapshot, *args)
            self._refresh(snapshot)
            self._snapshots[analysis_id] = snapshot
            return copy.deepcopy(snapshot)

    def edit_skus(self, analysis_id, action, members, target_id=None):
        from .sku_confirmation import edit_skus
        return self._edit_confirmation(analysis_id, edit_skus, action, members, target_id)

    def edit_parent_groups(self, analysis_id, action, group_ids, target_id=None):
        from .sku_confirmation import edit_parents
        return self._edit_confirmation(analysis_id, edit_parents, action, group_ids, target_id)

    def edit_group(self, analysis_id, action, group_id, member, target_id=None):
        with self._lock:
            snapshot = copy.deepcopy(self._snapshot(analysis_id))
            edit_sku_group(snapshot, action, group_id, member, target_id)
            self._refresh(snapshot)
            self._snapshots[analysis_id] = snapshot
            return copy.deepcopy(snapshot)

    def retry_matching_job(self, analysis_id):
        with self._lock:
            current = self._snapshot(analysis_id)
            replay = copy.deepcopy(self._model_snapshot)
            replay["id"] = analysis_id
            replay["start"], replay["end"] = current["start"], current["end"]
            replay["frozen_at"] = current["frozen_at"]
            self._apply_dates(replay, replay["start"], replay["end"])
            refresh_sku(replay)
            replay["fixture_state"] = "model-replay"
            self._snapshots[analysis_id] = replay
            self._jobs[analysis_id] = {"id": analysis_id, "state": "ready", "phases": ["冻结测试数据", "回放模型 / 程序状态"],
                                       "phase_index": 2, "start": replay["start"], "end": replay["end"], "products": 600,
                                       "eligible": 600, "todo": 0, "judged": 0, "failed": 0, "blocked": 0,
                                       "cached_hits": 0, "error": "", "retry": True, "stop_requested": False,
                                       "elapsed_sec": 0, "eta_text": ""}
        return {"id": analysis_id, "state": "ready"}

    def retry_matching(self, analysis_id, progress=None, stop=None):
        return self.retry_matching_job(analysis_id)

    def draft(self):
        return {"available": False, "test_mode": True}

    def _forbid(self, action: str):
        raise FixtureWriteForbidden(f"测试模式不允许{action}；不会写入生产数据库、缓存或正式输出")

    def save_draft(self, analysis_id):
        self._forbid("保存分析草稿")

    def save_and_view(self, analysis_id):
        self._forbid("保存分析草稿")

    def discard(self, analysis_id):
        self._forbid("恢复或丢弃正式草稿")

    def export(self, analysis_id, html):
        self._forbid("导出正式报告")

    def export_sources(self, analysis_id):
        snapshot = self._snapshot(analysis_id)
        return {"urls": {member["offer_id"]: member.get("product_url", "")
                          for member in snapshot["members"] if member.get("product_url")}}

    def source(self, offer_id):
        for product in self.bundle.page_snapshot.get("products", []):
            if product.get("offer_id") == offer_id:
                return {"url": product.get("product_url")}
        return {"url": None}

    def asset(self, relative_path: str) -> tuple[bytes, str]:
        path = self.bundle.asset_path(relative_path)
        return path.read_bytes(), _image_mime(path)

    def in_flight_job(self):
        return None
