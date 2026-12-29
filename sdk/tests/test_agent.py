"""Unit tests for Agent subscription wiring.

Broker-independent: the subscribe decorator runs synchronously at decoration time,
so these need no Redis/Kafka service.
"""

import asyncio
import uuid

import pytest

from eggai import Agent, Channel
from eggai.transport import InMemoryTransport


def test_plugin_kwargs_without_initialized_plugin_raises():
    """Passing plugin-prefixed kwargs (e.g. ``a2a_*``) to subscribe() without
    initializing that plugin via the Agent(...) constructor must raise a clear
    error rather than an opaque KeyError on self.plugins."""
    agent = Agent("test-agent")  # no a2a config -> a2a plugin not initialized

    with pytest.raises(ValueError, match="'a2a' plugin is not initialized"):

        @agent.subscribe(channel=Channel("test"), a2a_skill="greet")
        async def handler(message):
            return message

    # The guard runs before the subscription is registered, so a rejected
    # subscription must not leave a half-registered handler behind.
    assert agent._subscriptions == []


def _agent_with_handler(transport):
    channel = Channel(f"start-{uuid.uuid4().hex[:8]}", transport=transport)
    agent = Agent("start-agent", transport=transport)
    received = []

    @agent.subscribe(channel=channel)
    async def handler(message):
        received.append(message["n"])

    return agent, channel, received


@pytest.mark.asyncio
async def test_restarted_agent_handles_each_message_once():
    agent, channel, received = _agent_with_handler(InMemoryTransport())

    for n in range(3):
        await agent.start()
        await channel.publish({"n": n})
        await asyncio.sleep(0.05)
        await agent.stop()

    assert received == [0, 1, 2]


@pytest.mark.asyncio
async def test_start_retried_after_failed_connect_handles_each_message_once():
    class LateTransport(InMemoryTransport):
        failures_left = 2

        async def connect(self):
            if self.failures_left:
                self.failures_left -= 1
                raise ConnectionError("broker not up yet")
            await super().connect()

    agent, channel, received = _agent_with_handler(LateTransport())

    for _ in range(2):
        with pytest.raises(ConnectionError):
            await agent.start()
    await agent.start()
    await channel.publish({"n": 1})
    await asyncio.sleep(0.05)
    await agent.stop()

    assert received == [1]


@pytest.mark.asyncio
async def test_handler_added_between_runs_is_registered_on_restart():
    agent, channel, received = _agent_with_handler(InMemoryTransport())
    await agent.start()
    await agent.stop()
    added = []

    @agent.subscribe(channel=channel)
    async def added_handler(message):
        added.append(message["n"])

    await agent.start()
    await channel.publish({"n": 1})
    await asyncio.sleep(0.05)
    await agent.stop()

    assert received == [1]
    assert added == [1]
