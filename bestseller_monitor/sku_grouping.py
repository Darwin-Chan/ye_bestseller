"""SKU-level manual grouping and replay helpers.

This module deliberately does not use the legacy product identity or product
judgment ledger.  A SKU member is always identified by shop, offer and
platform SKU id together.
"""
from __future__ import annotations

import json
from hashlib import sha256

from .stock_series import aggregate_points
from .sku_codes import changed_evidence


def identity(member: dict) -> str:
    return json.dumps([member["shop_key"], member["offer_id"], member["sku_id"]], ensure_ascii=False)


def identity_parts(value: str) -> tuple[str, str, str]:
    parts = json.loads(value)
    if len(parts) != 3:
        raise ValueError("无效 SKU 身份")
    return tuple(parts)


def member_key(member: dict) -> tuple[str, str, str]:
    return member["shop_key"], member["offer_id"], member["sku_id"]


def _new_group(member: dict, *, group_id: str | None = None, excluded: bool = False, existing_ids=()) -> dict:
    base = group_id or "sku-" + sha256(identity(member).encode("utf-8")).hexdigest()[:12]
    occupied = set(existing_ids)
    candidate = base
    suffix = 2
    while candidate in occupied:
        candidate = f"{base}-{suffix}"
        suffix += 1
    return {
        "id": candidate,
        "members": [dict(shop_key=member["shop_key"], offer_id=member["offer_id"], sku_id=member["sku_id"])],
        "confirmed": False,
        "adjusted": False,
        "excluded_group": excluded,
        "manual_reason": "人工排除" if excluded else "",
        "sales": 0,
        "shop_count": 0,
        "product_count": 0,
        "sku_count": 1,
        "status": "人工排除" if excluded else "待确认",
    }


def _pair(left: str, right: str) -> list[str]:
    return sorted((left, right))


def _member_map(snapshot: dict) -> dict[str, dict]:
    return {identity(member): member for member in snapshot.get("members", [])}


def _group_member_ids(group: dict) -> list[str]:
    return [identity(member) for member in group["members"]]


def _grouping_basis(group: dict, present: list[dict]) -> str:
    if group.get("excluded_group"):
        return "人工排除"
    if group.get("same_product_grouping"):
        return "商品内默认同款"
    if any(m.get("matching_state") == "recommended" for m in present):
        return "人工归组＋多候选推荐增员" if group.get("manual_membership") else "多候选推荐归组"
    if group.get("image_grouping"):
        return "人工归组＋图文增员" if group.get("manual_membership") else "图文归组"
    if group.get("manual_membership"):
        return "人工归组"
    if any(member.get("matching_state") == "pending_candidates" for member in present):
        return "暂时独立（待候选比较）"
    return "同码归组" if group["merchant_codes"] else "暂时独立"


def summarize_group(group: dict, members: dict[str, dict]) -> None:
    present = [members[key] for key in _group_member_ids(group) if key in members]
    for member in present:
        member["display_name"] = member.get("product_name") or member["offer_id"]
        if member.get("single_sku") is not True and member.get("raw_sku_name"):
            member["display_name"] += " · " + member["raw_sku_name"]
    ordered = sorted(present, key=lambda member: (-member.get("sales", 0), member_key(member)))
    group["representative"] = ({key: ordered[0][key] for key in ("shop_key", "offer_id", "sku_id")} if ordered else None)
    group["points"] = aggregate_points([member["points"] for member in present])
    products = {}
    for member in sorted(present, key=member_key):
        key = (member["shop_key"], member["offer_id"])
        product = products.setdefault(key, dict(shop_key=key[0], offer_id=key[1],
            product_name=member["product_name"], shape_switches=member.get("shape_switches", []), members=[]))
        product["members"].append({field: member[field] for field in ("shop_key", "offer_id", "sku_id")})
    for product in products.values():
        children = [members[identity(ref)] for ref in product["members"]]
        product["sales"] = sum(member.get("sales", 0) for member in children)
        product["points"] = aggregate_points([member["points"] for member in children])
    group["products"] = list(products.values())
    group["sales"] = sum(member.get("sales", 0) for member in present)
    group["shop_count"] = len({member["shop_key"] for member in present})
    group["product_count"] = len({(member["shop_key"], member["offer_id"]) for member in present})
    group["sku_count"] = len(present)
    group["merchant_codes"] = sorted({m.get("merchant_code") for m in present} - {None})
    group["code_conflict"] = len(group["merchant_codes"]) > 1 and any("商家编码" in m.get("evidence_changes", []) for m in present)
    group["grouping_basis"] = _grouping_basis(group, present)
    group["added_members"] = [dict(shop_key=m["shop_key"], offer_id=m["offer_id"], sku_id=m["sku_id"]) for m in present if m.get("added_to_group")]
    group["evidence_changed"] = any(m.get("evidence_changes") for m in present)
    group["status"] = "人工排除" if group.get("excluded_group") else ("已确认" if group.get("confirmed") else "待确认")


def refresh(snapshot: dict) -> None:
    members = _member_map(snapshot)
    seen: set[str] = set()
    for group in snapshot["groups"]:
        unique = []
        for member in group.get("members", []):
            key = identity(member)
            if key in members and key not in seen:
                unique.append({"shop_key": member["shop_key"], "offer_id": member["offer_id"], "sku_id": member["sku_id"]})
                seen.add(key)
        group["members"] = unique
        summarize_group(group, members)
    # A malformed saved draft must not make a member disappear or occur twice.
    for member in snapshot.get("members", []):
        key = identity(member)
        if key not in seen:
            snapshot["groups"].append(_new_group(member, existing_ids=(g["id"] for g in snapshot["groups"])))
            seen.add(key)
    snapshot["groups"] = [group for group in snapshot["groups"] if group["members"]]
    for group in snapshot["groups"]:
        summarize_group(group, members)
    # Keep existing group order for ties; a textual id tie-break would sort sku-1, sku-10, ... and make page selection unstable.
    snapshot["review_order"] = [group["id"] for group in sorted(
        snapshot["groups"], key=lambda group: (-group.get("sku_count", len(group["members"])), -group.get("sales", 0)))]
    snapshot["ranking"] = [group["id"] for group in sorted(
        snapshot["groups"], key=lambda group: (-group.get("sales", 0), group["id"]))]

    from .sku_confirmation import refresh as refresh_confirmation
    refresh_confirmation(snapshot)


def _find(snapshot: dict, group_id: str) -> dict:
    group = next((group for group in snapshot["groups"] if group["id"] == group_id), None)
    if group is None:
        raise ValueError("同款组不存在")
    return group


def bind_manual_members(snapshot: dict, group: dict, *, confirmed: bool = False) -> None:
    """Bind only the current membership; a later automatic addition is not human approval."""
    group.pop("restored_exclusion_only", None)
    group["manual_membership"] = True
    group["manual_members"] = _group_member_ids(group)
    members = _member_map(snapshot)
    for key in group["manual_members"]:
        member = members[key]
        member["grouping_basis"] = "人工排除" if group.get("excluded_group") else "人工归组"
        member["matching_state"] = "manual"
        member["matching_note"] = ""
        if not member.get("recommendation"):
            member["candidate_groups"] = []
        member["added_to_group"] = False
        if confirmed:
            member["evidence_changes"] = []


def edit_group(snapshot: dict, action: str, group_id: str, member: dict, target_id: str | None = None) -> None:
    """Compatibility API for existing clients; all SKU edits use one batch path."""
    if action not in ("move", "rejoin", "remove"):
        raise ValueError("不支持的 SKU 分组操作")
    source = _find(snapshot, group_id)
    if identity(member) not in {identity(ref) for ref in source["members"]}:
        raise ValueError("SKU 已不在当前组，请刷新后重试")
    from .sku_confirmation import edit_skus
    edit_skus(snapshot, "split" if action == "remove" else "move", [member], target_id)
    refresh(snapshot)


def restore_exclusions(snapshot: dict, legacy_keys=None) -> None:
    """Restore legacy excluded SKUs in the working draft, without writing it."""
    excluded = set(snapshot.get("excluded_skus", []))
    excluded.update(identity(ref) for group in snapshot.get("groups", [])
                    if group.get("excluded_group") for ref in group.get("members", []))
    if legacy_keys is not None:
        # Historical exclusions have no authority over a newer, ordinary manual decision.
        claimed = {identity(ref) for group in snapshot.get("groups", [])
                   if not group.get("restored_exclusion_only") and not group.get("excluded_group")
                   and any(group.get(k) for k in ("manual_membership", "adjusted", "confirmed"))
                   for ref in group.get("members", [])}
        excluded.update(set(legacy_keys) - claimed)
    present = set(_member_map(snapshot))
    excluded &= present
    if not excluded:
        return
    for group in list(snapshot.get("groups", [])):
        restored = [ref for ref in group.get("members", []) if identity(ref) in excluded]
        if not restored:
            continue
        was_excluded = group.get("excluded_group") or len(group["members"]) == len(restored)
        group.update(excluded_group=False, manual_reason="", confirmed=False, manual_membership=True)
        if was_excluded:
            group["restored_exclusion_only"] = True
        if len(group["members"]) > 1:
            group["members"] = [ref for ref in group["members"] if identity(ref) not in excluded]
            for ref in restored:
                recovered = _new_group(ref, group_id="sku-restored-" + sha256(identity(ref).encode()).hexdigest()[:12],
                                       existing_ids=(g["id"] for g in snapshot["groups"]))
                recovered["restored_exclusion_only"] = True
                recovered["manual_membership"] = True
                recovered["manual_members"] = _group_member_ids(recovered)
                snapshot["groups"].append(recovered)
        group["manual_members"] = _group_member_ids(group)
    snapshot["excluded_skus"] = []
    snapshot["excluded"] = [pair for pair in snapshot.get("excluded", [])
                            if not any(key in excluded for key in pair)]
    restored_keys = excluded | set(snapshot.get("restored_exclusion_keys", []))
    snapshot["restored_exclusion_keys"] = sorted(restored_keys)
    snapshot["restored_exclusion_count"] = len(restored_keys)
    snapshot["dirty"] = True


def apply_saved(snapshot: dict, saved: dict) -> None:
    """Replay saved SKU decisions without copying product-level decisions.

    Only an exactly unchanged member set can retain confirmation.  A missing
    or newly added SKU keeps the manual grouping where possible but returns the
    affected group to pending confirmation.
    """
    import copy
    saved = copy.deepcopy(saved)
    restore_exclusions(saved)
    if saved.get("restored_exclusion_count"):
        snapshot["restored_exclusion_count"] = saved["restored_exclusion_count"]
        snapshot["restored_exclusion_keys"] = list(saved.get("restored_exclusion_keys", []))
    if snapshot.get("id") == saved.get("id"):
        snapshot["parent_groups"] = copy.deepcopy(saved.get("parent_groups", []))
    members = _member_map(snapshot)
    previous_members = _member_map(saved)
    saved_groups = saved.get("groups", [])
    groups = []
    used: set[str] = set()
    for saved_group in saved_groups:
        if not any(saved_group.get(field) for field in ("manual_membership", "adjusted", "confirmed", "excluded_group")):
            continue
        kept = []
        bound = set(saved_group.get("manual_members", _group_member_ids(saved_group)))
        for member in saved_group.get("members", []):
            key = identity(member)
            if key in members and key in bound and key not in used:
                kept.append({"shop_key": member["shop_key"], "offer_id": member["offer_id"], "sku_id": member["sku_id"]})
                used.add(key)
        if not kept:
            continue
        saved_ids = {identity(member) for member in saved_group.get("members", [])}
        exact = saved_ids == {identity(member) for member in kept} and len(saved_ids) == len(kept)
        group = dict(saved_group)
        group["members"] = kept
        group["manual_members"] = [identity(ref) for ref in kept]
        for ref in kept:
            key = identity(ref)
            before = previous_members.get(key)
            changes = changed_evidence(before, members[key]) if before else ["历史证据缺失"]
            members[key]["evidence_changes"] = sorted(set(changes + (before or {}).get("evidence_changes", [])))
            members[key]["added_to_group"] = bool((before or {}).get("added_to_group"))
        material_change = any(members[identity(ref)].get("evidence_changes") for ref in kept)
        group["confirmed"] = bool(saved_group.get("confirmed")) and exact and not material_change
        group["manual_membership"] = bool(saved_group.get("manual_membership") or saved_group.get("adjusted") or saved_group.get("confirmed") or saved_group.get("excluded_group"))
        group["adjusted"] = False
        group.setdefault("excluded_group", False)
        group.setdefault("manual_reason", "")
        groups.append(group)
    for member in snapshot["members"]:
        if identity(member) not in used:
            groups.append(_new_group(member, existing_ids=(g["id"] for g in groups)))
    snapshot["groups"] = groups
    snapshot["excluded"] = [list(pair) for pair in saved.get("excluded", []) if len(pair) == 2]
    snapshot["excluded_skus"] = sorted(set(saved.get("excluded_skus", [])) | {identity(ref) for group in saved_groups if group.get("excluded_group") for ref in group["members"]})
    # Preserve auditable image evidence only when both endpoints still match the frozen inputs.
    from .sku_matching import evidence_version
    for key, member in members.items():
        before = previous_members.get(key)
        if before and key in used and before.get("recommendation"):
            # Historical recommendation is audit evidence, never a manual override.
            member["recommendation"] = dict(before["recommendation"])
            member["multiple_candidates"] = True
            member["candidate_groups"] = list(before.get("candidate_groups", []))
        if before and evidence_version(before) == evidence_version(member):
            if before.get("program_match"):
                member["program_match"] = copy.deepcopy(before["program_match"])
            member["image_judgments"] = [dict(judgment, cached=True) for judgment in before.get("image_judgments", [])
                if judgment["member"] in members and judgment["member"] in previous_members
                and evidence_version(previous_members[judgment["member"]]) == evidence_version(members[judgment["member"]])]
    refresh(snapshot)
    snapshot["reused_from"] = saved.get("id")
    snapshot["dirty"] = True


def shareable_decisions(snapshot: dict) -> dict:
    """这次保存要带进 SKU 账本的人工决定（跨机共享的账本来源，票 08）。

    只带人工绑定／确认过的组（历史排除恢复的临时组不作为新判断发布），成员取绑定集合
    （`manual_members`，缺省全部成员），带当前证据版本与组 ID——组 ID 随行，跨机回放
    保住之后推荐语境摘要才能对上；未确认的自动中间态、模型结果都不带，账本只装决定。
    非排除判断留下的分离对按身份带（不带版本）；旧排除账本由存储层保留为历史。
    """
    from .sku_matching import evidence_version
    members = _member_map(snapshot)
    groups = []
    for group in snapshot.get("groups", []):
        if group.get("restored_exclusion_only"):
            continue
        if not any(group.get(field) for field in
                   ("manual_membership", "adjusted", "confirmed", "excluded_group")):
            continue
        bound = group.get("manual_members") or _group_member_ids(group)
        pairs = sorted([key, evidence_version(members[key])] for key in bound if key in members)
        if not pairs:
            continue
        groups.append({"members": pairs, "confirmed": bool(group.get("confirmed")),
                       "excluded": bool(group.get("excluded_group")), "group_id": group["id"],
                       "machine_id": ""})
    return {
        "groups": groups,
        "preserve_legacy_exclusions": True,
        "excluded_skus": [[key, ""] for key in sorted(snapshot.get("excluded_skus", []))],
        "excluded_pairs": [[pair[0], pair[1], ""] for pair in
                           sorted({tuple(pair) for pair in snapshot.get("excluded", [])})],
    }


def apply_shared(snapshot: dict, ledger: dict) -> tuple[int, list[dict]]:
    """把 SKU 账本里的共享决定套到当前快照（票 08 的回放口）：本地草稿回放之后、编码规则之前。

    本地人工主张（草稿回放出来的手动组、确认组、排除）永不被覆盖。三类局面：

    - **同族**：本地该组与这条行互为同源版本（成员集与本地组界互为子集、排除旗标一致）——在场子集
      已建立就跳过；成员后来到齐（同一行的在场子集先应用、分片数据补上）或行的成员集
      扩大（来源机在同一条决定上增员）就把余下在场成员补进本地组（成员不重绑、确认按
      下面同一套规矩重算）——不是矛盾。
    - **矛盾**：同一条行与本地主张对不上（成员分属不同组、组 vs 排除、旗标相反）——
      不应用、返回一条回放冲突（由调用方记进 SKU 冲突账），本地一个字不动。
    - **无主张**：按行建立人工组（组 ID 随行、撞了本地已有 ID 就避让）。

    应用语义与 `apply_saved` 同一套规矩：成员与证据版本在本机全对得上才保留 `confirmed`，
    版本对不上（或成员不齐）整组未确认并在成员上标「与共享决定时的证据不一致」。
    返回（应用行数, 冲突）；每条冲突的形状：`{'kind': …, 'incoming': 行, 'local': [本地主张, …]}`，
    行是 `{side, members, confirmed?, excluded?, machine}`；格式化与记账在 `analysis_store`。
    """
    from .analysis_store import CONFLICT_DIFFERENT_GROUPS, CONFLICT_GROUP_VS_EXCLUSION
    from .sku_matching import evidence_version
    members = _member_map(snapshot)
    group_of = {identity(ref): g for g in snapshot["groups"] for ref in g["members"]}
    excluded_skus = set(snapshot.get("excluded_skus", []))
    excluded_pairs = {frozenset(pair) for pair in snapshot.get("excluded", [])}
    applied, conflicts = 0, []

    def claimed(group) -> bool:
        return group is not None and not group.get("restored_exclusion_only") and any(
            group.get(field) for field in ("manual_membership", "excluded_group", "confirmed"))

    def local_group_entry(group) -> dict:
        return {"side": "group", "confirmed": bool(group.get("confirmed")),
                "excluded": bool(group.get("excluded_group")),
                "members": [[identity(ref), evidence_version(members[identity(ref)])]
                            for ref in group["members"] if identity(ref) in members],
                "machine": ""}

    def local_sku_entry(key) -> dict:
        return {"side": "sku", "members": [[key, None]], "machine": ""}

    def incoming(row) -> dict:
        return {"side": "group", "members": [[str(member), version] for member, version in row["members"]],
                "confirmed": bool(row.get("confirmed")), "excluded": bool(row.get("excluded")),
                "machine": row.get("machine_id") or ""}

    def conflict(kind, incoming_entry, local_entries):
        conflicts.append({"kind": kind, "incoming": incoming_entry,
                          "local": sorted(local_entries,
                                          key=lambda entry: json.dumps(entry, sort_keys=True,
                                                                       ensure_ascii=False))})

    def bind_row_group(row, pairs, keys, present, target) -> None:
        """把共享行的在场成员绑成 target 人工组：成员迁移、版本与确认同一套规矩。"""
        for key in present:
            ref = members[key]
            source_group = group_of.get(key)
            if source_group is not None and source_group is not target:
                source_group["members"] = [r for r in source_group["members"] if identity(r) != key]
                if not source_group["members"]:
                    snapshot["groups"].remove(source_group)
            if group_of.get(key) is not target:
                target["members"].append({"shop_key": ref["shop_key"], "offer_id": ref["offer_id"],
                                          "sku_id": ref["sku_id"]})
            group_of[key] = target
        if row.get("excluded"):
            target["excluded_group"] = True
            target["manual_reason"] = "人工排除"
            excluded_skus.update(present)
        exact = len(present) == len(keys)
        versions_ok = exact and all(version == evidence_version(members[key])
                                    for key, version in pairs)
        target["confirmed"] = bool(row.get("confirmed")) and versions_ok
        for key, version in pairs:
            if key in members and version != evidence_version(members[key]):
                members[key]["evidence_changes"] = sorted(
                    set(members[key].get("evidence_changes", []) + ["与共享决定时的证据不一致"]))
        bind_manual_members(snapshot, target, confirmed=target["confirmed"])

    def apply_group_row(row) -> bool:
        """一条共享人工组行：同族补员/跳过、无主张建组、矛盾记冲突。"""
        pairs = [(str(member), version) for member, version in row["members"]]
        keys = [member for member, _ in pairs]
        present = [key for key in keys if key in members]
        if not present:
            return False                               # 成员一个都还没到：等数据到了再来
        claim_groups = {}
        for key in present:
            group = group_of.get(key)
            if claimed(group):
                claim_groups.setdefault(group["id"], group)
        excluded_local = [key for key in present if key in excluded_skus]
        target = None
        if claim_groups or excluded_local:
            single = not excluded_local and len(claim_groups) == 1
            local = next(iter(claim_groups.values())) if single else None
            bound = (set(local.get("manual_members") or _group_member_ids(local))
                     if local is not None else set())
            # 同族＝本地该组是这条行（或它更宽/更窄的同源版本）：界 ⊆ 行 是「先窄后宽」，
            # 行 ⊆ 界 是「本地已把这条行并进更大的组」（来源机自己更新的旧话也算这类）。
            same_lineage = (single and bool(row.get("excluded")) == bool(local.get("excluded_group"))
                            and (bound <= set(keys) or set(keys) <= bound))
            if same_lineage and set(present) <= bound:
                return False                           # 本地已按同一条（或它的在场子集）建立：跳过
            if same_lineage:
                target = local                         # 同族扩员：余下在场成员补进本地组
            else:
                local_entries = [local_group_entry(group) for group in claim_groups.values()]
                local_entries += [local_sku_entry(key) for key in excluded_local]
                kind = (CONFLICT_GROUP_VS_EXCLUSION
                        if excluded_local or any(g.get("excluded_group")
                                                 for g in claim_groups.values())
                        else CONFLICT_DIFFERENT_GROUPS)
                conflict(kind, incoming(row), local_entries)
                return False
        if target is None:
            target = _new_group(members[present[0]], group_id=str(row.get("group_id") or "") or None,
                                excluded=bool(row.get("excluded")),
                                existing_ids=(g["id"] for g in snapshot["groups"]))
            target["members"] = []                     # 成员统一在 bind_row_group 里逐个搬进来
            snapshot["groups"].append(target)
        bind_row_group(row, pairs, keys, present, target)
        return True

    def apply_excluded_sku_row(entry) -> bool:
        """一条共享排除身份：本地已排除即跳过、与本机组矛盾记冲突、其余照加。"""
        key = entry[0]
        if key not in members or key in excluded_skus:
            return False
        group = group_of.get(key)
        if claimed(group):
            if group.get("excluded_group"):
                return False                           # 本地已排除：同一件事
            conflict(CONFLICT_GROUP_VS_EXCLUSION,
                     {"side": "sku", "members": [[key, None]],
                      "machine": entry[-1] if len(entry) > 1 else ""},
                     [local_group_entry(group)])
            return False
        excluded_skus.add(key)
        if group is not None and len(group["members"]) == 1:
            group.update(excluded_group=True, manual_reason="人工排除", manual_membership=True)
        return True

    def apply_excluded_pair_row(entry) -> bool:
        """一条共享排除对：两端同属一个已主张的组才矛盾，其余照加。"""
        left, right = entry[0], entry[1]
        if left not in members or right not in members:
            return False
        pair = frozenset((left, right))
        if pair in excluded_pairs:
            return False
        claimed_group = next((g for g in snapshot["groups"]
                              if claimed(g) and {left, right} <= {identity(r) for r in g["members"]}),
                             None)
        if claimed_group is not None:
            conflict(CONFLICT_GROUP_VS_EXCLUSION,
                     {"side": "pair", "members": [[left, None], [right, None]],
                      "machine": entry[2] if len(entry) > 2 else ""},
                     [local_group_entry(claimed_group)])
            return False
        excluded_pairs.add(pair)
        return True

    for row in sorted(ledger.get("groups", []),
                      key=lambda item: json.dumps(item["members"], ensure_ascii=False)):
        applied += apply_group_row(row)
    for entry in sorted(ledger.get("excluded_skus", []), key=lambda item: item[0]):
        applied += apply_excluded_sku_row(entry)
    for entry in sorted(ledger.get("excluded_pairs", []), key=lambda item: (item[0], item[1])):
        applied += apply_excluded_pair_row(entry)

    snapshot["excluded_skus"] = sorted(excluded_skus)
    snapshot["excluded"] = [sorted(pair) for pair in sorted(excluded_pairs, key=sorted)]
    refresh(snapshot)
    return applied, conflicts


def search_values(member: dict, group: dict, shops: dict[str, str]) -> tuple[str, ...]:
    return (
        member.get("product_name", ""),
        member.get("raw_sku_name", ""),
        member.get("merchant_code") or "",
        *member.get("merchant_codes", []),
        member.get("offer_id", ""),
        member.get("sku_id", ""),
        group.get("id", ""),
        group.get("display_code", ""),
        member.get("shop_key", ""),
        shops.get(member.get("shop_key", ""), ""),
    )



def apply_codes(snapshot: dict) -> None:
    """Resolve only unique legal code targets, without bridging human groups.

    Candidate targets are frozen before adding anyone. An unresolved singleton
    is not a new target for the next SKU with the same code.
    """
    members = _member_map(snapshot)
    excluded_skus = set(snapshot.get("excluded_skus", []))
    for group in snapshot["groups"]:
        if len(group["members"]) == 1 and identity(group["members"][0]) in excluded_skus:
            group.update(excluded_group=True, manual_reason="人工排除", manual_membership=True)
    anchors = [g for g in snapshot["groups"] if g.get("manual_membership") or g.get("excluded_group")]
    protected = {key for group in anchors for key in _group_member_ids(group)}
    excluded = {frozenset(pair) for pair in snapshot.get("excluded", [])}
    codes = {g["id"]: {members[key].get("merchant_code") for key in _group_member_ids(g)} - {None} for g in anchors}
    groups = list(anchors)
    automatic = {}
    for member in snapshot["members"]:
        key = identity(member)
        code = member.get("merchant_code")
        if key not in protected or not member.get("recommendation"):
            member["candidate_groups"] = []
        if key in protected:
            member["matching_state"] = "manual"
            member["matching_note"] = ""
            member["grouping_basis"] = "人工排除" if any(g.get("excluded_group") and key in _group_member_ids(g) for g in anchors) else "人工归组"
            continue
        member["grouping_basis"] = "同码归组" if code else "暂时独立"
        member["matching_state"] = "code_rule" if code else "unjudged"
        member["matching_note"] = "" if code else ("编码有歧义；待图文判断" if member.get("code_ambiguous") else "无有效编码；待图文判断")
        if not code and member.get("image_source") == "missing":
            member["matching_note"] += "；缺少图片证据"
        targets = [g for g in anchors if code and code in codes[g["id"]] and not g.get("excluded_group")
                   and all(frozenset((key, other)) not in excluded for other in _group_member_ids(g))]
        if len(targets) == 1:
            target = targets[0]
            target["members"].append({field: member[field] for field in ("shop_key", "offer_id", "sku_id")})
            target["confirmed"] = False
            member["added_to_group"] = True
        elif len(targets) > 1:
            member["grouping_basis"] = "暂时独立（待候选比较）"
            member["candidate_groups"] = [g["id"] for g in targets]
            member["matching_state"] = "pending_candidates"
            member["matching_note"] = "多个候选，无法确定归属；等待候选比较"
            groups.append(_new_group(member, existing_ids=(g["id"] for g in groups)))
        elif code and code in automatic and all(frozenset((key, other)) not in excluded for other in _group_member_ids(automatic[code])):
            automatic[code]["members"].append({field: member[field] for field in ("shop_key", "offer_id", "sku_id")})
        else:
            group = _new_group(member, existing_ids=(g["id"] for g in groups))
            groups.append(group)
            if code:
                automatic[code] = group
    snapshot["groups"] = groups
    refresh(snapshot)
