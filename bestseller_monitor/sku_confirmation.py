"""Current-analysis SKU edits and two-level review; never shared as parent decisions."""
from __future__ import annotations

import copy
from uuid import uuid4

from .sku_grouping import identity, bind_manual_members, _new_group


def assign_display_code(snapshot, group):
    """Allocate once per draft; the ledger also retains deleted codes."""
    if group.get("display_code"):
        return
    used = set(snapshot.setdefault("used_group_display_codes", []))
    used.update(str(g.get("display_code") or g["id"]) for g in
                snapshot.get("groups", []) + snapshot.get("parent_groups", []))
    alphabet = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ"
    for number in range(1, 36 ** 4):
        n, code = number, ""
        while n:
            n, digit = divmod(n, 36)
            code = alphabet[digit] + code
        if code not in used:
            group["display_code"] = code
            snapshot["used_group_display_codes"].append(code)
            return
    raise ValueError("分组展示编码已用尽")


def ensure_parent_groups(snapshot, evidence=()):
    """Add only missing parents, using pairwise model evidence for new analyses."""
    groups = snapshot.get("groups", [])
    assigned = {gid for parent in snapshot.get("parent_groups", []) for gid in parent.get("children", [])}
    member_groups = {identity(ref): group["id"] for group in groups for ref in group["members"]}
    positive, negative = set(), set()
    for left, right, same in evidence:
        a, b = member_groups.get(left), member_groups.get(right)
        if a and b and a != b:
            (positive if same else negative).add(frozenset((left, right)))
    def supported(a, b):
        left = next(g for g in groups if g['id'] == a)
        right = next(g for g in groups if g['id'] == b)
        edges = [frozenset((identity(x), identity(y))) for x in left['members'] for y in right['members']]
        return bool(edges) and all(edge in positive and edge not in negative for edge in edges)
    candidates = []
    for group in groups:
        gid = group["id"]
        if gid in assigned:
            continue
        cluster = next((c for c in candidates if all(supported(gid, other) for other in c)), None)
        if cluster is None:
            candidates.append([gid])
        else:
            cluster.append(gid)
    parents = snapshot.setdefault("parent_groups", [])
    for children in candidates:
        parent = dict(id="parent-" + uuid4().hex[:12], children=children, confirmed=False, source="machine")
        assign_display_code(snapshot, parent)
        parents.append(parent)


def refresh(snapshot):
    if not snapshot.get("_defer_parent_groups"):
        ensure_parent_groups(snapshot)
    members = {identity(m): m for m in snapshot.get("members", [])}
    groups = {g["id"]: g for g in snapshot["groups"]}
    for group in groups.values():
        first = members[identity(group["members"][0])]
        group["name"] = " · ".join(str(first.get(k) or "").strip() for k in
                                    ("merchant_code", "product_name", "raw_sku_name") if str(first.get(k) or "").strip()) or first["sku_id"]
        group["parent_id"] = None
    used = set()
    parents = []
    for parent in snapshot.get("parent_groups", []):
        children = [gid for gid in parent.get("children", []) if gid in groups and gid not in used]
        if not children:
            continue
        signature = [[gid, groups[gid]["name"], [identity(ref) for ref in groups[gid]["members"]]] for gid in children]
        if parent.get("content_signature") != signature or any(not child_ready(groups[gid]) for gid in children):
            parent["confirmed"] = False
        parent.update(children=children, name=groups[children[0]]["name"], content_signature=signature)
        for gid in children:
            groups[gid]["parent_id"] = parent["id"]
        used.update(children)
        parents.append(parent)
    snapshot["parent_groups"] = parents
    snapshot["confirmation_version"] = 1
    pending = sum(not child_ready(g) for g in groups.values())
    unassigned = len(groups) - len(used)
    pending_parents = sum(not p.get("confirmed") for p in parents)
    reasons = []
    if pending:
        reasons.append(f"{pending} 个子层待确认或有未处理冲突")
    if unassigned:
        reasons.append(f"{unassigned} 个子层待归母层")
    if pending_parents:
        reasons.append(f"{pending_parents} 个母层待确认")
    snapshot["confirmation_gate"] = dict(ready=not reasons, pending_children=pending,
        unassigned=unassigned, pending_parents=pending_parents, reasons=reasons)


def child_ready(group):
    return bool(group.get("confirmed")) and not group.get("conflicts") and not group.get("excluded_group")


def edit_skus(snapshot, action, refs, target_id=None):
    if action not in ("move", "split"):
        raise ValueError("不支持的 SKU 批量操作")
    if not isinstance(refs, list) or not refs or not all(isinstance(ref, dict) for ref in refs):
        raise ValueError("请选择有效 SKU；整批未执行")
    try:
        keys = [identity(ref) for ref in refs]
    except (KeyError, TypeError):
        raise ValueError("SKU 身份无效；整批未执行") from None
    if len(set(keys)) != len(keys):
        raise ValueError("SKU 选择重复；整批未执行")
    source_of = {identity(ref): g for g in snapshot["groups"] for ref in g["members"]}
    if any(key not in source_of for key in keys):
        raise ValueError("部分 SKU 已不存在；整批未执行")
    target = next((g for g in snapshot["groups"] if g["id"] == target_id), None)
    if action == "move" and (target is None or any(source_of[key] is target for key in keys)):
        raise ValueError("部分 SKU 已在目标子层或目标不存在；整批未执行")
    if action == "split":
        target = _new_group(refs[0], group_id="sku-manual-" + uuid4().hex[:12])
        assign_display_code(snapshot, target)
        target["members"] = []
        snapshot["groups"].append(target)
    sources = {source_of[key]["id"]: source_of[key] for key in keys}
    actual = {identity(ref): ref for g in sources.values() for ref in g["members"]}
    for source in sources.values():
        source["members"] = [ref for ref in source["members"] if identity(ref) not in keys]
    target["members"].extend(copy.deepcopy(actual[key]) for key in keys)
    for group in list(sources.values()) + [target]:
        group.update(confirmed=False, adjusted=True, excluded_group=False, manual_reason="")
        bind_manual_members(snapshot, group)
    snapshot["excluded"] = [pair for pair in snapshot.get("excluded", []) if not set(keys).intersection(pair)]
    snapshot["groups"] = [g for g in snapshot["groups"] if g["members"]]
    snapshot["dirty"] = True


def edit_parents(snapshot, action, ids, target_id=None):
    if not isinstance(ids, list) or not ids or not all(isinstance(gid, str) for gid in ids) or len(set(ids)) != len(ids):
        raise ValueError("请选择有效且不重复的条目；整批未执行")
    refresh(snapshot)
    parents = {p["id"]: p for p in snapshot["parent_groups"]}
    groups = {g["id"]: g for g in snapshot["groups"]}
    if action in ("confirm", "withdraw"):
        if any(pid not in parents for pid in ids):
            raise ValueError("母层不存在；整批未执行")
        if action == "confirm" and any(not child_ready(groups[gid]) for pid in ids for gid in parents[pid]["children"]):
            raise ValueError("母层包含未确认子层或未处理冲突；整批未执行")
        for pid in ids:
            parents[pid]["confirmed"] = action == "confirm"
            parents[pid]["source"] = "manual"
    elif action in ("create", "move", "remove"):
        if any(gid not in groups for gid in ids):
            raise ValueError("部分子层不存在；整批未执行")
        target = parents.get(target_id)
        if action == "move" and (target is None or any(groups[gid]["parent_id"] == target_id for gid in ids)):
            raise ValueError("部分子层已在目标母层或目标不存在；整批未执行")
        if action == "remove" and any(groups[gid]["parent_id"] is None for gid in ids):
            raise ValueError("部分子层尚未归母层；整批未执行")
        for parent in parents.values():
            if set(ids).intersection(parent["children"]):
                parent["children"] = [gid for gid in parent["children"] if gid not in ids]
                parent["confirmed"] = False
                parent["source"] = "manual"
        if action in ("create", "remove"):
            target = dict(id="parent-" + uuid4().hex[:12], children=[], confirmed=False)
            assign_display_code(snapshot, target)
            snapshot["parent_groups"].append(target)
        target["children"].extend(ids)
        target["confirmed"] = False
        target["source"] = "manual"
    else:
        raise ValueError("不支持的母层操作")
    snapshot["dirty"] = True
    refresh(snapshot)


def record_program_results(snapshot):
    """Freeze reliable program evidence independently of later manual membership."""
    from .sku_matching import evidence_version
    from .sku_matching import digest
    scope = digest(sorted((identity(m), evidence_version(m)) for m in snapshot["members"]))
    group_of = {identity(ref): group for group in snapshot["groups"] for ref in group["members"]}
    for member in snapshot["members"]:
        state = member.get("matching_state")
        if state == "manual":
            if member.get("program_match", {}).get("scope") != scope:
                member.pop("program_match", None)
            continue
        member.pop("program_match", None)
        if state not in ("code_rule", "image_rule", "recommended", "judged") or any(
                not task.get("completed") for task in member.get("model_work", [])):
            continue
        if state == "judged":
            judgments = {j.get("member"): j for j in member.get("dual_judgments", [])}
            others = {identity(m) for m in snapshot["members"]} - {identity(member)}
            if any(key not in judgments or judgments[key].get("conflict")
                   or judgments[key].get("child", {}).get("relation") != "different"
                   or judgments[key].get("child", {}).get("confidence", 0) < .8
                   for key in others):
                continue
        candidates = list(dict.fromkeys(member.get("candidate_groups", [])))
        count = len(candidates) if len(candidates) > 1 else int(
            state != "judged" and len(group_of[identity(member)]["members"]) > 1)
        member["program_match"] = dict(count=count, candidates=candidates, evidence=evidence_version(member), scope=scope)
