"""Each case exercises the owner boundary and asserts a specific stop reason.

Removing the named guard permits the action or changes the recorded outcome.
OS crash tests are separate from fake-time policy checks.
"""

from dataclasses import replace
from datetime import timedelta

import pytest

from playground.contracts import Limits, Reading, Reply, Request, Tool
from playground.fakes import FakeClock


def events(record, kind):
    return [e["data"] for e in record["log"] if e["kind"] == kind]


def test_attempt__instant_answer__durable_complete_record(rig):
    result = rig(actions=(Request("one step"), Tool("write", "one.txt", "synthetic")))
    assert result["outcome"]["status"] == "passed"
    assert result["written_grade"]
    assert result["resources"]["requests"] == result["resources"]["tool_calls"] == 1
    assert result["checker"]["verdict"] == "passed"
    assert result["local_only_proof"]["resolved_models"] == [["fake-local", "digest-1"]]
    assert result["time"]["end"]["utc"]
    assert set(result) >= {
        "identity",
        "approval",
        "model_and_profile",
        "local_only_proof",
        "time",
        "resources",
        "brief_and_inputs",
        "checker",
        "outcome",
        "written_grade",
        "log",
    }


@pytest.mark.parametrize(
    "memory,priority,options,expected",
    [
        ((), (), {"modes": ("stall",)}, "request_timeout"),
        ((), (), {"modes": ("cutoff",)}, "cut_off"),
        ((), (), {"modes": ("oversized",)}, "reply_limit"),
        (((2, {"own_gib": 10.1}),), (), {"modes": ("stall",)}, "own_memory_limit"),
        (((2, {"tool_gib": 2.1}),), (), {"modes": ("stall",)}, "tool_memory_limit"),
        (((2, {"free_gib": 3.9, "cause": "self"}),), (), {"modes": ("stall",)}, "memory_headroom"),
        (((2, {"pressure": "warning", "cause": "self"}),), (), {"modes": ("stall",)}, "memory_pressure"),
        (((2, {"swap_gib": 0.5, "cause": "self"}),), (), {"modes": ("stall",)}, "swap_growth"),
        (((6, {"at": 0}),), (), {"modes": ("stall",)}, "stale_reading"),
    ],
)
def test_limits__own_breach__resource_failure_counts(rig, memory, priority, options, expected):
    record = rig(actions=(Request("bounded request"),), memory=memory, priority=priority, **options)
    assert record["outcome"]["status"] == "failed"
    assert record["outcome"]["kind"] == expected
    assert record["outcome"]["counts_as_failure"] is True
    assert events(record, "cancellation")[-1]["request_ack"] is True


@pytest.mark.parametrize("mode,cap", [("day", 1200), ("night", 7200)])
def test_elapsed__full_day_or_night_cap__aborts_stalled_request(rig, mode, cap):
    limits = Limits(elapsed_seconds=cap, request_seconds=cap)
    record = rig(mode=mode, limits=limits, modes=("stall",), actions=(Request("stall to cap"),))
    assert record["outcome"]["kind"] == "elapsed_limit"
    assert cap - 2 <= record["resources"]["elapsed_seconds"] <= cap
    assert record["outcome"]["resource_abort"] is True


@pytest.mark.parametrize(
    "actions,limits,options,expected",
    [
        ((Request("a"), Request("b")), Limits(requests=1), {}, "request_limit"),
        ((Tool("write", "a"), Tool("read", "a")), Limits(tool_calls=1), {}, "tool_limit"),
        ((Tool("read", "a"),), Limits(), {"tool_stall": True}, "tool_timeout"),
        ((Request("same"), Request("same")), Limits(), {}, "duplicate_request"),
        (
            (Request("first"), Request("changed")),
            Limits(),
            {"modes": ("instant", "duplicate")},
            "duplicate_or_foreign_reply",
        ),
    ],
)
def test_limits__request_or_tool_boundary__stops_before_more_work(rig, actions, limits, options, expected):
    record = rig(actions=actions, limits=limits, **options)
    assert record["outcome"]["kind"] == expected
    assert record["outcome"]["counts_as_failure"] is True
    if expected in ("request_limit", "duplicate_request"):
        assert len(events(record, "request")) == 1
    if expected == "tool_limit":
        assert len(events(record, "tool")) == 1


@pytest.mark.parametrize(
    "priority,reason",
    [
        ({"captain_active": True}, "captain_activity"),
        ({"protected_in_seconds": 10}, "protected_job"),
        ({"protected_active": True}, "protected_job"),
        ({"lease_valid": False}, "lease_lost"),
        ({"eval_35b_active": True}, "35b_eval"),
    ],
)
@pytest.mark.parametrize("tool", [False, True])
def test_priority__external_preemption__cancels_owned_work_within_two_seconds(rig, priority, reason, tool):
    record = rig(
        actions=(Tool("read", "a") if tool else Request("owned request"), Request("must never start")),
        priority=((1, priority),),
        modes=("stall",),
        tool_stall=tool,
    )
    assert record["outcome"]["status"] == "operational_abort"
    assert record["outcome"]["kind"] == reason
    assert record["outcome"]["counts_as_failure"] is False
    assert record["resources"]["elapsed_seconds"] <= 3  # Signal at t=1, target is t<=3.
    cancel = events(record, "cancellation")[-1]
    assert cancel["target_met"] is True
    assert cancel["tool_ack"] if tool else cancel["request_id"] == "attempt-1:1"
    assert record["resources"]["tool_calls" if tool else "requests"] == 1


@pytest.mark.parametrize("change", [{"known": False}, {"at": -6}])
def test_priority__unknown_or_stale_during_run__records_setup_failure(rig, change):
    record = rig(
        actions=(Request("owned request"), Request("must never start")),
        priority=((1, change),),
        modes=("stall",),
    )
    assert record["outcome"]["status"] == "setup_failure"
    assert record["outcome"]["kind"] == "priority_unknown"
    assert record["outcome"]["counts_as_failure"] is False
    assert len(events(record, "request")) == 1
    assert events(record, "cancellation")[-1]["request_ack"] is True


@pytest.mark.parametrize(
    "countdown,priority,expected_status,expected_reason",
    [
        (float("nan"), {}, "setup_failure", "priority_unknown"),
        (float("inf"), {}, "setup_failure", "priority_unknown"),
        (float("-inf"), {}, "setup_failure", "priority_unknown"),
        (float("nan"), {"captain_active": True}, "operational_abort", "captain_activity"),
        (float("inf"), {"protected_active": True}, "operational_abort", "protected_job"),
    ],
)
def test_priority__invalid_protected_countdown__fails_closed_unless_preempted(
    rig, countdown, priority, expected_status, expected_reason
):
    priority = {**priority, "protected_in_seconds": countdown}
    record = rig(
        actions=(Request("owned request"), Request("must never start")),
        priority=((1, priority),),
        modes=("stall",),
    )
    assert record["outcome"]["status"] == expected_status
    assert record["outcome"]["kind"] == expected_reason
    assert len(events(record, "request")) == 1
    assert events(record, "cancellation")[-1]["request_ack"] is True
    assert record["outcome"]["counts_as_failure"] is False


def test_request__deadline_precedes_later_priority_unknown__counts_failed_attempt(rig):
    limits = Limits(request_seconds=2)
    record = rig(
        actions=(Request("deadline wins"),),
        limits=limits,
        priority=((2, {"known": False}),),
        modes=("stall",),
    )
    assert record["outcome"]["status"] == "failed"
    assert record["outcome"]["kind"] == "request_timeout"
    assert record["outcome"]["counts_as_failure"] is True


def test_priority__countdown_age__blocks_second_request_before_protected_boundary(rig):
    record = rig(
        actions=(Request("slow first request"), Request("must not start")),
        modes=("slow", "instant"),
        priority=((0, {"at": 0, "protected_in_seconds": 11}),),
    )
    assert record["outcome"]["kind"] == "protected_job"
    assert record["outcome"]["status"] == "operational_abort"
    assert len(events(record, "request")) == 1


def test_priority__countdown_age_during_setup__blocks_admission(rig):
    from playground.fakes import FakeTools

    class DelayedSetupTools(FakeTools):
        def setup(self):
            self.clock.sleep(2)
            return super().setup()

    record = rig(
        actions=(Request("must not start"),),
        priority=((0, {"at": 0, "protected_in_seconds": 11}),),
        tools_factory=lambda clock: DelayedSetupTools(clock),
    )
    assert record["outcome"]["kind"] == "protected_job"
    assert record["outcome"]["status"] == "setup_failure"
    assert not events(record, "request")


def test_reply__late_owned_reply__is_logged_before_timeout(rig):
    record = rig(
        actions=(Request("late reply"),),
        limits=Limits(request_seconds=1),
        modes=("slow",),
    )
    assert record["outcome"]["kind"] == "request_timeout"
    assert events(record, "reply") == [
        {"request_id": "attempt-1:1", "text": "fake answer", "tokens": 3, "cut_off": False}
    ]


def test_reply__preempted_owned_reply__is_logged_before_priority_stop(rig):
    record = rig(
        actions=(Request("reply before preemption"),),
        modes=("slow",),
        priority=((1, {"captain_active": True}),),
    )
    assert record["outcome"]["kind"] == "captain_activity"
    assert events(record, "reply")[0]["request_id"] == "attempt-1:1"


def test_registration_drain__early_refusal_with_closed_child_pipe__records_clean_abort(rig):
    """Catches: EOF from the child during refusal escapes and replaces the abort record with a crash."""
    from playground.runner import _drain_registration_pipe

    class ClosedChildPipe:
        def poll(self, _timeout):
            return True

        def recv(self):
            raise EOFError

    _drain_registration_pipe(ClosedChildPipe(), lambda _data: None)
    record = rig(
        actions=(Request("refused before reply"),),
        modes=("stall",),
        priority=((1, {"captain_active": True}),),
    )
    assert record["outcome"]["status"] == "operational_abort"
    assert record["outcome"]["kind"] == "captain_activity"


def test_reply__duplicate_owned_reply__is_logged_without_changing_rejection(rig):
    record = rig(
        actions=(Request("first"), Request("second")),
        modes=("instant", "duplicate"),
    )
    assert record["outcome"]["kind"] == "duplicate_or_foreign_reply"
    assert [reply["request_id"] for reply in events(record, "reply")] == ["attempt-1:1", "attempt-1:1"]


def test_reply__foreign_reply__is_rejected_without_persisting_content(rig):
    from playground.fakes import FakeGateway

    class ForeignReplyGateway(FakeGateway):
        def poll(self, request_id):
            return Reply("captain:1", "private foreign reply", 4)

    record = rig(
        actions=(Request("owned request"),),
        gateway_factory=lambda clock, spec: ForeignReplyGateway(clock, spec.profile_hash, spec.models),
    )
    assert record["outcome"]["kind"] == "duplicate_or_foreign_reply"
    assert not events(record, "reply")


@pytest.mark.parametrize(
    "change,reason",
    [
        ({"pressure": "critical", "cause": "external"}, "memory_pressure"),
        ({"swap_gib": 0.5, "cause": "external"}, "swap_growth"),
        ({"free_gib": 3.9, "cause": "external"}, "memory_headroom"),
        ({"mains": False}, "mains_lost"),
    ],
)
def test_memory__external_cause__operational_abort_does_not_count(rig, change, reason):
    record = rig(actions=(Request("running"),), modes=("stall",), memory=((2, change),))
    assert record["outcome"]["status"] == "operational_abort"
    assert record["outcome"]["kind"] == reason
    assert record["outcome"]["counts_as_failure"] is False


def test_cancel__slow_ack__records_unproven_target_without_new_requests(rig):
    record = rig(
        actions=(Request("running"), Request("never")),
        modes=("stall",),
        cancel_delay=3,
        priority=((1, {"captain_active": True}),),
    )
    assert events(record, "cancellation")[-1]["target_met"] is False
    assert len(events(record, "request")) == 1
    assert "daytime live inference remains disabled" in events(record, "error")[-1]["message"]


@pytest.mark.parametrize(
    "change,reason",
    [
        ({"free_gib": 13.99}, "memory_headroom"),
        ({"pressure": "warning"}, "memory_pressure"),
        ({"mains": False}, "mains_lost"),
        ({"awake_seconds": 1199}, "awake_not_guaranteed"),
        ({"at": -6}, "invalid_reading"),
        ({"free_gib": float("nan")}, "invalid_reading"),
    ],
)
def test_admission__unsafe_memory__setup_failure_before_request(rig, change, reason):
    record = rig(actions=(Request("must not start"),), memory=((0, change),))
    assert record["outcome"]["status"] == "setup_failure"
    assert record["outcome"]["kind"] == reason
    assert not events(record, "request")


@pytest.mark.parametrize(
    "change,reason",
    [
        ({"captain_active": True}, "captain_activity"),
        ({"protected_in_seconds": 9.99}, "protected_job"),
        ({"known": False}, "priority_unknown"),
        ({"standup_finished": False}, "morning_not_ready"),
        ({"handback_recorded": False}, "morning_not_ready"),
        ({"at": -6}, "priority_unknown"),
    ],
)
def test_admission__priority_unknown_or_reserved__never_starts(rig, change, reason):
    record = rig(actions=(Request("no authority"),), priority=((0, change),))
    assert record["outcome"]["status"] == "setup_failure"
    assert record["outcome"]["kind"] == reason
    assert not events(record, "request")


@pytest.mark.parametrize(
    "change",
    [
        {"binding": "old-config"},
        {"actor": "someone-else"},
        {"reference": ""},
    ],
)
def test_approval__wrong_scope_or_actor__refuses(rig, change):
    record = rig(actions=(Request("no approval"),), approval_changes=change)
    assert record["outcome"]["kind"] == "approval_invalid"
    assert not events(record, "request")


def test_approval__expired_or_future__refuses(rig):
    for index, delta in enumerate((-900, 1)):
        record = rig(
            attempt_id=str(index), approval_changes={"approved_at": rig.now + timedelta(seconds=delta)}
        )
        assert record["outcome"]["kind"] == "approval_invalid"


@pytest.mark.parametrize(
    "identity",
    [("changed-config", (("fake-local", "digest-1"),)), ("config-1", (("fake-local", "changed-digest"),))],
)
def test_drift__changed_configuration_or_digest__refuses_next_request(rig, identity):
    record = rig(
        actions=(Request("first"), Request("second")), modes=("slow",), identity_changes=((2, identity),)
    )
    assert record["outcome"]["kind"] == "configuration_drift"
    assert len(events(record, "request")) == 1


@pytest.mark.parametrize("options", [{"checker_setup": False}, {"tool_setup": False}])
def test_setup__broken_checker_or_tools__does_not_spend_failure(rig, options):
    record = rig(actions=(Request("never"),), **options)
    assert record["outcome"]["status"] == "setup_failure"
    assert record["outcome"]["counts_as_failure"] is False
    assert not events(record, "request")


def test_checker__failed_deterministic_check__failed_attempt(rig):
    result = rig(checks={"specific_invariant": False})
    assert result["outcome"]["kind"] == "code_check_failed"
    assert result["outcome"]["counts_as_failure"] is True


@pytest.mark.parametrize("mode", ["crash", "kill"])
def test_worker__injected_crash_or_sigkill__supervisor_finishes_record(rig, mode):
    record = rig(actions=(Request("dies in service"),), modes=(mode,))
    assert record["outcome"]["kind"] == "worker_crash"
    assert record["outcome"]["counts_as_failure"] is True
    assert record["written_grade"]
    assert record["time"]["end"]
    assert len(events(record, "request")) == 1  # Written before the crash/model work.


def test_counting__three_failures__rung_pauses(rig):
    for i in range(3):
        record = rig(attempt_id=f"fail-{i}", checks={"broken": False})
        assert record["outcome"]["counts_as_failure"] is True
    record = rig(attempt_id="fourth", actions=(Request("blocked"),))
    assert record["outcome"]["kind"] == "rung_paused"
    assert not events(record, "request")


def test_counting__practice_failure__does_not_spend_rung_failure(rig):
    record = rig(rung=0, checks={"broken": False})
    assert record["outcome"]["status"] == "failed"
    assert record["outcome"]["counts_as_failure"] is False


def test_night__identical_second_attempt__refuses_repeat(rig):
    assert rig(mode="night")["outcome"]["status"] == "passed"
    second = rig(mode="night", attempt_id="second")
    assert second["outcome"]["kind"] == "night_repeat"
    assert second["outcome"]["counts_as_failure"] is False


def test_night__three_distinct_attempts__fourth_night_used(rig):
    """D12: several sequential nightly attempts, bounded at three."""
    for n in range(1, 4):
        record = rig(
            mode="night", attempt_id=f"n{n}", spec_changes={"effective_settings": (("seed", str(n)),)}
        )
        assert record["outcome"]["status"] == "passed", n
    fourth = rig(mode="night", attempt_id="n4", spec_changes={"effective_settings": (("seed", "4"),)})
    assert fourth["outcome"]["kind"] == "night_used"
    assert not events(fourth, "request")


def test_night__practice_crash__consumes_night_slot_and_blocks_identical_restart(rig):
    rig(mode="night", rung=0, actions=(Request("identical"),), modes=("crash",))
    record = rig(mode="night", rung=0, attempt_id="practice-retry", actions=(Request("identical"),))
    assert record["outcome"]["kind"] == "night_repeat"
    assert not events(record, "request")


@pytest.mark.parametrize(
    "hour,minute,expected",
    [
        (12, 14, "day_window"),
        (12, 15, "code_checks_passed"),
        (2, 15, "insufficient_window"),
        (2, 30, "day_window"),
    ],
)
def test_day_window__eastern_boundaries__honors_start_and_cleanup_cutoff(rig, hour, minute, expected):
    # UTC is Eastern +5 on this fixture date; 02:xx UTC is the previous evening.
    record = rig(at=rig.now.replace(hour=hour, minute=minute))
    assert record["outcome"]["kind"] == expected


def test_limits__invalid_caps__refuses_before_spawning(rig):
    for value in (0, -1, float("inf")):
        with pytest.raises(ValueError):
            rig(limits=replace(Limits(), request_seconds=value))
    for value in (0.9, 3.1):
        with pytest.raises(ValueError):
            rig(limits=replace(Limits(), tool_gib=value))
    with pytest.raises(ValueError):
        rig(limits=replace(Limits(), elapsed_seconds=1201))


def test_elapsed__slow_cancellation__cleanup_stays_inside_total_cap(rig):
    record = rig(
        limits=Limits(elapsed_seconds=10, request_seconds=10, tool_seconds=10),
        actions=(Request("stall"),),
        modes=("stall",),
        cancel_delay=2,
    )
    assert record["outcome"]["kind"] == "elapsed_limit"
    assert record["resources"]["elapsed_seconds"] == 10
    assert events(record, "cancellation")[-1]["target_met"] is True


def test_reply__captain_arrives_during_instant_completion__no_next_request(rig):
    record = rig(
        actions=(Request("first"), Request("never")),
        modes=("slow",),
        priority=((1, {"captain_active": True}),),
    )
    assert record["outcome"]["kind"] == "captain_activity"
    assert len(events(record, "request")) == 1
    assert record["resources"]["elapsed_seconds"] <= 3


def test_memory__own_breach_with_external_pressure__still_counts_failure(rig):
    record = rig(
        actions=(Request("stall"),),
        modes=("stall",),
        memory=((2, {"own_gib": 10.1, "pressure": "warning", "cause": "external"}),),
    )
    assert record["outcome"]["kind"] == "own_memory_limit"
    assert record["outcome"]["counts_as_failure"] is True


def test_drift__configuration_changes_while_stalled__cancels_without_waiting_for_reply(rig):
    record = rig(
        actions=(Request("stall"),),
        modes=("stall",),
        identity_changes=((2, ("changed-config", (("fake-local", "digest-1"),))),),
    )
    assert record["outcome"]["kind"] == "configuration_drift"
    assert record["resources"]["elapsed_seconds"] == 2
    assert events(record, "cancellation")[-1]["request_ack"] is True


def test_gateway__first_identity_and_request__start_record_already_durable(rig):
    from playground.fakes import FakeGateway

    class DurableCheckingGateway(FakeGateway):
        def identity(self):
            record = rig.store.read("attempt-1")
            assert record["identity"]["attempt_id"] == "attempt-1"
            assert record["time"]["start"]["utc"]
            assert record["outcome"] is None
            return super().identity()

        def begin(self, request_id, prompt, cap, deadline):
            record = rig.store.read("attempt-1")
            assert events(record, "request")[0]["id"] == request_id
            super().begin(request_id, prompt, cap, deadline)

    result = rig(
        actions=(Request("verify ordering"),),
        gateway_factory=lambda clock, spec: DurableCheckingGateway(clock, spec.profile_hash, spec.models),
    )
    assert result["outcome"]["status"] == "passed"


def test_swap__growth_spread_beyond_thirty_seconds__does_not_accumulate_forever(rig):
    from playground.fakes import FakeGateway

    class DelayedGateway(FakeGateway):
        def poll(self, request_id):
            return None if self.clock.monotonic() < 35 else super().poll(request_id)

    record = rig(
        actions=(Request("wait"),),
        memory=((2, {"swap_gib": 0.4}), (34, {"swap_gib": 0.8})),
        gateway_factory=lambda clock, spec: DelayedGateway(clock, spec.profile_hash, spec.models),
    )
    assert record["outcome"]["status"] == "passed"


def test_swap__cached_baseline__does_not_refresh_measurement_age(rig):
    from playground.fakes import FakeGateway, FakeHost

    class CachedBaselineHost(FakeHost):
        def memory(self):
            now = self.clock.monotonic()
            if now < 6:
                return Reading(0, 20, 0)
            if now < 32:
                return Reading(now, 20, 0.1)
            return Reading(now, 20, 0.5)

    class ReleaseAfterBoundaryGateway(FakeGateway):
        def poll(self, request_id):
            if self.clock.monotonic() < 34:
                return None
            return super().poll(request_id)

    record = rig(
        actions=(Request("wait through cached readings"),),
        host_factory=lambda clock, memory, priority: CachedBaselineHost(clock, memory, priority),
        gateway_factory=lambda clock, spec: ReleaseAfterBoundaryGateway(
            clock, spec.profile_hash, spec.models
        ),
    )
    assert record["outcome"]["status"] == "passed"


def test_swap__half_gib_growth_at_thirty_second_boundary__aborts(rig):
    from playground.fakes import FakeHost

    class BoundarySwapHost(FakeHost):
        def memory(self):
            now = self.clock.monotonic()
            if now < 2:
                return Reading(0, 20, 0)
            if now < 30:
                return Reading(now, 20, 0.1)
            return Reading(now, 20, 0.5)

    record = rig(
        actions=(Request("wait for boundary"),),
        host_factory=lambda clock, memory, priority: BoundarySwapHost(clock, memory, priority),
        modes=("stall",),
    )
    assert record["outcome"]["kind"] == "swap_growth"
    assert record["outcome"]["status"] == "failed"


def test_swap__older_cached_reading__preserves_newer_baseline(rig):
    from playground.fakes import FakeGateway, FakeHost

    class OutOfOrderSwapHost(FakeHost):
        def memory(self):
            now = self.clock.monotonic()
            if now < 2:
                return Reading(0, 20, 0)
            if now < 4:
                return Reading(2, 20, 0)
            if now < 6:
                return Reading(0, 20, 0)
            if now < 32:
                return Reading(now, 20, 0.1)
            return Reading(now, 20, 0.5)

    class ReleaseAfterBoundaryGateway(FakeGateway):
        def poll(self, request_id):
            if self.clock.monotonic() < 34:
                return None
            return super().poll(request_id)

    record = rig(
        actions=(Request("wait through out-of-order reading"),),
        host_factory=lambda clock, memory, priority: OutOfOrderSwapHost(clock, memory, priority),
        gateway_factory=lambda clock, spec: ReleaseAfterBoundaryGateway(
            clock, spec.profile_hash, spec.models
        ),
    )
    assert record["outcome"]["kind"] == "swap_growth"


@pytest.mark.parametrize(
    "measurements",
    [
        ((0, 0.1), (2, 0.5), (1, 0.0)),
        ((0, 0.0), (2, 0.1), (1, 0.5)),
    ],
)
def test_swap__delayed_reading__checks_pairs_in_both_time_directions(rig, measurements):
    from playground.fakes import FakeHost

    class DelayedSwapHost(FakeHost):
        def memory(self):
            now = self.clock.monotonic()
            measurement_at, swap_gib = measurements[0]
            for received_at, sample in zip((0, 2, 4), measurements):
                if now >= received_at:
                    measurement_at, swap_gib = sample
            return Reading(measurement_at, 20, swap_gib)

    record = rig(
        actions=(Request("wait for delayed swap measurement"),),
        host_factory=lambda clock, memory, priority: DelayedSwapHost(clock, memory, priority),
        modes=("stall",),
    )
    assert record["outcome"]["kind"] == "swap_growth"
    assert record["outcome"]["status"] == "failed"
    assert record["outcome"]["counts_as_failure"] is True
    assert len(events(record, "request")) == 1
    assert events(record, "cancellation")[-1]["request_ack"] is True


@pytest.mark.parametrize(
    "measurements,expected",
    [
        (((0, 0.1, "unknown"), (2, 0.5, "self"), (1, 0, "external")), "failed"),
        (((0, 0.1, "self"), (2, 0.5, "external"), (1, 0, "self")), "operational_abort"),
        (
            (
                (0, 0.2, "unknown"),
                (2, 0.5, "external"),
                (4, 0.6, "self"),
                (1, 0, "external"),
            ),
            "failed",
        ),
    ],
)
def test_swap__delayed_growth__uses_later_endpoint_cause(rig, measurements, expected):
    from playground.fakes import FakeHost

    class AttributedDelayedSwapHost(FakeHost):
        def memory(self):
            now = self.clock.monotonic()
            sample = measurements[0]
            for received_at, candidate in zip((0, 2, 4, 6), measurements):
                if now >= received_at:
                    sample = candidate
            measurement_at, swap_gib, cause = sample
            return Reading(measurement_at, 20, swap_gib, cause=cause)

    record = rig(
        actions=(Request("wait for attributed delayed swap measurement"),),
        host_factory=lambda clock, memory, priority: AttributedDelayedSwapHost(clock, memory, priority),
        modes=("stall",),
    )
    assert record["outcome"]["kind"] == "swap_growth"
    assert record["outcome"]["status"] == expected
    assert record["outcome"]["counts_as_failure"] is (expected == "failed")
    assert events(record, "cancellation")[-1]["request_ack"] is True


@pytest.mark.parametrize(
    "swap_values,cause,expected_status",
    [
        ((0, 0, 0.5), "self", "failed"),
        ((0, 0, 0.5), "external", "operational_abort"),
        ((0, 0, 0), "self", "passed"),
        ((0.5, 0.5, 0), "self", "passed"),
    ],
)
def test_swap__same_timestamp__uses_observation_order(rig, swap_values, cause, expected_status):
    from playground.fakes import FakeHost

    class TiedTimestampHost(FakeHost):
        def __init__(self, clock, memory_changes, priority_changes):
            super().__init__(clock, memory_changes, priority_changes)
            self.readings = iter(swap_values)
            self.last_swap = swap_values[0]

        def memory(self):
            self.last_swap = next(self.readings, self.last_swap)
            return Reading(0, 20, self.last_swap, cause=cause)

    record = rig(
        actions=(Request("check tied swap observations"),),
        host_factory=lambda clock, memory, priority: TiedTimestampHost(clock, memory, priority),
    )
    assert record["outcome"]["status"] == expected_status
    if expected_status != "passed":
        assert record["outcome"]["kind"] == "swap_growth"
        assert record["outcome"]["counts_as_failure"] is (expected_status == "failed")
    if expected_status == "failed":
        assert events(record, "cancellation")[-1]["request_ack"] is True


@pytest.mark.parametrize("cause", ["unknown", "external"])
def test_swap__growth_during_post_setup_admission__is_setup_failure(rig, cause):
    from playground.fakes import FakeHost, FakeTools

    class DelayedSetupTools(FakeTools):
        def setup(self):
            self.clock.sleep(2)
            return super().setup()

    class AdmissionSwapHost(FakeHost):
        def memory(self):
            swap = 0 if self.clock.monotonic() < 2 else 0.5
            return Reading(self.clock.monotonic(), 20, swap, cause=cause)

    record = rig(
        actions=(Request("must not start before safe admission"),),
        host_factory=lambda clock, memory, priority: AdmissionSwapHost(clock, memory, priority),
        tools_factory=lambda clock: DelayedSetupTools(clock),
    )
    assert record["outcome"]["kind"] == "swap_growth"
    assert record["outcome"]["status"] == "setup_failure"
    assert record["outcome"]["counts_as_failure"] is False
    assert not events(record, "request")


@pytest.mark.parametrize("awake_seconds,expected", [(1200, "setup_failure"), (1202, "passed")])
def test_admission__initial_awake_guarantee__subtracts_reading_age(rig, awake_seconds, expected):
    from playground.fakes import FakeHost

    class CachedAwakeHost(FakeHost):
        def __init__(self, clock, memory_changes, priority_changes):
            super().__init__(clock, memory_changes, priority_changes)
            clock.seconds = 4

        def memory(self):
            return Reading(2, 20, awake_seconds=awake_seconds)

    record = rig(
        host_factory=lambda clock, memory, priority: CachedAwakeHost(clock, memory, priority),
    )
    assert record["outcome"]["status"] == expected
    if expected == "setup_failure":
        assert record["outcome"]["kind"] == "awake_not_guaranteed"


@pytest.mark.parametrize("awake_seconds,expected", [(1200, "setup_failure"), (1202, "passed")])
def test_admission__post_setup_awake_guarantee__subtracts_reading_age(rig, awake_seconds, expected):
    from playground.fakes import FakeHost, FakeTools

    class DelayedSetupTools(FakeTools):
        def setup(self):
            self.clock.sleep(4)
            return super().setup()

    class CachedAwakeHost(FakeHost):
        def memory(self):
            now = self.clock.monotonic()
            if now < 4:
                return Reading(now, 20)
            return Reading(2, 20, awake_seconds=awake_seconds)

    record = rig(
        host_factory=lambda clock, memory, priority: CachedAwakeHost(clock, memory, priority),
        tools_factory=lambda clock: DelayedSetupTools(clock),
    )
    assert record["outcome"]["status"] == expected
    if expected == "setup_failure":
        assert record["outcome"]["kind"] == "awake_not_guaranteed"


def test_night__admission_lost_before_start__no_model_work(rig):
    record = rig(mode="night", actions=(Request("never"),), priority=((0, {"night_admitted": False}),))
    assert record["outcome"]["kind"] == "night_admission_lost"
    assert not events(record, "request")


def test_setup__failure_before_work__does_not_consume_night_attempt(rig):
    assert rig(mode="night", checker_setup=False)["outcome"]["status"] == "setup_failure"
    assert rig(mode="night", attempt_id="after-repair")["outcome"]["status"] == "passed"


def test_night__daylight_saving_repeated_hour__same_night_reservation(rig):
    from datetime import datetime, timezone

    first = datetime(2026, 11, 1, 5, 30, tzinfo=timezone.utc)
    second = datetime(2026, 11, 1, 6, 30, tzinfo=timezone.utc)
    assert rig(mode="night", at=first)["outcome"]["status"] == "passed"
    # The identical repeat refusal proves the fold hour shares the night key.
    assert rig(mode="night", at=second, attempt_id="fold")["outcome"]["kind"] == "night_repeat"


def test_daylight_saving__spring_window_uses_elapsed_instants(rig):
    from datetime import datetime
    from zoneinfo import ZoneInfo

    eastern = ZoneInfo("America/New_York")
    start = datetime(2027, 3, 14, 1, 30, tzinfo=eastern)
    end = datetime(2027, 3, 14, 4, 0, tzinfo=eastern)
    record = rig(
        mode="night",
        at=start,
        limits=Limits(elapsed_seconds=7200),
        spec_changes={"window_end": end},
    )
    assert record["outcome"]["kind"] == "insufficient_window"
    assert record["outcome"]["status"] == "setup_failure"


def test_daylight_saving__fold_window_order_uses_elapsed_instants(rig):
    from datetime import datetime
    from zoneinfo import ZoneInfo

    eastern = ZoneInfo("America/New_York")
    start = datetime(2026, 11, 1, 1, 30, tzinfo=eastern, fold=1)
    end = datetime(2026, 11, 1, 1, 45, tzinfo=eastern, fold=0)
    with pytest.raises(ValueError, match="empty window"):
        rig(mode="night", at=start, spec_changes={"window_end": end})


def test_daylight_saving__fold_window_membership_and_fake_clock_advance(rig):
    from datetime import datetime
    from zoneinfo import ZoneInfo
    from playground.fakes import FakeTools

    eastern = ZoneInfo("America/New_York")
    start = datetime(2026, 11, 1, 1, 30, tzinfo=eastern, fold=0)
    end = datetime(2026, 11, 1, 1, 45, tzinfo=eastern, fold=1)

    class FoldCrossingTools(FakeTools):
        def setup(self):
            self.clock.sleep(1800)
            return super().setup()

    record = rig(
        mode="night",
        at=start,
        limits=Limits(elapsed_seconds=2400),
        spec_changes={"window_end": end},
        tools_factory=lambda clock: FoldCrossingTools(clock),
    )
    assert record["outcome"]["status"] == "passed"
    assert record["time"]["end"]["eastern"].startswith("2026-11-01T01:00:00-05:00")


def test_daylight_saving__approval_age_uses_elapsed_instants(rig):
    from datetime import datetime
    from zoneinfo import ZoneInfo

    eastern = ZoneInfo("America/New_York")
    now = datetime(2026, 11, 1, 1, 10, tzinfo=eastern, fold=1)
    approved = datetime(2026, 11, 1, 1, 0, tzinfo=eastern, fold=0)
    record = rig(at=now, approval_changes={"approved_at": approved})
    assert record["outcome"]["kind"] == "approval_invalid"


@pytest.mark.parametrize(
    "origin,seconds,expected",
    [
        ((2027, 3, 14, 1, 30, 0), 3600, (2027, 3, 14, 3, 30, 0, 0)),
        ((2026, 11, 1, 1, 30, 0), 3600, (2026, 11, 1, 1, 30, 0, 1)),
    ],
)
def test_fake_clock__sleep_uses_elapsed_seconds_across_dst(origin, seconds, expected):
    from datetime import datetime
    from zoneinfo import ZoneInfo

    eastern = ZoneInfo("America/New_York")
    clock = FakeClock(datetime(*origin, tzinfo=eastern))
    clock.sleep(seconds)
    now = clock.now()
    assert (now.year, now.month, now.day, now.hour, now.minute, now.second, now.fold) == expected


def test_fake_clock__rejects_naive_origin():
    from datetime import datetime

    with pytest.raises(ValueError, match="timezone aware"):
        FakeClock(datetime(2026, 11, 4, 15))


def test_spec__rejects_naive_window_timestamp(rig):
    from datetime import datetime

    with pytest.raises(ValueError, match="timezone aware"):
        rig(spec_changes={"window_start": datetime(2026, 11, 4, 15)})


def test_crash__after_time_advanced__finalizer_preserves_elapsed_and_end_time(rig):
    record = rig(actions=(Request("first"), Request("crash")), modes=("slow", "crash"))
    assert record["outcome"]["kind"] == "worker_crash"
    assert record["resources"]["elapsed_seconds"] == 2
    assert record["time"]["end"]["utc"] == "2026-11-04T15:00:02+00:00"


def test_request__late_answer__cannot_bypass_deadline(rig):
    record = rig(actions=(Request("late"),), modes=("slow",), limits=Limits(request_seconds=1))
    assert record["outcome"]["kind"] == "request_timeout"
    assert record["outcome"]["counts_as_failure"] is True


@pytest.mark.parametrize("stage,kind", [("setup", "setup_failed"), ("check", "checker_error")])
def test_checker__infrastructure_exception__setup_failure_does_not_count(rig, monkeypatch, stage, kind):
    from playground.fakes import FakeChecker

    def broken(self):
        raise RuntimeError("synthetic checker infrastructure fault")

    monkeypatch.setattr(FakeChecker, stage, broken)
    result = rig(actions=(Request("synthetic work"),))
    assert result["outcome"]["status"] == "setup_failure"
    assert result["outcome"]["kind"] == kind
    assert result["outcome"]["counts_as_failure"] is False


def test_supervisor__gateway_breaks_nonblocking_contract__independent_backstop_terminates_worker(rig):
    import signal
    from playground.fakes import FakeGateway

    class BlockingGateway(FakeGateway):
        def poll(self, request_id):
            signal.pause()  # Real OS lifecycle fault; fake policy time cannot advance.

    record = rig(
        actions=(Request("blocked adapter"),),
        limits=Limits(elapsed_seconds=3, request_seconds=3, tool_seconds=3),
        gateway_factory=lambda clock, spec: BlockingGateway(clock, spec.profile_hash, spec.models),
    )
    assert record["outcome"]["kind"] == "elapsed_limit"
    assert record["outcome"]["counts_as_failure"] is True
    assert record["resources"]["supervisor_elapsed_seconds"] >= 1
    assert record["written_grade"]


@pytest.mark.parametrize("transport", ["live", "http", "playground-p2-mock-http"])
def test_p1__live_or_impersonated_transport__refuses_before_any_gateway_call(rig, transport):
    from playground.fakes import FakeGateway

    class LiveTransport(FakeGateway):
        def identity(self):
            raise AssertionError("P1 must refuse before contacting a live service")

    LiveTransport.transport = transport

    record = rig(
        actions=(Request("never"),),
        gateway_factory=lambda clock, spec: LiveTransport(clock, spec.profile_hash, spec.models),
    )
    assert record["outcome"]["kind"] == "p1_live_gateway_forbidden"
    assert not events(record, "request")


def test_transport__unknown_client_claiming_fake__refuses_before_service_call(rig):
    class UnknownClient:
        transport = "fake"

        def identity(self):
            raise AssertionError("a transport label cannot admit an unknown client")

    record = rig(actions=(Request("never"),), gateway_factory=lambda clock, spec: UnknownClient())
    assert record["outcome"]["kind"] == "p1_live_gateway_forbidden"
    assert not events(record, "request")


def test_cancel__signal_between_polls__detection_delay_counts_toward_two_seconds(rig):
    record = rig(
        actions=(Request("running"),),
        modes=("stall",),
        cancel_delay=1.9,
        priority=((1.1, {"captain_active": True}),),
    )
    cancel = events(record, "cancellation")[-1]
    assert cancel["signal_at"] == 1.1
    assert cancel["target_met"] is False
    assert record["resources"]["elapsed_seconds"] == pytest.approx(3.1)


def test_cancel__missing_source_timestamp__cannot_certify_captain_target(rig):
    record = rig(
        actions=(Request("running"),),
        modes=("stall",),
        priority=((1, {"captain_active": True, "captain_at": None}),),
    )
    cancel = events(record, "cancellation")[-1]
    assert cancel["signal_time_known"] is False
    assert cancel["target_met"] is False
    assert record["outcome"]["status"] == "operational_abort"


@pytest.mark.parametrize(
    "pressure,admission,allow_warning,passes",
    [
        ("warning", False, False, False),
        ("warning", False, True, True),
        ("warning", True, False, False),
        ("warning", True, True, False),
        ("critical", False, True, False),
        ("surprise", False, True, False),
        (None, False, True, False),
        ("normal", False, False, True),
    ],
)
def test_pressure__warning_is_pilot_only_and_critical_is_rejected(pressure, admission, allow_warning, passes):
    """Catches: non-pilot warning continuation or critical pressure acceptance."""
    from playground.gates import Guard, Stop
    from types import SimpleNamespace

    reading = {
        "at": 10.0,
        "free_gib": 20.0,
        "swap_gib": 0.0,
        "own_gib": 1.0,
        "tool_gib": 0.0,
        "awake_seconds": 20000.0,
        "mains": True,
        "cause": "self",
        **({} if pressure is None else {"pressure": pressure}),
    }
    from playground.contracts import Limits

    spec = SimpleNamespace(limits=Limits())
    call = lambda: Guard.validate_reading(  # noqa: E731
        spec,
        reading,
        10.0,
        admission=admission,
        allow_warning=allow_warning,
        swaps=[],
        emit=lambda *_: None,
    )
    if passes:
        call()
    else:
        with pytest.raises(Stop, match="memory_pressure"):
            call()


@pytest.mark.parametrize(
    "admission,allow_swap_growth,passes",
    [(False, True, True), (False, False, False), (True, True, False)],
)
def test_swap_growth__pilot_builder_load_exemption_ends_at_first_reply(admission, allow_swap_growth, passes):
    """Catches: load-time swap growth stops the pilot, or the exemption leaks past load/admission."""
    from playground.gates import Guard, Stop
    from types import SimpleNamespace

    reading = {
        "at": 10.0,
        "free_gib": 20.0,
        "swap_gib": 3.7,
        "own_gib": 1.0,
        "tool_gib": 0.0,
        "awake_seconds": 20000.0,
        "mains": True,
        "cause": "self",
        "pressure": "normal",
    }
    spec = SimpleNamespace(limits=Limits())
    call = lambda: Guard.validate_reading(  # noqa: E731
        spec,
        reading,
        10.0,
        admission=admission,
        allow_warning=False,
        allow_swap_growth=allow_swap_growth,
        swaps=[(9.0, 3.1, "self")],
        emit=lambda *_: None,
    )
    if passes:
        call()
    else:
        with pytest.raises(Stop, match="swap_growth"):
            call()


def test_swap_growth__resident_pilot_builder_stops_during_first_request(rig, monkeypatch):
    from datetime import datetime, timedelta
    import time

    from playground.contracts import Review, Spec
    from playground.fakes import FakeChecker, FakeGateway, FakeHost, FakeTools
    from playground.gates import EASTERN
    from playground.runner import Services, run_attempt

    now = datetime(2026, 11, 5, 3, tzinfo=EASTERN)
    limits = Limits(requests=1, elapsed_seconds=60, request_seconds=30)
    review = Review(
        "single",
        builder_requests=1,
        reviewer_requests=0,
        comparison_reviewer_models=(("reviewer", "reviewer-digest"),),
        comparison_reviewer_profile_hash="reviewer-profile",
        repair_rounds=0,
    )
    spec = Spec(
        "resident-builder",
        "night",
        0,
        "fixture",
        "brief",
        "profile",
        "profile-hash",
        (("builder", "builder-digest"),),
        now,
        now + timedelta(hours=3),
        limits,
        admission_reference="fixture-admission",
        effective_settings=(("seed", "resident-builder-seed"),),
        review=review,
    )

    class Clock:
        def __init__(self, start):
            self.start = start
            self.origin = time.monotonic()

        def now(self):
            return self.start + timedelta(seconds=time.monotonic() - self.origin)

        def monotonic(self):
            return time.monotonic()

        def sleep(self, seconds):
            time.sleep(seconds)

    clock = Clock(now)
    host = FakeHost(
        clock,
        memory_changes=((clock.monotonic() + 2.1, {"swap_gib": 0.6}),),
    )

    class Swap:
        def resident(self, model, *, until):
            assert model == "builder"
            return True

        def ensure_reviewer_absent(self, budget):
            clock.sleep(1)
            return {"reviewer_unload_seconds": 1}

    class Activity:
        def state(self, _now):
            return True, False, -1

    class Monitor:
        activity = Activity()

        def start(self):
            pass

        def close(self):
            pass

    class Driver:
        def drive(self, attempt):
            attempt.request(Request("pending builder request"))
            return "failed", "test_complete"

    class Control:
        def __init__(self, _gateway):
            self.request_ids = []

        def register(self, request_id, role="builder"):
            self.request_ids.append(request_id)

        def register_run(self, _request_id, _run_id):
            pass

        def review_swap(self, _entry):
            pass

        def completed(self, _request_id, _reply):
            pass

        def cancel(self):
            pass

        def finish(self, *, local_complete, started, signal_known):
            return {
                "request_ids": self.request_ids,
                "local_complete": local_complete,
                "upstream_released": True,
                "seconds": 0,
                "signal_time_known": signal_known,
                "target_met": local_complete,
            }

    import playground.runner as runner

    monkeypatch.setattr(
        runner,
        "policy",
        lambda *_: {"mode": "pilot-night-live", "builder_peak_gib": 2},
    )
    monkeypatch.setattr(runner, "PilotControl", Control)
    services = Services(
        clock,
        host,
        FakeGateway(clock, spec.profile_hash, spec.models, ("stall",)),
        FakeTools(clock),
        FakeChecker(),
        activity_monitor=Monitor(),
        swap=Swap(),
    )
    record = run_attempt(spec, Driver(), services, rig.store)

    assert record["outcome"]["kind"] == "swap_growth"
    assert record["outcome"]["status"] == "failed"
    assert len(events(record, "request")) == 1
