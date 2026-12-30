"""五类状态机：合法迁移、禁止迁移、guard 约束。"""
import pytest

from bookkeeper.state.machines import IllegalTransition, transition


def test_issue_pending_cannot_jump_resolved():
    with pytest.raises(IllegalTransition):
        transition("issue", "pending", "resolved")


def test_issue_deferred_requires_fallback_success():
    with pytest.raises(IllegalTransition):
        transition("issue", "pending", "deferred",
                   context={"fallback_write_success": False})
    t = transition("issue", "pending", "deferred",
                   context={"fallback_write_success": True})
    assert t["to"] == "deferred"


def test_issue_answered_resolved_requires_validation():
    with pytest.raises(IllegalTransition):
        transition("issue", "answered", "resolved", context={})
    transition("issue", "answered", "resolved",
               context={"validated_and_recomputed": True})


def test_issue_only_pending_can_cancel():
    transition("issue", "pending", "cancelled")
    with pytest.raises(IllegalTransition):
        transition("issue", "answered", "cancelled")


def test_batch_completed_cannot_recapture():
    with pytest.raises(IllegalTransition):
        transition("batch", "completed", "collecting")


def test_event_posted_is_terminal_for_correction():
    with pytest.raises(IllegalTransition):
        transition("economic_event", "posted", "excluded")
    with pytest.raises(IllegalTransition):
        transition("economic_event", "posted", "evaluating")


def test_period_sealed_cannot_reopen():
    for target in ("closing", "open"):
        with pytest.raises(IllegalTransition):
            transition("period", "sealed", target)
        with pytest.raises(IllegalTransition):
            transition("period", "sealed_with_exceptions", target)


def test_query_submission_unknown_cannot_resubmit():
    with pytest.raises(IllegalTransition):
        transition("external_query", "submission_unknown", "submitting")
    with pytest.raises(IllegalTransition):
        transition("external_query", "submission_unknown", "prepared")


def test_event_deferred_unposted_must_pass_ready():
    with pytest.raises(IllegalTransition):
        transition("economic_event", "deferred_unposted", "posted")
    transition("economic_event", "deferred_unposted", "ready_to_post")
