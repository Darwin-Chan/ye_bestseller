"""Local SKU image judgments. Never read/write the legacy shared ledger."""
from __future__ import annotations

from collections import defaultdict

from .sku_lifecycle import ModelWork

from .matching import ImageJudge, digest, scored_pairs
from .sku_grouping import identity, refresh

RULE_VERSION = "sku-dual-layer-v2-child-0.8-parent-0.5"
# 八票全部开放后这里不再挂「尚未开放」的说明；保留字段供页面统一渲染（票 08 收口）。
LIMITATIONS: list[str] = []


def _comparison_members(group, members):
    """Every member must have its own supporting comparison."""
    return [identity(ref) for ref in group["members"] if identity(ref) in members]

def evidence_version(member):
    return digest([identity(member), member.get("product_name"), member.get("raw_sku_name"), member["matching_input"], member.get("image_hash"),
                   member.get("image_source"), member.get("observed_at"), member.get("observed_date"),
                   member.get("merchant_codes")])


def _legal(snapshot, left, right):
    a, b = identity(left), identity(right)
    excluded = set(snapshot.get("excluded_skus", []))
    if a == b or a in excluded or b in excluded:
        return False
    if any(frozenset(pair) == frozenset((a, b)) for pair in snapshot.get("excluded", [])):
        return False
    return True


def _child_legal(snapshot, left, right):
    ca, cb = left.get("merchant_code"), right.get("merchant_code")
    return _legal(snapshot, left, right) and not (ca and cb and ca != cb)


def _comparison_legal(snapshot, left, right):
    a, b = identity(left), identity(right)
    excluded = set(snapshot.get("excluded_skus", []))
    return a != b and a not in excluded and b not in excluded


def _finish(snapshot):
    for member in snapshot["members"]:
        if member.get("code_ambiguous") and member.get("matching_state") != "manual" and not member.get("matching_note", "").startswith("编码有歧义"):
            member["matching_note"] = "编码有歧义；" + member.get("matching_note", "")
    refresh(snapshot)


def apply(snapshot, config, *, stop=None, reload_manual=None, previous_snapshot=None, machine=""):
    work = ModelWork(snapshot, config, stop, machine)
    try:
        parent_evidence = _apply(snapshot, config, work, stop=stop, reload_manual=reload_manual, previous_snapshot=previous_snapshot)
        work.finish()
        return parent_evidence
    finally:
        work.close()


def _apply(snapshot, config, work, *, stop=None, reload_manual=None, previous_snapshot=None):
    from .sku_recommendations import apply as apply_recommendations, preserve_history
    snapshot["limitations"] = list(LIMITATIONS)
    members = {identity(m): m for m in snapshot["members"]}
    for member in members.values():
        member["dual_judgments"] = []
        member["image_judgments"] = []
        member.pop("same_code_differences", None)
    groups = list(snapshot["groups"])
    group_of = {identity(ref): g for g in groups for ref in g["members"]}
    protected = {identity(ref) for g in groups if g.get("manual_membership") or g.get("excluded_group") for ref in g["members"]}
    previous_members = {identity(m): m for m in (previous_snapshot or {}).get("members", [])}
    for key in protected:
        old = previous_members.get(key)
        if not old or evidence_version(old) != evidence_version(members[key]):
            continue
        for judgment in old.get("dual_judgments", []):
            other = judgment.get("member")
            if (other not in protected or other not in previous_members
                    or group_of.get(other) is not group_of[key]
                    or evidence_version(previous_members[other]) != evidence_version(members[other])):
                continue
            pair = digest(dict(evidence=sorted((evidence_version(members[key]), evidence_version(members[other]))),
                               analysis=[snapshot["start"], snapshot["end"]]))
            result = work.completed_result("judgment", dict(pair=pair, rule=RULE_VERSION), RULE_VERSION)
            if result is None or judgment.get("child") != result["child"] or judgment.get("parent") != result["parent"]:
                continue
            members[key]["dual_judgments"].append(dict(judgment, cached=True, historical=True))
            members[key]["image_judgments"].extend(
                dict(item, cached=True, historical=True) for item in old.get("image_judgments", [])
                if item.get("member") == other)
    for key, m in members.items():
        if key in protected or m.get("matching_state") == "pending_candidates":
            continue
        if not m.get("image_data"):
            m.update(matching_state="missing_image", matching_note="缺少图片证据；暂时独立，可人工处理")
        else:
            m.update(matching_state="unjudged", matching_note="尚未完成图文判断；暂时独立")
    options = snapshot.setdefault("matching_options", {})
    if config:
        options.update(candidates=config.candidates, min_score=config.min_score,
                      sku_name_recall=config.sku_name_recall)
    for key, m in members.items():
        if key not in protected and not m.get("image_data"):
            work.record("judgment", dict(member=key, evidence=evidence_version(m), rule=RULE_VERSION), [key], "missing_evidence")
    eligible = sorted((m for m in members.values() if m.get("image_data")), key=identity)
    judge = ImageJudge(config) if config and config.mode != "disabled" else None
    positive = {}
    negative = set()
    failed_pairs = {}
    uncertain_pairs = set()
    parent_evidence = []
    for (i, j), score in sorted(scored_pairs(
            eligible, options.get("candidates", 12),
            sku_name_recall=options.get("sku_name_recall", True)).items()):
        if reload_manual:
            reload_manual()
            group_of = {identity(ref): g for g in snapshot["groups"] for ref in g["members"]}
            protected = {identity(ref) for g in snapshot["groups"] if g.get("manual_membership") or g.get("excluded_group") for ref in g["members"]}
        left, right = eligible[i], eligible[j]
        a, b = identity(left), identity(right)
        if group_of[a] is group_of[b] or not _comparison_legal(snapshot, left, right):
            continue
        pair = digest(dict(evidence=sorted((evidence_version(left), evidence_version(right))),
                           analysis=[snapshot["start"], snapshot["end"]]))
        if score < options.get("min_score", 0):
            continue
        result, cached = work.execute("judgment", dict(pair=pair, rule=RULE_VERSION), [a, b], RULE_VERSION, pair,
                                      lambda: judge.compare(left, right))
        if result is None:
            failed_pairs[frozenset((a, b))] = work.failure_reason("judgment", dict(pair=pair, rule=RULE_VERSION))
            continue
        if reload_manual:
            reload_manual()
        child, parent = result["child"], result["parent"]
        conflict = child["relation"] == "same" and parent["relation"] == "different"
        for key, other in ((a, b), (b, a)):
            members[key].setdefault("dual_judgments", []).append(dict(
                member=other, child=child, parent=parent, conflict=conflict, cached=cached))
        if conflict:
            uncertain_pairs.add(frozenset((a, b)))
            for key in (a, b):
                if key not in protected:
                    members[key].update(matching_state="pending", matching_note="两级判断冲突；暂时独立")
            continue
        if parent["relation"] != "uncertain" and parent["confidence"] >= .5:
            parent_evidence.append((a, b, parent["relation"] == "same"))
        if child["relation"] == "same" and child["confidence"] >= .8 and (parent["relation"] == "uncertain" or parent["confidence"] < .5):
            parent_evidence.append((a, b, True))
        if child["relation"] == "uncertain" or child["confidence"] < .8:
            uncertain_pairs.add(frozenset((a, b)))
            for key in (a, b):
                if key not in protected:
                    members[key].update(matching_state="pending", matching_note="图文证据不确定；暂时独立")
            continue
        if not _child_legal(snapshot, left, right):
            continue
        edge = frozenset((a, b))
        if child["relation"] == "same":
            reason = child["reason"]
            positive[edge] = dict(reason=reason, cached=cached, pair=pair)
            for key, other in ((a, b), (b, a)):
                members[key].setdefault("image_judgments", []).append(dict(member=other, **positive[edge]))
        else:
            negative.add(edge)
            for key in (a, b):
                if left.get("merchant_code") and left.get("merchant_code") == right.get("merchant_code"):
                    members[key].setdefault("same_code_differences", []).append(b if key == a else a)
                if key not in protected:
                    members[key].update(matching_state="judged", matching_note="已完成图文判断：该候选非同款")
    if reload_manual:
        reload_manual()
    groups = list(snapshot["groups"])
    group_of = {identity(ref): g for g in groups for ref in g["members"]}
    protected = {identity(ref) for g in groups if g.get("manual_membership") or g.get("excluded_group") for ref in g["members"]}
    # A failed recalled alternative is unknown, not evidence for uniqueness.
    # Recheck current manual constraints so an in-flight human choice still wins.
    failed_members = set()
    for edge, error in failed_pairs.items():
        a, b = sorted(edge)
        if group_of[a] is group_of[b] or not _legal(snapshot, members[a], members[b]):
            continue
        for key in (a, b):
            if key not in protected:
                failed_members.add(key)
                members[key].update(matching_state="pending", matching_note=error + "；图文判断未完成；暂时独立")
    all_members = sorted(members.values(), key=identity)
    recalled = scored_pairs(all_members, options.get("candidates", 12),
                            sku_name_recall=options.get("sku_name_recall", True))
    missing_pairs = {pair for pair, score in recalled.items() if score >= options.get("min_score", 0)}
    by_code = defaultdict(list)
    for i, member in enumerate(all_members):
        if member.get("merchant_code"):
            by_code[member["merchant_code"]].append(i)
    for indexes in by_code.values():
        missing_pairs.update((i, j) for n, i in enumerate(indexes) for j in indexes[n + 1:]
                             if not all_members[i].get("image_data") or not all_members[j].get("image_data"))
    for i, j in missing_pairs:
        left, right = all_members[i], all_members[j]
        if left.get("image_data") and right.get("image_data"):
            continue
        a, b = identity(left), identity(right)
        if group_of[a] is group_of[b] or not _child_legal(snapshot, left, right):
            continue
        for key in (a, b):
            if key not in protected and members[key].get("image_data"):
                failed_members.add(key)
                members[key].update(matching_state="pending", matching_note="候选缺少图片证据；暂时独立")
    # Unknown new alternatives cannot negate an existing, still-valid result.
    # Evidence, rule/model cache validity and current human legality must all hold.
    previous_members = {identity(m): m for m in (previous_snapshot or {}).get("members", [])}
    previous_groups = {identity(r): g["id"] for g in (previous_snapshot or {}).get("groups", []) for r in g["members"]}
    def valid_history(key, target):
        others = [identity(r) for r in target["members"]]
        keys = [key] + others
        return (all(previous_groups.get(k) == target["id"] and k in previous_members
                    and evidence_version(previous_members[k]) == evidence_version(members[k]) for k in keys)
                and any(positive.get(frozenset((key, other)), {}).get("cached") for other in others))
    # Only an isolated, complete positive component can resolve mutual candidates.
    neighbors = defaultdict(set)
    for edge in positive:
        a, b = tuple(edge)
        neighbors[a].add(b)
        neighbors[b].add(a)
    unseen = set(neighbors)
    while unseen:
        component = set()
        pending = [min(unseen)]
        while pending:
            key = pending.pop()
            if key in component:
                continue
            component.add(key)
            pending.extend(neighbors[key] - component)
        unseen.difference_update(component)
        keys = sorted(component)
        if len(keys) < 3:
            continue
        if component & failed_members:
            continue
        if any(k in protected
               or len(group_of[k]["members"]) != 1
               or any(group_of[k].get(flag) for flag in ("confirmed", "adjusted", "manual_membership", "excluded_group"))
               for k in keys):
            continue
        if any(frozenset((a, b)) not in positive or not _child_legal(snapshot, members[a], members[b])
               for i, a in enumerate(keys) for b in keys[i + 1:]):
            continue
        unresolved = set(failed_pairs) | uncertain_pairs
        if any(edge & component and any(
                _legal(snapshot, members[a], members[b]) and group_of[a] is not group_of[b]
                for a in edge for b in edge if a != b) for edge in unresolved):
            continue
        target = group_of[keys[0]]
        for key in keys:
            member = members[key]
            if key != keys[0]:
                target["members"].append(group_of[key]["members"].pop())
                member["added_to_group"] = True
            member.pop("candidate_groups", None)
            member.update(grouping_basis="图文归组", matching_state="image_rule",
                          matching_note="图文依据：" + "; ".join(
                              positive[frozenset((key, other))]["reason"] for other in keys if other != key))
            group_of[key] = target
        target["confirmed"] = False
        target["image_grouping"] = True
    groups = [group for group in groups if group["members"]]
    # Freeze targets before any addition. A no-code SKU is never a bridge.
    proposals = {}
    for key, member in members.items():
        source = group_of[key]
        if key in protected or len(source["members"]) != 1 or member.get("matching_state") == "pending_candidates":
            continue
        targets = []
        for target in groups:
            if target is source or target.get("excluded_group"):
                continue
            others = _comparison_members(target, members)
            if key in failed_members and not valid_history(key, target):
                continue
            if others and all(_child_legal(snapshot, member, members[other]) and frozenset((key, other)) in positive for other in others):
                targets.append(target)
        if len(targets) > 1:
            member.update(candidate_groups=sorted(g["id"] for g in targets), matching_state="pending_candidates",
                          grouping_basis="暂时独立（待候选比较）", matching_note="多个图文候选，等待候选比较；未选择归属")
        elif len(targets) == 1:
            proposals[key] = targets[0]
    moved = set()
    for key in sorted(proposals):
        member = members[key]
        source, target = group_of[key], proposals[key]
        # A coded group is an anchor, not a way to pull a multi-candidate SKU.
        target_ids = _comparison_members(target, members)
        if len(source["members"]) != 1 or not target["members"]:
            continue
        if key in moved or any(members[other].get("matching_state") == "pending_candidates" for other in target_ids):
            continue
        if any(other in failed_members for other in target_ids) and not valid_history(key, target):
            continue
        if not all(_child_legal(snapshot, member, members[other]) and frozenset((key, other)) in positive for other in target_ids):
            continue
        retained = (key in failed_members and valid_history(key, target)
                    and preserve_history(snapshot, member, previous_members[key], target, work,
                                      comparison_members=lambda group: _comparison_members(group, members)))
        ref = source["members"].pop()
        target["members"].append(ref)
        target["confirmed"] = False
        member["added_to_group"] = True
        if not retained:
            member.update(grouping_basis="图文归组", matching_state="image_rule",
                          matching_note="图文依据：" + "; ".join(e["reason"] for edge, e in positive.items() if key in edge and any(other in edge for other in target_ids)))
        target["image_grouping"] = True
        moved.add(key)
    apply_recommendations(snapshot, config, stop=stop, reload_manual=reload_manual, work=work,
                         comparison_members=lambda group: _comparison_members(group, members))
    _finish(snapshot)
    return parent_evidence
