"""Tests for SimulatedClock."""

import pytest

from market_simulator.core.clock import SimulatedClock


class TestSimulatedClock:
    def test_initial_state(self):
        clock = SimulatedClock(start_time=1000.0, tick_size=0.5)
        assert clock.current_time == 1000.0
        assert clock.tick_size == 0.5
        assert clock.tick_count == 0

    def test_advance_default(self):
        clock = SimulatedClock(start_time=0.0, tick_size=1.0)
        new_time = clock.advance()
        assert new_time == 1.0
        assert clock.current_time == 1.0
        assert clock.tick_count == 1

    def test_advance_custom(self):
        clock = SimulatedClock(start_time=100.0)
        clock.advance(seconds=5.0)
        assert clock.current_time == 105.0

    def test_advance_multiple(self):
        clock = SimulatedClock(tick_size=2.0)
        clock.advance()
        clock.advance()
        clock.advance()
        assert clock.current_time == 6.0
        assert clock.tick_count == 3

    def test_advance_negative_raises(self):
        clock = SimulatedClock()
        with pytest.raises(ValueError, match="negative"):
            clock.advance(seconds=-1.0)

    def test_set_time(self):
        clock = SimulatedClock(start_time=10.0)
        clock.set_time(50.0)
        assert clock.current_time == 50.0

    def test_set_time_backwards_raises(self):
        clock = SimulatedClock(start_time=10.0)
        with pytest.raises(ValueError, match="backwards"):
            clock.set_time(5.0)

    def test_time_ns_and_time(self):
        clock = SimulatedClock(start_time=1000.5)
        assert clock.time_ns() == 1_000_500_000_000
        assert clock.time() == 1000.5
        assert clock.current_time == 1000.5

    def test_set_time_ns_is_exact_and_monotonic(self):
        clock = SimulatedClock()
        ns = 1_700_000_000_123_456_789
        clock.set_time_ns(ns)
        assert clock.time_ns() == ns
        clock.set_time_ns(ns)  # equal is allowed
        with pytest.raises(ValueError, match="backwards"):
            clock.set_time_ns(ns - 1)

    def test_float_and_ns_apis_agree(self):
        clock = SimulatedClock(start_time=10.0, tick_size=0.25)
        clock.advance()
        assert clock.time_ns() == 10_250_000_000
        clock.set_time(11.0)
        assert clock.time_ns() == 11_000_000_000

    def test_reset(self):
        clock = SimulatedClock(start_time=100.0)
        clock.advance()
        clock.advance()
        clock.reset(start_time=0.0)
        assert clock.current_time == 0.0
        assert clock.tick_count == 0
