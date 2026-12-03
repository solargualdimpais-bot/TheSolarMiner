from solarminer_gateway import error_reporting


def test_finalize_intelligence_update_waits_for_checks_merge_and_official_workflows(tmp_path, monkeypatch):
    token_file = tmp_path / "token"
    token_file.write_text("github_pat_" + "x" * 30, encoding="utf-8")
    calls = []
    head = "a" * 40
    merge_sha = "b" * 40
    base_sha = "e" * 40

    def api(method, path, token, payload=None):
        calls.append((method, path, payload))
        if path.startswith("/commits/"):
            if path == "/commits/main":
                return {"sha": base_sha}
            return {"check_runs": [{"name": "Validate Intelligence proposal / tests",
                                    "status": "completed", "conclusion": "success"}]}
        if path == "/contents/.github/workflows/intelligence-proposal-validation.yml":
            return {"sha": "f" * 40}
        if path == "/pulls/7":
            return {"state": "open", "head": {"sha": head}, "base": {"sha": base_sha}}
        if path == "/pulls/7/merge":
            assert payload == {"sha": head, "merge_method": "squash"}
            return {"merged": True, "sha": merge_sha}
        if path.startswith("/actions/runs?"):
            return {"workflow_runs": [
                {"name": "Build and sign Gateway Debian release", "status": "completed", "conclusion": "success"},
                {"name": "Publish SolarMiner Owner PWA", "status": "completed", "conclusion": "success"},
            ]}
        raise AssertionError(path)

    monkeypatch.setattr(error_reporting, "_source_repo_api", api)
    monkeypatch.setattr(error_reporting.time, "sleep", lambda _delay: None)
    result = error_reporting.finalize_intelligence_code_update(
        pull_request_number=7, commit_sha=head, base_commit=base_sha,
        token_path=token_file, poll_interval_seconds=0)

    assert result == {"status": "completed", "merge_commit": merge_sha,
                      "official_workflows": ["Build and sign Gateway Debian release", "Publish SolarMiner Owner PWA"]}
    assert ("PUT", "/pulls/7/merge", {"sha": head, "merge_method": "squash"}) in calls


def test_finalize_intelligence_update_reports_post_merge_release_failure(tmp_path, monkeypatch):
    token_file = tmp_path / "token"
    token_file.write_text("github_pat_" + "x" * 30, encoding="utf-8")
    head = "c" * 40
    base_sha = "f" * 40

    def api(method, path, token, payload=None):
        if path.startswith("/commits/"):
            if path == "/commits/main":
                return {"sha": base_sha}
            return {"check_runs": [{"name": "Validate Intelligence proposal / tests",
                                    "status": "completed", "conclusion": "success"}]}
        if path == "/contents/.github/workflows/intelligence-proposal-validation.yml":
            return {"sha": "e" * 40}
        if path == "/pulls/8":
            return {"state": "open", "head": {"sha": head}, "base": {"sha": base_sha}}
        if path == "/pulls/8/merge":
            return {"merged": True, "sha": "d" * 40}
        return {"workflow_runs": [{"name": "Build and sign Gateway Debian release",
                                    "status": "completed", "conclusion": "failure"}]}

    monkeypatch.setattr(error_reporting, "_source_repo_api", api)
    monkeypatch.setattr(error_reporting.time, "sleep", lambda _delay: None)
    try:
        error_reporting.finalize_intelligence_code_update(
            pull_request_number=8, commit_sha=head, base_commit=base_sha,
            token_path=token_file, poll_interval_seconds=0)
    except error_reporting.IntelligenceSourceUpdateError as exc:
        assert exc.merged is True
        assert str(exc) == "github_source_official_workflow_failed"
    else:
        raise AssertionError("post-merge failure must not be reported as a completed update")
