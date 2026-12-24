"""v1.19.12 账号包 F1–F12 零影响冻结门禁与运行期契约。"""
from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
if str(ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(ROOT / "scripts"))
import check_account_package_freeze as freeze_gate  # noqa: E402


def _baseline() -> dict:
    return json.loads(freeze_gate.BASELINE.read_text(encoding="utf-8"))


def test_freeze_gate_matches_committed_baseline():
    assert freeze_gate.main([]) == 0


def test_freeze_gate_detects_non_whitelisted_change_and_allows_registered_f9_diff(tmp_path, capsys):
    baseline = _baseline()
    baseline["entries"]["F1.ACCOUNT_PACKAGE_ROLES"]["sha256"] = "0" * 64
    tampered = tmp_path / "tampered.json"
    tampered.write_text(json.dumps(baseline, ensure_ascii=False), encoding="utf-8")
    assert freeze_gate.main(["--baseline", str(tampered)]) == 1
    assert "F1.ACCOUNT_PACKAGE_ROLES" in capsys.readouterr().out

    baseline = _baseline()
    baseline["entries"]["F9.machine_self_verify_org_pass_code"]["sha256"] = "0" * 64
    whitelisted = tmp_path / "whitelisted.json"
    whitelisted.write_text(json.dumps(baseline, ensure_ascii=False), encoding="utf-8")
    assert freeze_gate.main(["--baseline", str(whitelisted), "--json"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["ok"] is True
    assert [entry["key"] for entry in result["whitelisted"]] == ["F9.machine_self_verify_org_pass_code"]


def test_freeze_baseline_update_requires_a_review_reason(tmp_path):
    target = tmp_path / "not-written.json"
    assert freeze_gate.main(["--update", "--baseline", str(target)]) == 2
    assert not target.exists()


def test_freeze_gate_reports_bad_shape_missing_symbols_and_read_errors(tmp_path, capsys):
    shape = tmp_path / "shape.json"
    shape.write_text("{}", encoding="utf-8")
    assert freeze_gate.main(["--baseline", str(shape)]) == 1
    assert "基线缺少 entries" in capsys.readouterr().out

    baseline = _baseline()
    baseline["entries"]["F9.not_exists_key"] = {"sha256": "0" * 64}
    del baseline["entries"]["F1.ACCOUNT_PACKAGE_ROLES"]
    tampered = tmp_path / "tampered.json"
    tampered.write_text(json.dumps(baseline, ensure_ascii=False), encoding="utf-8")
    assert freeze_gate.main(["--baseline", str(tampered), "--json"]) == 1
    result = json.loads(capsys.readouterr().out)
    assert result["ok"] is False
    assert any("F9.not_exists_key" in item for item in result["missing"])
    assert "F1.ACCOUNT_PACKAGE_ROLES" in result["newly_defined"]

    # 目录不存在对应源文件：OSError 走 missing 上报，不抛未捕获异常。
    unreadable = freeze_gate.check(tmp_path, freeze_gate.BASELINE)
    assert unreadable["ok"] is False
    assert len(unreadable["missing"]) == len(_baseline()["entries"])


def test_freeze_baseline_update_records_reviews_and_tolerates_corrupt_previous(tmp_path):
    target = tmp_path / "baseline.json"
    target.write_text("{broken", encoding="utf-8")
    assert freeze_gate.main(
        ["--update", "--reason", "首轮评审", "--baseline", str(target)]
    ) == 0
    first = json.loads(target.read_text(encoding="utf-8"))
    assert first["entries"]["F1.ACCOUNT_PACKAGE_ROLES"]["sha256"]
    assert first["review_records"][-1]["reason"] == "首轮评审"
    assert len(first["review_records"][-1]["changed_entries"]) == len(first["entries"])

    assert freeze_gate.main(
        ["--update", "--reason", "二轮确认", "--baseline", str(target)]
    ) == 0
    second = json.loads(target.read_text(encoding="utf-8"))
    assert [record["reason"] for record in second["review_records"]] == [
        "首轮评审",
        "二轮确认",
    ]
    assert second["review_records"][-1]["changed_entries"] == []


def test_runtime_account_package_contract_matches_baseline():
    from app.api.v1.menus import MENU_SECTIONS
    from app.core import constants
    from app.core.account_package import build_manifest
    from app.core.account_package_authz import get_authorization_catalog
    from app.core.permission_catalog import get_catalog
    from app.core.write_route_map import MODULE_RULES

    baseline = _baseline()["runtime_contract"]
    assert list(constants.ACCOUNT_PACKAGE_ROLES) == baseline["roles"] == ["admin", "user", "viewer"]
    assert list(constants.ACCOUNT_PACKAGE_DATA_SCOPES) == baseline["data_scopes"] == [
        "org", "org_children", "self",
    ]
    sample = build_manifest(
        package_id="freeze-contract-sample", organization_code="522700",
        target_machine_code="MACHINE-SAMPLE",
        items=[{"username": "freeze", "credential_hash": "x", "role": "user", "data_scope": "org"}],
    )
    assert sorted(sample) == baseline["manifest_keys"]
    assert [item.get("key") for item in MENU_SECTIONS] == baseline["menu_sections"]
    assert get_authorization_catalog()["catalog_version"] == baseline["catalog_version"]
    assert len(get_catalog().module_actions) == baseline["module_count"]
    assert len(MODULE_RULES) == baseline["module_rule_count"]
    assert hashlib.sha256(
        "\n".join(sorted(str(key) for key in MODULE_RULES)).encode("utf-8")
    ).hexdigest() == baseline["module_rule_keys_sha256"]


def test_f9_whitelist_is_explicit_and_keeps_real_device_paths_frozen():
    entries = _baseline()["entries"]
    whitelist = {key for key, entry in entries.items() if entry["allow_diff"]}
    assert whitelist == {
        "F9.machine_verify_pass_code",
        "F9.machine_verify_pass_code_impl",
        "F9.machine_self_verify_org_pass_code",
        "F9.machine_org_passcode_disabled_helper",
    }
    assert all(entries[key]["allow_diff"] is False for key in (
        "F9.machine_get_machine_code",
        "F9.machine_verify_machine_code",
        "F9.machine_verify_pass_code_hmac",
        "F1.ACCOUNT_PACKAGE_ROLES",
        "F2.ACCOUNT_PACKAGE_DATA_SCOPES",
        "F7.grant_signing",
        "F7.account_package_keys",
    ))
