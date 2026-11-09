"""Public-boundary fixtures for old drafts and completed two-level reviews."""
import copy
from hashlib import sha256
from bestseller_monitor.sku_grouping import identity, shareable_decisions


def seed_legacy_exclusion(service, draft, ref, *, ledger=True, reopen=True):
    payload = copy.deepcopy(draft)
    source = next(g for g in payload["groups"] if ref in g["members"])
    others = [r for r in source["members"] if identity(r) != identity(ref)]
    source["members"] = others
    source.update(confirmed=False, manual_membership=True, manual_members=[identity(r) for r in others])
    excluded = dict(source, id="legacy-" + sha256(identity(ref).encode()).hexdigest()[:12],
                    members=[copy.deepcopy(ref)], manual_members=[identity(ref)], excluded_group=True,
                    manual_reason="人工排除")
    payload["groups"] = [g for g in payload["groups"] if g["members"]] + [excluded]
    payload["excluded_skus"] = [identity(ref)]
    payload["excluded"] = [sorted([identity(ref),identity(r)]) for r in others]
    payload.update(dirty=False,saved_at="2026-11-01T00:00:00Z")
    decisions = shareable_decisions(payload) if ledger else None
    if decisions: decisions.pop("preserve_legacy_exclusions",None)
    service.store.write_sku(payload, decisions=decisions)
    if reopen:
        service.discard(payload["id"])
        return service.get(payload["id"])
    return payload


def confirm_parents(service, analysis_id):
    draft=service.get(analysis_id)
    draft=service.confirm_groups(analysis_id,[g["id"] for g in draft["groups"]])
    unassigned=[g["id"] for g in draft["groups"] if not g.get("parent_id")]
    if unassigned: draft=service.edit_parent_groups(analysis_id,"create",unassigned)
    return service.edit_parent_groups(analysis_id,"confirm",[p["id"] for p in draft["parent_groups"]])
