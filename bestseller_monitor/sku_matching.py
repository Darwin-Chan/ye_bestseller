"""Local SKU image judgments. Never read/write the legacy shared ledger."""
from __future__ import annotations

from collections import defaultdict

from .sku_lifecycle import ModelWork

from .matching import ImageJudge, digest, scored_pairs
from .sku_grouping import identity, refresh

RULE_VERSION = "sku-physical-object-v1"
# 八票全部开放后这里不再挂「尚未开放」的说明；保留字段供页面统一渲染（票 08 收口）。
LIMITATIONS: list[str] = []


def _main_image_only_products(members):
    """Find multi-SKU products whose SKUs all use only the product main image."""
    by_product = defaultdict(list)
    for member in members:
        by_product[(member["shop_key"], member["offer_id"])].append(member)
    result = {}
    for product, product_members in by_product.items():
        ordered = sorted(product_members, key=identity)
        if len(ordered) > 1 and all(
            member.get("image_source") == "product_main_same_observation"
            and member.get("image_data")
            for member in ordered
        ):
            result[product] = ordered
    return result


def _comparison_members(group, members, fallback_products):
    """Return one comparison SKU for fallback-only products, preserving other products."""
    by_product = defaultdict(list)
    for ref in group["members"]:
        key = identity(ref)
        if key in members:
            member = members[key]
            by_product[(member["shop_key"], member["offer_id"])].append(key)
    result = []
    for product in sorted(by_product):
        keys = sorted(by_product[product])
        fallback = fallback_products.get(product)
        if fallback:
            representative = identity(fallback[0])
            result.append(representative if representative in keys else keys[0])
        else:
            result.extend(keys)
    return result


def _merge_main_image_only_siblings(snapshot, fallback_products):
    """Join fallback-only product SKUs after representative matching finishes."""
    excluded = {frozenset(pair) for pair in snapshot.get("excluded", [])}
    for product_members in fallback_products.values():
        representative = identity(product_members[0])
        target = next((group for group in snapshot["groups"]
                       if any(identity(ref) == representative for ref in group["members"])), None)
        if target is None or target.get("manual_membership") or target.get("excluded_group"):
            continue
        for sibling in product_members[1:]:
            sibling_key = identity(sibling)
            source = next((group for group in snapshot["groups"]
                           if any(identity(ref) == sibling_key for ref in group["members"])), None)
            if source is None or source is target or source.get("manual_membership") or source.get("excluded_group"):
                continue
            if len(source["members"]) != 1:
                continue
            if any(frozenset((sibling_key, other)) in excluded
                   for other in (identity(ref) for ref in target["members"])):
                continue
            target["members"].append(source["members"].pop())
            target["confirmed"] = False
            target["same_product_grouping"] = True
            sibling["added_to_group"] = True
            sibling["matching_state"] = "image_rule"
            sibling["grouping_basis"] = "商品内默认同款"
            sibling["matching_note"] = "同商品多 SKU 均无专属图；跨商品判断仅使用第一个 SKU"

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
    ca, cb = left.get("merchant_code"), right.get("merchant_code")
    return not (ca and cb)  # both equal and different codes belong to code/manual rules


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
    groups = list(snapshot["groups"])
    group_of = {identity(ref): g for g in groups for ref in g["members"]}
    protected = {identity(ref) for g in groups if g.get("manual_membership") or g.get("excluded_group") for ref in g["members"]}
    for key, m in members.items():
        if key in protected or m.get("matching_state") == "pending_candidates":
            continue
        if not m.get("image_data"):
            if not m.get("merchant_code"):
                m.update(matching_state="missing_image", matching_note="缺少图片证据；暂时独立，可人工处理")
        elif not m.get("merchant_code"):
            m.update(matching_state="unjudged", matching_note="尚未完成图文判断；暂时独立")
    options = snapshot.setdefault("matching_options", {})
    if config:
        options.update(candidates=config.candidates, min_score=config.min_score,
                      sku_name_recall=config.sku_name_recall)
    for key, m in members.items():
        if key not in protected and not m.get("image_data") and not m.get("merchant_code"):
            work.record("judgment", dict(member=key, evidence=evidence_version(m), rule=RULE_VERSION), [key], "missing_evidence")
    fallback_products = _main_image_only_products(list(members.values()))
    fallback_representatives = {
        identity(product_members[0])
        for product_members in fallback_products.values()
    }
    eligible = sorted((m for m in members.values()
                       if m.get("image_data")
                       and ((m.get("shop_key"), m.get("offer_id")) not in fallback_products
                            or identity(m) in fallback_representatives)), key=identity)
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
        if group_of[a] is group_of[b] or (a in protected and b in protected) or not _legal(snapshot, left, right):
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
        if result["confidence"] > .5:
            parent_evidence.append((a, b, bool(result["same"])))
        if result["confidence"] < .8:
            uncertain_pairs.add(frozenset((a, b)))
            for key in (a, b):
                if key not in protected:
                    members[key].update(matching_state="pending", matching_note="图文证据不确定；暂时独立")
            continue
        if not _legal(snapshot, left, right):
            continue
        edge = frozenset((a, b))
        if result["same"]:
            reason = result.get("reason") or "主体实物图文判断同款（忽略颜色、包装与销售件数差异）"
            positive[edge] = dict(reason=reason, cached=cached, pair=pair)
            for key, other in ((a, b), (b, a)):
                members[key].setdefault("image_judgments", []).append(dict(member=other, **positive[edge]))
        else:
            negative.add(edge)
            for key in (a, b):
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
        if any(members[k].get("merchant_code") or k in protected
               or len(group_of[k]["members"]) != 1
               or any(group_of[k].get(flag) for flag in ("confirmed", "adjusted", "manual_membership", "excluded_group"))
               for k in keys):
            continue
        if any(frozenset((a, b)) not in positive or not _legal(snapshot, members[a], members[b])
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
            if member.get("merchant_code") and not target.get("manual_membership"):
                continue  # coded groups anchor automatic no-code arrivals, not the reverse
            others = _comparison_members(target, members, fallback_products)
            if key in failed_members and not valid_history(key, target):
                continue
            if (any(frozenset((key, other)) in positive for other in others)
                and all(_legal(snapshot, member, members[other]) and frozenset((key, other)) not in negative for other in others)):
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
        target_ids = _comparison_members(target, members, fallback_products)
        if len(source["members"]) != 1 or not target["members"]:
            continue
        if key in moved or any(members[other].get("matching_state") == "pending_candidates" for other in target_ids):
            continue
        if any(other in failed_members for other in target_ids) and not valid_history(key, target):
            continue
        if target.get("merchant_codes") and member.get("merchant_code"):
            continue
        if member.get("merchant_code") and not target.get("manual_membership"):
            continue  # the unencoded side will join this coded anchor instead
        if not all(_legal(snapshot, member, members[other]) and frozenset((key, other)) not in negative for other in target_ids):
            continue
        retained = (key in failed_members and valid_history(key, target)
                    and preserve_history(snapshot, member, previous_members[key], target, work,
                                      comparison_members=lambda group: _comparison_members(group, members, fallback_products)))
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
                         comparison_members=lambda group: _comparison_members(group, members, fallback_products))
    _merge_main_image_only_siblings(snapshot, fallback_products)
    _finish(snapshot)
    return parent_evidence
