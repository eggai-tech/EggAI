"""
Redis transport integration tests demonstrating core messaging functionality.

This test suite verifies:
- Basic Redis transport operation with EggAI agents
- Event-driven message flows (request -> response patterns)
- Channel-based message routing and isolation
- Direct channel subscription patterns
"""

import asyncio
import inspect
import json
import logging
import uuid

import pytest
import redis.asyncio as redis
from faststream import AckPolicy
from pydantic import BaseModel

from eggai import Agent, Channel
from eggai.schemas import BaseMessage
from eggai.transport import RedisTransport, eggai_set_default_transport


@pytest.mark.asyncio
async def test_redis(capfd):
    """
    Test basic Redis transport functionality with event-driven message flow.

    This demonstrates a common microservices pattern:
    1. External request triggers "order_requested" event
    2. Order service processes request and publishes "order_created" event
    3. Both events are handled by appropriate handlers

    This pattern is useful for decoupled, event-driven architectures.
    """
    eggai_set_default_transport(lambda: RedisTransport())

    # Create isolated test resources
    test_id = uuid.uuid4().hex[:8]
    order_service = Agent(f"order-service-{test_id}")
    order_events = Channel(f"test-order-events-{test_id}")

    # Track event processing
    events_processed = {}

    def track_event_processing(event_type: str):
        """Track which events have been processed."""
        events_processed[event_type] = events_processed.get(event_type, 0) + 1

    @order_service.subscribe(
        channel=order_events,
        filter_by_message=lambda msg: msg.get("type") == "order_requested",
    )
    async def handle_order_request(message):
        """
        Process incoming order requests and trigger order creation.

        In a real system, this might validate the order, check inventory,
        calculate pricing, etc., before confirming the order creation.
        """
        track_event_processing("order_requested")

        # Simulate order processing and publish follow-up event
        await order_events.publish(
            {
                "type": "order_created",
                "order_id": message.get("order_id", "unknown"),
                "status": "confirmed",
            }
        )

    @order_service.subscribe(
        channel=order_events,
        filter_by_message=lambda msg: msg.get("type") == "order_created",
    )
    async def handle_order_created(message):
        """
        Handle order creation confirmation events.

        This might trigger fulfillment, send confirmation emails,
        update inventory, etc.
        """
        track_event_processing("order_created")

    # Start the order processing system
    await order_service.start()

    # Simulate an order request from a customer
    await order_events.publish(
        {
            "type": "order_requested",
            "order_id": "ORD-12345",
            "customer_id": "CUST-789",
            "items": [{"product": "laptop", "quantity": 1}],
        }
    )

    # Allow time for message processing
    await asyncio.sleep(0.5)
    await order_service.stop()

    # Verify the event flow worked correctly
    assert events_processed.get("order_requested") == 1, (
        "Should process the order request"
    )
    assert events_processed.get("order_created") == 1, (
        "Should process the order creation event"
    )


@pytest.mark.asyncio
async def test_channel_subscribe_multiple():
    """
    Test multiple channel subscriptions and message routing.

    This demonstrates how channels provide message isolation:
    - Multiple subscribers to the same channel all receive messages
    - Different channels maintain separate message streams
    - Useful for fan-out patterns and service isolation
    """
    eggai_set_default_transport(lambda: RedisTransport())

    # Create isolated test resources
    test_id = uuid.uuid4().hex[:8]
    user_events = Channel(name=f"test-user-events-{test_id}")
    user_events_copy = Channel(name=f"test-user-events-{test_id}")  # Same channel name
    system_events = Channel(name=f"test-system-events-{test_id}")  # Different channel

    # Track messages received by different subscribers
    user_event_subscribers = []
    system_event_subscribers = []

    # Subscribe multiple handlers to the same channel (fan-out pattern)
    await user_events.subscribe(
        lambda event: user_event_subscribers.append(("analytics_service", event))
    )
    await user_events_copy.subscribe(
        lambda event: user_event_subscribers.append(("notification_service", event))
    )

    # Subscribe to a different channel
    await system_events.subscribe(lambda event: system_event_subscribers.append(event))

    # Publish to user events channel
    await user_events.publish(
        {
            "event": "user_login",
            "user_id": "user123",
            "timestamp": "2024-01-01T10:00:00Z",
        }
    )
    await asyncio.sleep(0.5)

    # Both subscribers to user_events should receive the message
    assert len(user_event_subscribers) == 2, (
        f"Expected 2 subscribers to receive user event, got {len(user_event_subscribers)}"
    )

    # Publish to system events channel
    await system_events.publish(
        {
            "event": "server_health_check",
            "status": "healthy",
            "timestamp": "2024-01-01T10:01:00Z",
        }
    )
    await asyncio.sleep(0.5)

    # Only system events subscriber should receive this message
    assert len(system_event_subscribers) == 1, (
        f"Expected 1 subscriber to receive system event, got {len(system_event_subscribers)}"
    )


@pytest.mark.asyncio
async def test_redis_no_ack_on_error():
    """
    Test that messages are NOT acknowledged when handler raises an exception.

    This is critical for reliability:
    - When a handler fails, the message should remain in the Pending Entries List (PEL)
    - The message should be available for redelivery (either to same or different consumer)
    - This ensures no message loss during transient failures

    The test verifies:
    1. First consumer: Handler raises exception -> message NOT acked
    2. Message remains in PEL (verified via Redis XPENDING command)
    3. Second consumer with min_idle_time claims and processes the message
    """

    # Create Redis client to inspect PEL directly
    redis_client = redis.Redis(host="localhost", port=6379, decode_responses=True)

    test_id = uuid.uuid4().hex[:8]
    channel_name = f"test-error-channel-{test_id}"
    stream_name = f"eggai.{channel_name}"

    # --- Phase 1: First consumer that will fail ---
    transport1 = RedisTransport()
    agent1 = Agent(f"failing-agent-{test_id}", transport=transport1)
    channel1 = Channel(channel_name, transport=transport1)

    first_attempt_done = asyncio.Event()

    class TransientError(Exception):
        """Simulates a transient error that should trigger retry."""

        pass

    @agent1.subscribe(channel=channel1)
    async def failing_handler(message):
        """Handler that always fails."""
        first_attempt_done.set()
        raise TransientError("Simulated transient error")

    await agent1.start()

    # Publish a message
    await channel1.publish(
        {
            "type": "test_message",
            "data": "should_be_retried",
            "test_id": test_id,
        }
    )

    # Wait for first attempt to complete
    await asyncio.wait_for(first_attempt_done.wait(), timeout=5.0)

    # Give time for the nack to be processed
    await asyncio.sleep(0.3)

    # Stop the first agent
    await agent1.stop()

    # Check that message is in the Pending Entries List (PEL)
    # The handler_id format is: {agent_name}-{handler_func_name}-{counter}
    group_name = f"failing-agent-{test_id}-failing_handler-1"
    pending_count = -1
    try:
        pending_info = await redis_client.xpending(stream_name, group_name)
        pending_count = (
            pending_info.get("pending", 0)
            if isinstance(pending_info, dict)
            else pending_info[0]
        )
    except Exception as e:
        print(f"Error checking pending: {e}")

    # --- Phase 2: Second consumer that claims and succeeds ---
    transport2 = RedisTransport()
    agent2 = Agent(f"recovery-agent-{test_id}", transport=transport2)
    channel2 = Channel(channel_name, transport=transport2)

    recovered_messages = []
    recovery_done = asyncio.Event()

    @agent2.subscribe(
        channel=channel2,
        # Use the same consumer group as the failed agent to claim its pending messages
        group=group_name,
        # Enable auto-claiming of pending messages after 100ms idle time
        min_idle_time=100,
    )
    async def recovery_handler(message):
        """Handler that successfully processes claimed messages."""
        recovered_messages.append(message)
        recovery_done.set()

    await agent2.start()

    # Wait for recovery
    try:
        await asyncio.wait_for(recovery_done.wait(), timeout=5.0)
    except asyncio.TimeoutError:
        pass

    await agent2.stop()
    await redis_client.aclose()

    # Verify behavior
    assert pending_count >= 1, (
        f"Expected at least 1 pending message after error, got {pending_count}. "
        "This suggests messages ARE being acked on error (incorrect behavior)."
    )
    assert len(recovered_messages) == 1, (
        f"Expected recovery agent to process 1 message, got {len(recovered_messages)}. "
        "Message was either acked on error or not properly claimed."
    )


@pytest.mark.asyncio
async def test_retry_on_idle_ms_basic():
    """
    Test SDK-managed PEL reclaiming via retry_on_idle_ms.

    Flow:
      1. Handler raises on the first call (message stays in PEL).
      2. Reclaimer fires after retry_on_idle_ms and moves the message to the
         .retry stream.
      3. The same handler processes the message from the retry stream and succeeds.

    Asserts:
      - Handler is invoked exactly twice (once on main, once on retry).
      - No duplicate: only one unique message payload received.
      - PEL on main stream is empty after retry succeeds.
      - PEL on retry stream is empty after retry succeeds.
    """
    redis_client = redis.Redis(host="localhost", port=6379, decode_responses=True)

    test_id = uuid.uuid4().hex[:8]
    channel_name = f"test-retry-idle-{test_id}"
    stream_name = f"eggai.{channel_name}"
    # Per-handler retry stream key (issue #225).
    group_main = f"retry-agent-{test_id}-handler-1"
    retry_stream_name = f"{stream_name}.{group_main}.retry"

    transport = RedisTransport()
    agent = Agent(f"retry-agent-{test_id}", transport=transport)
    channel = Channel(channel_name, transport=transport)

    call_count = 0
    received_payloads = []
    retry_done = asyncio.Event()

    @agent.subscribe(
        channel=channel,
        retry_on_idle_ms=500,
        retry_reclaim_interval_s=1.0,
    )
    async def handler(message):
        nonlocal call_count
        call_count += 1
        received_payloads.append(message.get("data"))
        if call_count == 1:
            raise RuntimeError("transient failure")
        retry_done.set()

    await agent.start()

    await channel.publish({"type": "test", "data": "hello", "test_id": test_id})

    # Wait for the retry handler to succeed (reclaimer fires after ~1s).
    await asyncio.wait_for(retry_done.wait(), timeout=10.0)
    # Brief pause so XACK can complete.
    await asyncio.sleep(0.3)

    await agent.stop()

    # Determine group names (mirrors agent.py handler_id format).
    group_retry = f"{group_main}-retry"

    def get_pending(info):
        return info.get("pending", 0) if isinstance(info, dict) else info[0]

    pending_main = get_pending(await redis_client.xpending(stream_name, group_main))
    pending_retry = get_pending(
        await redis_client.xpending(retry_stream_name, group_retry)
    )

    await redis_client.aclose()

    assert call_count == 2, f"Expected 2 handler calls, got {call_count}"
    assert received_payloads == ["hello", "hello"], (
        f"Unexpected payloads: {received_payloads}"
    )
    assert pending_main == 0, f"Main PEL not empty after retry: {pending_main} pending"
    assert pending_retry == 0, (
        f"Retry PEL not empty after success: {pending_retry} pending"
    )


@pytest.mark.asyncio
async def test_retry_and_dlq_fire_with_non_default_namespace(monkeypatch):
    """Regression test for issue #261.

    With a non-default EGGAI_NAMESPACE the transport used to consume on
    ``<ns>.<topic>`` while the reclaimer, retry and DLQ streams lived under
    ``eggai.<ns>.<topic>``, so retries never fired. Asserts that a failing
    handler is retried and finally dead-lettered on the namespaced keys, and
    that no ``eggai.``-prefixed shadow keys are created.
    """
    import eggai.channel as channel_mod

    namespace = f"ns{uuid.uuid4().hex[:6]}"
    monkeypatch.setattr(channel_mod, "NAMESPACE", namespace)

    # DLQ payloads are binary-framed; do not decode responses.
    redis_client = redis.Redis(host="localhost", port=6379, decode_responses=False)

    test_id = uuid.uuid4().hex[:8]
    channel_name = f"test-ns-retry-{test_id}"
    stream_name = f"{namespace}.{channel_name}"
    group_main = f"ns-agent-{test_id}-always_fails-1"
    retry_stream_name = f"{stream_name}.{group_main}.retry"
    dlq_stream_name = f"{stream_name}.{group_main}.dlq"

    transport = RedisTransport()
    agent = Agent(f"ns-agent-{test_id}", transport=transport)
    channel = Channel(channel_name, transport=transport)
    assert channel.get_name() == stream_name

    call_count = 0

    @agent.subscribe(
        channel=channel,
        retry_on_idle_ms=300,
        retry_reclaim_interval_s=0.5,
        max_retries=1,
    )
    async def always_fails(message):
        nonlocal call_count
        call_count += 1
        raise RuntimeError("poison message")

    await agent.start()
    await channel.publish({"type": "test", "data": "poison", "test_id": test_id})

    dlq_entries = []
    for _ in range(30):
        await asyncio.sleep(1.0)
        if await redis_client.exists(dlq_stream_name):
            dlq_entries = await redis_client.xrange(dlq_stream_name)
            if dlq_entries:
                break

    await agent.stop()

    shadow_keys = await redis_client.keys(f"eggai.{namespace}.*".encode())
    retry_len = await redis_client.xlen(retry_stream_name)
    await redis_client.aclose()

    assert call_count >= 2, f"Handler was never retried (calls={call_count})"
    assert retry_len >= 1, (
        "Retry stream on the namespaced key never received the message"
    )
    assert len(dlq_entries) == 1, "Message never arrived in the namespaced DLQ stream"
    assert shadow_keys == [], f"Unexpected eggai.-prefixed shadow keys: {shadow_keys}"


@pytest.mark.asyncio
async def test_retry_does_not_fan_out_to_other_handlers():
    """
    Regression test for issue #225.

    When two handlers subscribe to the same channel with different consumer
    groups, a nack in one handler must NOT cause the message to be re-delivered
    to the other handler that already acked it. The pre-fix behaviour was that
    the reclaimer for the failing group XADDed the payload to a shared
    ``{channel}.retry`` stream, and every other handler's auto-created
    ``-retry`` consumer group on that same shared key received the entry.
    """
    redis_client = redis.Redis(host="localhost", port=6379, decode_responses=True)

    test_id = uuid.uuid4().hex[:8]
    channel_name = f"test-no-fanout-{test_id}"

    transport = RedisTransport()
    agent_ok = Agent(f"agent-ok-{test_id}", transport=transport)
    agent_fail = Agent(f"agent-fail-{test_id}", transport=transport)
    channel = Channel(channel_name, transport=transport)

    ok_calls: list[str] = []
    fail_calls: list[str] = []
    fail_retry_done = asyncio.Event()

    @agent_ok.subscribe(
        channel=channel,
        retry_on_idle_ms=300,
        retry_reclaim_interval_s=0.5,
    )
    async def handler_ok(message):
        ok_calls.append(message.get("data"))

    @agent_fail.subscribe(
        channel=channel,
        retry_on_idle_ms=300,
        retry_reclaim_interval_s=0.5,
    )
    async def handler_fail(message):
        fail_calls.append(message.get("data"))
        if len(fail_calls) == 1:
            raise RuntimeError("first attempt fails")
        fail_retry_done.set()

    await agent_ok.start()
    await agent_fail.start()

    await channel.publish({"type": "test", "data": "x", "test_id": test_id})

    # Wait for the failing handler to retry-succeed.
    await asyncio.wait_for(fail_retry_done.wait(), timeout=10.0)
    # Give any potential fan-out replay a chance to land in handler_ok.
    await asyncio.sleep(2.0)

    await agent_ok.stop()
    await agent_fail.stop()
    # Clean up the per-handler retry/dlq streams + consumer groups this test
    # created (deleting a stream also drops its consumer groups).
    for key in await redis_client.keys(f"eggai.{channel_name}*"):
        await redis_client.delete(key)
    await redis_client.aclose()

    assert len(ok_calls) == 1, (
        f"handler_ok should have processed the message exactly once, got "
        f"{len(ok_calls)} calls. Pre-fix behaviour: handler_fail's retry "
        f"republish on the shared retry stream would have re-delivered the "
        f"message to handler_ok via its `-retry` group."
    )
    assert len(fail_calls) == 2, (
        f"handler_fail should have been called twice (1 original + 1 retry), "
        f"got {len(fail_calls)} calls."
    )
    # Lock in payload identity, not just call counts.
    assert ok_calls == ["x"], f"handler_ok saw unexpected payloads: {ok_calls}"
    assert fail_calls == ["x", "x"], (
        f"handler_fail should have seen payload 'x' on the original and the "
        f"retry, got {fail_calls}"
    )


@pytest.mark.asyncio
async def test_retry_on_idle_ms_no_retry_retry_stream():
    """
    Persistent failure in the retry handler must NOT create a .retry.retry stream.
    The retry-stream reclaimer re-queues back to the same retry stream.

    Asserts:
      - The deep per-handler-nested ".retry.retry" key (which the _internal_retry
        guard prevents) is never created.
      - More broadly, no key under this channel ends with ".retry.retry" at all.
        This also catches a regression where the retry reclaimer's republish
        target gains a stray ".retry" suffix — that produces
        eggai.{channel}.{group}.retry.retry, which does NOT embed the group
        segment and so would slip past the nested-key check alone.
      - The retry handler is called multiple times (reclaimer keeps requeueing).
    """
    redis_client = redis.Redis(host="localhost", port=6379, decode_responses=True)

    test_id = uuid.uuid4().hex[:8]
    channel_name = f"test-no-retry-retry-{test_id}"
    # Per-handler retry key (issue #225). The forbidden ".retry.retry" would
    # nest under the new per-handler retry key, so check that path.
    group_main = f"persistent-fail-agent-{test_id}-always_failing_handler-1"
    retry_retry_stream = (
        f"eggai.{channel_name}.{group_main}.retry.{group_main}-retry.retry"
    )

    transport = RedisTransport()
    agent = Agent(f"persistent-fail-agent-{test_id}", transport=transport)
    channel = Channel(channel_name, transport=transport)

    call_count = 0
    second_retry_seen = asyncio.Event()

    @agent.subscribe(
        channel=channel,
        retry_on_idle_ms=300,
        retry_reclaim_interval_s=0.5,
    )
    async def always_failing_handler(message):
        nonlocal call_count
        call_count += 1
        if call_count >= 3:
            second_retry_seen.set()
        raise RuntimeError("persistent failure")

    await agent.start()

    await channel.publish({"type": "test", "data": "will-fail", "test_id": test_id})

    # Wait long enough for at least two reclaim cycles.
    await asyncio.wait_for(second_retry_seen.wait(), timeout=15.0)

    await agent.stop()

    retry_retry_exists = await redis_client.exists(retry_retry_stream)
    # Broad guard: no stream under this channel may end with ".retry.retry",
    # regardless of which segments precede it.
    all_keys = await redis_client.keys(f"eggai.{channel_name}*")
    retry_retry_keys = [k for k in all_keys if k.endswith(".retry.retry")]
    # Clean up the streams + consumer groups this test created.
    for key in all_keys:
        await redis_client.delete(key)
    await redis_client.aclose()

    assert retry_retry_exists == 0, (
        f"A .retry.retry stream was created: {retry_retry_stream}"
    )
    assert not retry_retry_keys, (
        f"Stream(s) ending in '.retry.retry' were created: {retry_retry_keys}"
    )
    assert call_count >= 3, (
        f"Expected handler to be called at least 3 times, got {call_count}"
    )


@pytest.mark.asyncio
async def test_retry_on_idle_ms_conflict_with_min_idle_time():
    """Setting both min_idle_time and retry_on_idle_ms must raise ValueError."""
    transport = RedisTransport()
    agent = Agent("conflict-agent", transport=transport)
    channel = Channel("test-conflict-channel", transport=transport)

    with pytest.raises(ValueError, match="mutually exclusive"):

        @agent.subscribe(channel=channel, min_idle_time=100, retry_on_idle_ms=500)
        async def handler(message):
            pass


@pytest.mark.asyncio
async def test_retry_on_idle_ms_uses_channel_stream_keys():
    """Reclaimer configs must target the exact Redis stream keys FastStream uses.

    The channel name arrives already namespaced by ``Channel`` (issue #261);
    the transport must not add a second prefix.
    """
    transport = RedisTransport()

    async def handler(message):
        return message

    await transport.subscribe(
        "orders",
        handler,
        handler_id="orders-handler-1",
        retry_on_idle_ms=500,
    )

    assert transport._reclaimer_manager is not None

    configs = sorted(
        transport._reclaimer_manager._configs.values(),
        key=lambda config: config.stream,
    )

    assert len(configs) == 2
    assert configs[0].stream == "orders"
    # Per-handler retry/dlq keys (issue #225).
    assert configs[0].retry_stream == "orders.orders-handler-1.retry"
    # Default max_retries=5 should set up DLQ stream
    assert configs[0].max_retries == 5
    assert configs[0].dlq_stream == "orders.orders-handler-1.dlq"
    assert configs[1].stream == "orders.orders-handler-1.retry"
    assert configs[1].retry_stream == "orders.orders-handler-1.retry"
    assert configs[1].max_retries == 5
    assert configs[1].dlq_stream == "orders.orders-handler-1.dlq"


@pytest.mark.asyncio
@pytest.mark.parametrize("policy", [AckPolicy.ACK, AckPolicy.ACK_FIRST])
async def test_retry_on_idle_ms_rejects_acking_ack_policies(policy):
    """retry_on_idle_ms with an ack policy that ACKs on failure must raise.

    ACK / ACK_FIRST acknowledge messages even when the handler fails, emptying
    the PEL the reclaimer scans — so retries and the DLQ would silently never
    fire. The subscription is rejected up front instead.
    """
    transport = RedisTransport()

    async def handler(message):
        return message

    with pytest.raises(ValueError, match="ack_policy"):
        await transport.subscribe(
            "orders",
            handler,
            handler_id="orders-handler-1",
            retry_on_idle_ms=500,
            ack_policy=policy,
        )


@pytest.mark.asyncio
async def test_retry_stream_pins_last_id_to_new_entries():
    """The retry stream must consume only new entries, even when the operator
    starts the main group at the beginning of the stream with group_start="0"
    (issue #225 review).

    Otherwise restarting with last_id='0' to re-drain the main backlog would
    also replay the retry stream's history on every restart.
    """
    transport = RedisTransport()

    async def handler(message):
        return message

    await transport.subscribe(
        "orders",
        handler,
        handler_id="orders-handler-1",
        retry_on_idle_ms=500,
        group_start="0",
    )

    subs = {s.stream_key: s for s in transport._stream_subscriptions}
    # Main stream honours the operator's replay request...
    assert subs["orders"].group_create_id == "0"
    # ...but the retry stream is pinned to new entries regardless ("$" == ">").
    assert subs["orders.orders-handler-1.retry"].group_create_id == "$"


@pytest.mark.asyncio
async def test_retry_on_idle_ms_defaults_max_records_to_one():
    """With the reclaimer on, an unset max_records becomes 1 on the main and
    the retry stream; an explicit value and batch mode are left alone."""

    async def handler(message):
        return message

    def max_records(transport):
        return {
            s.stream_sub.name: s.stream_sub.max_records
            for s in transport.broker.subscribers
        }

    transport = RedisTransport()
    await transport.subscribe(
        "orders", handler, handler_id="orders-handler-1", retry_on_idle_ms=500
    )
    assert max_records(transport) == {
        "orders": 1,
        "orders.orders-handler-1.retry": 1,
    }

    transport = RedisTransport()
    await transport.subscribe(
        "orders",
        handler,
        handler_id="orders-handler-1",
        retry_on_idle_ms=500,
        max_records=10,
    )
    assert max_records(transport) == {
        "orders": 10,
        "orders.orders-handler-1.retry": 10,
    }

    transport = RedisTransport()
    await transport.subscribe(
        "orders",
        handler,
        handler_id="orders-handler-1",
        retry_on_idle_ms=500,
        batch=True,
    )
    assert set(max_records(transport).values()) == {None}

    # No reclaimer: unchanged.
    transport = RedisTransport()
    await transport.subscribe("orders", handler, handler_id="orders-handler-1")
    assert max_records(transport) == {"orders": None}


@pytest.mark.asyncio
async def test_retry_on_idle_ms_does_not_reclaim_entries_queued_behind_a_slow_handler():
    """A backlog waiting at startup must not be read into the PEL all at once.

    Without a COUNT, one XREADGROUP hands the consumer every waiting entry; they
    all enter its PEL and are handled one by one. An entry queued behind slow
    handlers goes idle past retry_on_idle_ms without ever having started, the
    reclaimer moves it to .retry, and the handler runs it twice (once from the
    local list, once from the retry stream).
    """
    redis_client = redis.Redis(host="localhost", port=6379, decode_responses=True)

    test_id = uuid.uuid4().hex[:8]
    channel_name = f"test-prefetch-{test_id}"
    stream_name = f"eggai.{channel_name}"
    group = f"prefetch-agent-{test_id}-handler-1"

    producer = RedisTransport()
    await producer.connect()
    for n in range(1, 5):
        await Channel(channel_name, transport=producer).publish(
            {"type": "t", "data": {"n": n}}
        )

    transport = RedisTransport()
    agent = Agent(f"prefetch-agent-{test_id}", transport=transport)
    calls = []
    all_seen = asyncio.Event()

    @agent.subscribe(
        channel=Channel(channel_name, transport=transport),
        group=group,
        group_start="0",
        retry_on_idle_ms=1000,
        retry_reclaim_interval_s=0.25,
    )
    async def handler(message):
        calls.append(message["data"]["n"])
        if set(calls) == {1, 2, 3, 4}:
            all_seen.set()
        await asyncio.sleep(1.0)

    try:
        await agent.start()
        await asyncio.sleep(0.5)
        # Only the entry being handled is claimed; the rest stays in the stream
        # where another consumer could take it.
        pending = await redis_client.xpending(stream_name, group)
        (info,) = [
            g
            for g in await redis_client.xinfo_groups(stream_name)
            if g["name"] == group
        ]
        assert pending["pending"] == 1
        assert info["lag"] == 3

        await asyncio.wait_for(all_seen.wait(), timeout=10.0)
        # Leave time for a redelivery through .retry to show up.
        await asyncio.sleep(2.0)
    finally:
        await agent.stop()
        await producer.disconnect()
        await redis_client.delete(stream_name, f"{stream_name}.{group}.retry")
        await redis_client.aclose()

    assert sorted(calls) == [1, 2, 3, 4], f"handler runs: {calls}"


@pytest.mark.asyncio
async def test_retry_stream_gets_its_own_tracing_destination(monkeypatch):
    """The retry-stream subscriber must be traced with the retry stream as its
    destination, not the original channel (issue #225 review).

    The handler is tracing-wrapped per stream so retry-stream consumption can be
    dashboarded separately from the main stream. Spying on make_tracing_wrapper
    avoids needing OpenTelemetry installed.
    """
    import eggai.tracing as tracing_mod

    wrapped_channels = []

    def spy_wrapper(channel_name, handler):
        wrapped_channels.append(channel_name)
        return handler

    monkeypatch.setattr(tracing_mod, "make_tracing_wrapper", spy_wrapper)

    transport = RedisTransport()

    async def handler(message):
        return message

    await transport.subscribe(
        "orders",
        handler,
        handler_id="orders-handler-1",
        retry_on_idle_ms=500,
    )

    # Main stream wrapped with the channel; retry stream wrapped with the
    # per-handler retry key — and wrapped exactly once each (no double-wrap).
    assert wrapped_channels == ["orders", "orders.orders-handler-1.retry"]


@pytest.mark.asyncio
async def test_duplicate_subscribe_dedups_stream_subscriptions():
    """Repeated subscribe() with an identical (stream_key, group) collapses to a
    single tracked subscription, so the monitor does not issue redundant
    XGROUP CREATE per duplicate (issue #225 review).
    """
    transport = RedisTransport()

    async def handler(message):
        return message

    await transport.subscribe("orders", handler, handler_id="orders-handler-1")
    await transport.subscribe("orders", handler, handler_id="orders-handler-1")

    orders_infos = [
        s for s in transport._stream_subscriptions if s.stream_key == "orders"
    ]
    assert len(orders_infos) == 1


@pytest.mark.asyncio
async def test_subscribe_rolls_back_partial_registration_on_failure(monkeypatch):
    """If retry-stream setup raises, subscribe() unwinds the in-memory reclaimer
    configs and stream-subscription entries it registered, so a retried start()
    does not accumulate orphans (issue #225 review).
    """
    transport = RedisTransport()
    real_setup = transport._setup_reclaimer
    calls = {"n": 0}

    def flaky_setup(**kwargs):
        calls["n"] += 1
        # 2nd call = retry-stream reclaimer, after the recursive retry subscribe
        # has already registered its own stream entry and broker subscriber.
        if calls["n"] == 2:
            raise RuntimeError("boom during retry setup")
        return real_setup(**kwargs)

    monkeypatch.setattr(transport, "_setup_reclaimer", flaky_setup)

    async def handler(message):
        return message

    with pytest.raises(RuntimeError, match="boom"):
        await transport.subscribe(
            "orders", handler, handler_id="orders-handler-1", retry_on_idle_ms=500
        )

    # Every reversible registration this call made is rolled back.
    assert transport._stream_subscriptions == set()
    if transport._reclaimer_manager is not None:
        assert transport._reclaimer_manager._configs == {}


@pytest.mark.asyncio
async def test_retry_on_idle_ms_metadata():
    """
    Verify that _retry_count and _original_message_id are injected into the
    message fields when it is delivered via the retry stream.
    """
    test_id = uuid.uuid4().hex[:8]
    channel_name = f"test-retry-meta-{test_id}"

    transport = RedisTransport()
    agent = Agent(f"meta-agent-{test_id}", transport=transport)
    channel = Channel(channel_name, transport=transport)

    call_count = 0
    retry_fields: dict = {}
    retry_done = asyncio.Event()

    @agent.subscribe(
        channel=channel,
        retry_on_idle_ms=300,
        retry_reclaim_interval_s=0.5,
    )
    async def handler(message):
        nonlocal call_count
        call_count += 1
        if call_count == 1:
            raise RuntimeError("first attempt fails")
        retry_fields.update(message)
        retry_done.set()

    await agent.start()
    await channel.publish({"type": "test", "data": "check-meta", "test_id": test_id})

    await asyncio.wait_for(retry_done.wait(), timeout=10.0)
    await agent.stop()

    assert "_retry_count" in retry_fields, "Missing _retry_count in retry delivery"
    assert retry_fields["_retry_count"] == "1", (
        f"Expected _retry_count='1', got {retry_fields.get('_retry_count')!r}"
    )
    assert "_original_message_id" in retry_fields, (
        "Missing _original_message_id in retry delivery"
    )


@pytest.mark.asyncio
async def test_inject_retry_metadata_malformed_payload(caplog):
    """_inject_retry_metadata logs a warning and reports parse failure for unparseable input."""
    from eggai.transport.pending_reclaimer import _inject_retry_metadata

    garbage = b"\x00\x01\x02not-valid-binary-format"
    with caplog.at_level(logging.WARNING, logger="eggai.transport.pending_reclaimer"):
        result = _inject_retry_metadata(garbage, "0-1")
    # None signals the caller to treat this as a poison message (route to DLQ /
    # drop) instead of re-queueing it forever.
    assert result is None
    assert any("Failed to inject retry metadata" in r.message for r in caplog.records)


def test_inject_retry_metadata_non_ascii_header():
    """Header length prefixes are byte counts, so multi-byte UTF-8 values survive re-encoding."""
    from struct import pack

    from faststream.redis.parser.binary import BinaryMessageFormatV1

    from eggai.transport.pending_reclaimer import (
        _encode_body,
        _inject_retry_metadata,
    )

    headers = {"correlation_id": "c1", "x-tenant": "münchen", "x-after": "abc"}
    headers_bytes = b""
    for key, value in headers.items():
        for raw in (key.encode(), value.encode()):
            headers_bytes += pack(">H", len(raw)) + raw
    headers_start = 18
    envelope = (
        BinaryMessageFormatV1.IDENTITY_HEADER
        + pack(">H", 1)
        + pack(">I", headers_start)
        + pack(">I", 2 + headers_start + len(headers_bytes))
        + pack(">H", len(headers))
        + headers_bytes
        + b'{"type":"t","data":{}}'
    )

    parsed = _inject_retry_metadata(envelope, "1-0")

    assert parsed is not None
    parsed_headers, body_dict, count = parsed
    assert count == 1
    new_data = _encode_body(parsed_headers, body_dict)
    body, reparsed_headers = BinaryMessageFormatV1.parse(new_data)
    assert reparsed_headers == headers
    assert json.loads(body)["_retry_count"] == "1"


@pytest.mark.asyncio
async def test_reclaimer_manager_start_stop_cycles():
    """PendingReclaimerManager handles repeated start/stop without leaking clients."""
    from eggai.transport.pending_reclaimer import (
        PendingReclaimerManager,
        ReclaimerConfig,
    )

    manager = PendingReclaimerManager()
    assert manager._redis_client is None

    manager.add(
        ReclaimerConfig(
            stream="test-stream",
            group="test-group",
            consumer="test-consumer",
            retry_stream="test-stream.retry",
            min_idle_ms=60_000,
            interval_s=60.0,
        )
    )

    # First cycle
    await manager.start()
    assert manager._redis_client is not None
    await manager.stop()
    assert manager._redis_client is None

    # Second cycle — must not raise or leak the previous client
    await manager.start()
    assert manager._redis_client is not None
    await manager.stop()
    assert manager._redis_client is None


@pytest.mark.asyncio
async def test_reclaimer_manager_stop_without_start():
    """Calling stop() before start() must not raise."""
    from eggai.transport.pending_reclaimer import PendingReclaimerManager

    manager = PendingReclaimerManager()
    await manager.stop()  # should not raise


@pytest.mark.asyncio
async def test_max_retries_routes_to_dlq():
    """
    When max_retries=2, a poison message should be routed to the DLQ after
    2 retry attempts (3 total handler calls: 1 original + 2 retries).
    On the 3rd reclaim cycle (_retry_count=3 > max_retries=2), it goes to DLQ.
    """
    redis_client = redis.Redis(host="localhost", port=6379, decode_responses=False)

    test_id = uuid.uuid4().hex[:8]
    channel_name = f"test-dlq-{test_id}"
    # Per-handler DLQ key (issue #225).
    group_main = f"dlq-agent-{test_id}-always_fails-1"
    dlq_stream_name = f"eggai.{channel_name}.{group_main}.dlq"

    transport = RedisTransport()
    agent = Agent(f"dlq-agent-{test_id}", transport=transport)
    channel = Channel(channel_name, transport=transport)

    call_count = 0
    dlq_arrived = asyncio.Event()

    @agent.subscribe(
        channel=channel,
        retry_on_idle_ms=300,
        retry_reclaim_interval_s=0.5,
        max_retries=2,
    )
    async def always_fails(message):
        nonlocal call_count
        call_count += 1
        raise RuntimeError("poison message")

    await agent.start()
    await channel.publish({"type": "test", "data": "poison", "test_id": test_id})

    # Poll for the DLQ stream to appear with an entry.
    for _ in range(30):
        await asyncio.sleep(1.0)
        if await redis_client.exists(dlq_stream_name):
            entries = await redis_client.xrange(dlq_stream_name)
            if entries:
                dlq_arrived.set()
                break

    await agent.stop()

    assert dlq_arrived.is_set(), "Message never arrived in DLQ stream"

    # Inspect DLQ entry
    entries = await redis_client.xrange(dlq_stream_name)
    assert len(entries) == 1, f"Expected 1 DLQ entry, got {len(entries)}"

    _msg_id, fields = entries[0]
    # Parse the binary __data__ field to check metadata
    import json

    from faststream.redis.parser.binary import BinaryMessageFormatV1

    body_bytes, _headers = BinaryMessageFormatV1.parse(fields[b"__data__"])
    body = json.loads(body_bytes)
    # The exhausted budget is recorded as _dlq_retries (== max_retries) and
    # _retry_count is reset so a DLQ consumer with its own retries starts fresh.
    assert body["_dlq_retries"] == "2", body
    assert body["_retry_count"] == "0", body
    assert body["_dlq_reason"] == "max_retries"
    assert "_original_message_id" in body

    await redis_client.aclose()


@pytest.mark.asyncio
async def test_max_retries_on_dlq_callback():
    """on_dlq callback is invoked when a message is routed to the DLQ."""
    redis_client = redis.Redis(host="localhost", port=6379, decode_responses=False)

    test_id = uuid.uuid4().hex[:8]
    channel_name = f"test-dlq-cb-{test_id}"
    transport = RedisTransport()
    agent = Agent(f"dlq-cb-agent-{test_id}", transport=transport)
    channel = Channel(channel_name, transport=transport)

    callback_calls = []
    dlq_callback_fired = asyncio.Event()

    async def my_on_dlq(fields, msg_id, retry_count):
        callback_calls.append(
            {"fields": fields, "msg_id": msg_id, "retry_count": retry_count}
        )
        dlq_callback_fired.set()

    @agent.subscribe(
        channel=channel,
        retry_on_idle_ms=300,
        retry_reclaim_interval_s=0.5,
        max_retries=1,
        on_dlq=my_on_dlq,
    )
    async def always_fails(message):
        raise RuntimeError("poison")

    await agent.start()
    await channel.publish({"type": "test", "data": "cb-test", "test_id": test_id})

    # Wait for callback
    try:
        await asyncio.wait_for(dlq_callback_fired.wait(), timeout=15.0)
    except asyncio.TimeoutError:
        pass

    await agent.stop()
    await redis_client.aclose()

    assert len(callback_calls) >= 1, "on_dlq callback was never invoked"
    assert callback_calls[0]["retry_count"] > 1, (
        f"Expected retry_count > 1, got {callback_calls[0]['retry_count']}"
    )
    # on_dlq should receive a parsed dict, not raw bytes
    fields = callback_calls[0]["fields"]
    assert isinstance(fields, dict), f"Expected parsed dict, got {type(fields)}"
    assert "test_id" in fields, (
        f"Expected 'test_id' key in parsed message, got {fields.keys()}"
    )
    assert fields["test_id"] == test_id


@pytest.mark.asyncio
async def test_max_retries_none_disables_dlq():
    """
    Setting max_retries=None should disable DLQ — messages retry indefinitely.
    No .dlq stream should be created.
    """
    redis_client = redis.Redis(host="localhost", port=6379, decode_responses=True)

    test_id = uuid.uuid4().hex[:8]
    channel_name = f"test-no-dlq-{test_id}"
    # Per-handler DLQ key (issue #225).
    group_main = f"no-dlq-agent-{test_id}-always_fails-1"
    dlq_stream_name = f"eggai.{channel_name}.{group_main}.dlq"

    transport = RedisTransport()
    agent = Agent(f"no-dlq-agent-{test_id}", transport=transport)
    channel = Channel(channel_name, transport=transport)

    call_count = 0
    enough_retries = asyncio.Event()

    @agent.subscribe(
        channel=channel,
        retry_on_idle_ms=300,
        retry_reclaim_interval_s=0.5,
        max_retries=None,
    )
    async def always_fails(message):
        nonlocal call_count
        call_count += 1
        if call_count >= 4:
            enough_retries.set()
        raise RuntimeError("persistent failure")

    await agent.start()
    await channel.publish({"type": "test", "data": "no-dlq", "test_id": test_id})

    await asyncio.wait_for(enough_retries.wait(), timeout=15.0)
    await agent.stop()

    dlq_exists = await redis_client.exists(dlq_stream_name)
    await redis_client.aclose()

    assert dlq_exists == 0, "DLQ stream should not exist when max_retries=None"
    assert call_count >= 4, f"Expected at least 4 handler calls, got {call_count}"


@pytest.mark.asyncio
async def test_max_retries_requires_retry_on_idle_ms():
    """Setting max_retries without retry_on_idle_ms must raise ValueError."""
    transport = RedisTransport()
    agent = Agent("dlq-validation-agent", transport=transport)
    channel = Channel("test-dlq-validation", transport=transport)

    with pytest.raises(ValueError, match="max_retries requires retry_on_idle_ms"):

        @agent.subscribe(channel=channel, max_retries=3)
        async def handler(message):
            pass


@pytest.mark.asyncio
async def test_max_retries_validation():
    """max_retries=0 and max_retries=-1 must raise ValueError."""
    transport = RedisTransport()
    agent = Agent("dlq-val-agent", transport=transport)
    channel = Channel("test-dlq-val", transport=transport)

    with pytest.raises(ValueError, match="max_retries must be >= 1"):

        @agent.subscribe(channel=channel, retry_on_idle_ms=500, max_retries=0)
        async def handler_zero(message):
            pass

    with pytest.raises(ValueError, match="max_retries must be >= 1"):

        @agent.subscribe(channel=channel, retry_on_idle_ms=500, max_retries=-1)
        async def handler_neg(message):
            pass


@pytest.mark.asyncio
async def test_dlq_stream_naming():
    """Reclaimer configs derive the DLQ stream name from the channel as given."""
    transport = RedisTransport()

    async def handler(message):
        return message

    await transport.subscribe(
        "orders",
        handler,
        handler_id="orders-handler-1",
        retry_on_idle_ms=500,
        max_retries=3,
    )

    assert transport._reclaimer_manager is not None

    configs = list(transport._reclaimer_manager._configs.values())
    expected_dlq = "orders.orders-handler-1.dlq"
    for config in configs:
        assert config.dlq_stream == expected_dlq, (
            f"Expected dlq_stream={expected_dlq!r}, got {config.dlq_stream}"
        )


@pytest.mark.asyncio
async def test_monitor_tracks_stream_subscriptions():
    """subscribe() populates _stream_subscriptions for the group monitor."""
    transport = RedisTransport()

    async def handler(message):
        return message

    await transport.subscribe(
        "orders",
        handler,
        handler_id="orders-handler-1",
        retry_on_idle_ms=500,
    )

    # Main subscription + retry subscription
    assert len(transport._stream_subscriptions) == 2
    stream_keys = [s.stream_key for s in transport._stream_subscriptions]
    assert "orders" in stream_keys
    # Per-handler retry stream key (issue #225).
    assert "orders.orders-handler-1.retry" in stream_keys

    groups = [s.group for s in transport._stream_subscriptions]
    assert "orders-handler-1" in groups
    assert "orders-handler-1-retry" in groups

    # Both use last_id=">" so group_create_id should be "$"
    for sub in transport._stream_subscriptions:
        assert sub.group_create_id == "$"


@pytest.mark.asyncio
async def test_nogroup_recovery_via_monitor():
    """
    When Redis loses a stream, the background group monitor should recreate
    the consumer group so that FastStream's consume loop recovers without
    a pod restart.
    """
    redis_client = redis.Redis(host="localhost", port=6379, decode_responses=True)

    test_id = uuid.uuid4().hex[:8]
    channel_name = f"test-nogroup-{test_id}"
    stream_name = f"eggai.{channel_name}"

    transport = RedisTransport(group_monitor_interval_s=1.0)
    agent = Agent(f"nogroup-agent-{test_id}", transport=transport)
    channel = Channel(channel_name, transport=transport)

    first_msg = asyncio.Event()
    second_msg = asyncio.Event()

    @agent.subscribe(channel=channel)
    async def handler(message):
        if first_msg.is_set():
            second_msg.set()
        else:
            first_msg.set()

    await agent.start()

    # Verify initial message processing works
    await channel.publish({"type": "test", "data": "before-delete", "test_id": test_id})
    await asyncio.wait_for(first_msg.wait(), timeout=5.0)
    assert first_msg.is_set()

    # Simulate Redis data loss by deleting the stream
    await redis_client.delete(stream_name)

    # Wait for the monitor to recreate the group (interval=1s + FastStream retry~4.5s)
    await asyncio.sleep(12)

    # Publish a new message — should be processed after recovery
    await channel.publish(
        {"type": "test", "data": "after-recovery", "test_id": test_id}
    )

    try:
        await asyncio.wait_for(second_msg.wait(), timeout=10.0)
    except asyncio.TimeoutError:
        pass

    await agent.stop()
    await redis_client.aclose()

    assert second_msg.is_set(), "Expected second message to be set"


@pytest.mark.asyncio
async def test_reclaimer_nogroup_recovery():
    """
    When the reclaimer encounters a NOGROUP error it should recreate the
    consumer group and continue on the next cycle instead of logging an
    unhandled exception every interval.
    """
    from eggai.transport.pending_reclaimer import (
        PendingReclaimerManager,
        ReclaimerConfig,
    )

    redis_client = redis.Redis(host="localhost", port=6379, decode_responses=True)

    test_id = uuid.uuid4().hex[:8]
    stream_name = f"eggai.test-reclaimer-nogroup-{test_id}"
    group_name = f"test-group-{test_id}"

    # Create a stream and consumer group, then delete the stream
    await redis_client.xgroup_create(stream_name, group_name, id="$", mkstream=True)
    await redis_client.delete(stream_name)

    manager = PendingReclaimerManager()
    manager.add(
        ReclaimerConfig(
            stream=stream_name,
            group=group_name,
            consumer=f"{group_name}-reclaimer",
            retry_stream=f"{stream_name}.retry",
            min_idle_ms=1000,
            interval_s=0.5,
        )
    )

    await manager.start()
    # Give the reclaimer time to hit NOGROUP and recover
    await asyncio.sleep(2)
    await manager.stop()

    # The reclaimer should have recreated the group
    groups = await redis_client.xinfo_groups(stream_name)
    group_names = [
        g["name"] if isinstance(g["name"], str) else g["name"].decode() for g in groups
    ]
    assert group_name in group_names, (
        f"Expected group {group_name} to be recreated, found {group_names}"
    )

    await redis_client.delete(stream_name)
    await redis_client.aclose()


@pytest.mark.asyncio
async def test_partial_group_loss_redelivers_existing_messages():
    """
    When the consumer group is lost but the stream still has messages
    (partial loss), the monitor should recreate the group with id="0"
    so existing unprocessed messages are redelivered — not dropped.

    With the old id="$" behaviour, the message published while the group
    was missing would be permanently skipped.
    """
    redis_client = redis.Redis(host="localhost", port=6379, decode_responses=True)

    test_id = uuid.uuid4().hex[:8]
    channel_name = f"test-partial-{test_id}"
    stream_name = f"eggai.{channel_name}"

    transport = RedisTransport(group_monitor_interval_s=1.0)
    agent = Agent(f"partial-agent-{test_id}", transport=transport)
    channel = Channel(channel_name, transport=transport)

    first_msg = asyncio.Event()
    second_msg = asyncio.Event()

    @agent.subscribe(channel=channel)
    async def handler(message):
        if first_msg.is_set():
            second_msg.set()
        else:
            first_msg.set()

    await agent.start()

    # Publish a first message and wait for it to be consumed
    await channel.publish({"type": "test", "data": "before", "test_id": test_id})
    await asyncio.wait_for(first_msg.wait(), timeout=5.0)
    assert first_msg.is_set()

    # Resolve the actual group name used by the subscription (single handler,
    # no retry → exactly one tracked subscription).
    group_name = next(iter(transport._stream_subscriptions)).group

    # Delete ONLY the consumer group, leaving the stream (with its entries) intact
    await redis_client.xgroup_destroy(stream_name, group_name)

    # Verify stream exists but group is gone
    assert await redis_client.exists(stream_name)
    groups = await redis_client.xinfo_groups(stream_name)
    group_names = [
        g["name"] if isinstance(g["name"], str) else g["name"].decode() for g in groups
    ]
    assert group_name not in group_names, "Group should have been destroyed"

    # Publish via SDK while the group is missing — the message lands in the
    # stream but no consumer group exists to deliver it yet.
    await channel.publish(
        {"type": "test", "data": "after-group-loss", "test_id": test_id}
    )

    # Wait for the monitor to recreate the group with id="0" and FastStream
    # to recover (~4.5s recovery + monitor interval)
    try:
        await asyncio.wait_for(second_msg.wait(), timeout=15.0)
    except asyncio.TimeoutError:
        pass

    await agent.stop()
    await redis_client.delete(stream_name)
    await redis_client.aclose()

    # The key assertion: the message published while the group was missing
    # must have been delivered. With id="$" it would be permanently dropped.
    assert second_msg.is_set(), (
        "Message published during partial group loss was not redelivered. "
        "The group was likely recreated with id='$' instead of id='0'."
    )


# --- Consumer naming (load balancing) ---------------------------------------


@pytest.mark.asyncio
async def test_consumer_defaults_to_unique_per_process(monkeypatch):
    """The stream consumer name defaults to a per-process-unique value while the
    group stays = handler_id.

    This is the competing-consumers prerequisite: a fleet of workers running the
    same handler shares one group (so Redis load-balances the stream) but each
    owns a distinct consumer name (so PEL entries are not conflated).
    """
    import eggai.transport.redis as redis_mod

    captured = {}
    real_stream_sub = redis_mod.StreamSub

    def spy_stream_sub(channel, **kwargs):
        captured["group"] = kwargs.get("group")
        captured["consumer"] = kwargs.get("consumer")
        return real_stream_sub(channel, **kwargs)

    monkeypatch.setattr(redis_mod, "StreamSub", spy_stream_sub)

    transport = RedisTransport()

    async def handler(message):
        return message

    await transport.subscribe("orders", handler, handler_id="orders-handler-1")

    assert captured["group"] == "orders-handler-1"
    assert captured["consumer"] == f"orders-handler-1-{redis_mod._CONSUMER_INSTANCE}"
    # group is stable across workers; consumer carries the per-process suffix.
    assert captured["consumer"] != captured["group"]


@pytest.mark.asyncio
async def test_retry_subscriber_uses_unique_consumer(monkeypatch):
    """The auto-created retry-stream subscriber must also get a per-process-unique
    consumer name (group stays stable) — otherwise a worker fleet conflates the
    retry stream's PEL under one consumer name, undercutting load balancing for
    retried messages."""
    import eggai.transport.redis as redis_mod

    captured = []
    real_stream_sub = redis_mod.StreamSub

    def spy_stream_sub(channel, **kwargs):
        captured.append((channel, kwargs.get("group"), kwargs.get("consumer")))
        return real_stream_sub(channel, **kwargs)

    monkeypatch.setattr(redis_mod, "StreamSub", spy_stream_sub)

    transport = RedisTransport()

    async def handler(message):
        return message

    await transport.subscribe(
        "orders", handler, handler_id="orders-handler-1", retry_on_idle_ms=500
    )

    retry_handler_id = "orders-handler-1-retry"
    retry_subs = [c for c in captured if c[0] == "orders.orders-handler-1.retry"]
    assert retry_subs, f"no retry-stream subscriber registered; saw {captured}"
    _, group, consumer = retry_subs[0]
    assert group == retry_handler_id  # group stable across workers
    assert consumer == f"{retry_handler_id}-{redis_mod._CONSUMER_INSTANCE}"
    assert consumer != retry_handler_id  # not the shared/static name


@pytest.mark.asyncio
async def test_explicit_consumer_is_respected(monkeypatch):
    """An explicit consumer= is passed through unchanged (no per-process suffix)."""
    import eggai.transport.redis as redis_mod

    captured = {}
    real_stream_sub = redis_mod.StreamSub

    def spy_stream_sub(channel, **kwargs):
        captured.update(group=kwargs.get("group"), consumer=kwargs.get("consumer"))
        return real_stream_sub(channel, **kwargs)

    monkeypatch.setattr(redis_mod, "StreamSub", spy_stream_sub)

    transport = RedisTransport()

    async def handler(message):
        return message

    await transport.subscribe(
        "orders",
        handler,
        handler_id="orders-handler-1",
        group="shared-group",
        consumer="fixed-consumer",
    )

    assert captured["group"] == "shared-group"
    assert captured["consumer"] == "fixed-consumer"


# --- max_len / stream length capping ----------------------------------------


@pytest.mark.asyncio
async def test_publish_passes_maxlen_when_configured(monkeypatch):
    """publish() forwards maxlen to the broker only when max_len is configured."""
    transport = RedisTransport(max_len=1000)

    calls = []

    async def fake_publish(message, **kwargs):
        calls.append(kwargs)

    monkeypatch.setattr(transport.broker, "publish", fake_publish)

    await transport.publish("orders", {"x": 1})

    assert calls == [{"stream": "orders", "maxlen": 1000}]


@pytest.mark.asyncio
async def test_publish_omits_maxlen_by_default(monkeypatch):
    """With the default max_len=None, publish() must not pass maxlen (no silent
    trimming of the producer's stream)."""
    transport = RedisTransport()  # max_len defaults to None

    calls = []

    async def fake_publish(message, **kwargs):
        calls.append(kwargs)

    monkeypatch.setattr(transport.broker, "publish", fake_publish)

    await transport.publish("orders", {"x": 1})

    assert calls == [{"stream": "orders"}]
    assert "maxlen" not in calls[0]


@pytest.mark.asyncio
async def test_retry_max_len_propagates_to_reclaimer_configs():
    """retry_max_len caps the retry/DLQ streams; default is 10_000, overridable."""
    transport = RedisTransport()  # retry_max_len defaults to 10_000

    async def handler(message):
        return message

    await transport.subscribe(
        "orders", handler, handler_id="orders-handler-1", retry_on_idle_ms=500
    )

    assert transport._reclaimer_manager is not None
    configs = list(transport._reclaimer_manager._configs.values())
    assert configs, "expected reclaimer configs to be registered"
    assert all(config.max_len == 10_000 for config in configs)

    # Custom value flows through.
    transport2 = RedisTransport(retry_max_len=250)
    await transport2.subscribe(
        "orders", handler, handler_id="orders-handler-2", retry_on_idle_ms=500
    )
    configs2 = list(transport2._reclaimer_manager._configs.values())
    assert all(config.max_len == 250 for config in configs2)


@pytest.mark.asyncio
async def test_connection_kwargs_propagate_to_reclaimer():
    """Connection-resilience kwargs passed to the transport reach the reclaimer's
    own client, so it recovers from a dropped connection like the broker does."""
    transport = RedisTransport(
        socket_timeout=10.0,
        socket_keepalive=True,
        health_check_interval=30,
        retry_on_timeout=True,
        # A broker/FastStream-only kwarg that is not a connection kwarg and must NOT
        # reach the background clients.
        graceful_timeout=20.0,
    )

    # The broker's own connection dict is forwarded, so the resilience kwargs are
    # present (alongside host/port/db); the FastStream-only one is not.
    ck = transport._connection_kwargs
    assert ck["socket_timeout"] == 10.0
    assert ck["socket_keepalive"] is True
    assert ck["health_check_interval"] == 30
    assert ck["retry_on_timeout"] is True
    assert "graceful_timeout" not in ck

    async def handler(message):
        return message

    await transport.subscribe(
        "orders", handler, handler_id="orders-handler-1", retry_on_idle_ms=500
    )

    assert transport._reclaimer_manager is not None
    # The reclaimer gets the same connection dict the transport forwards.
    assert transport._reclaimer_manager._connection_kwargs is ck

    # So does the lease-renewal client.
    await transport.subscribe(
        "invoices",
        handler,
        handler_id="invoices-handler-1",
        retry_on_idle_ms=500,
        renew_lease=True,
    )
    assert transport._lease_manager is not None
    assert transport._lease_manager._connection_kwargs is ck


@pytest.mark.asyncio
async def test_reclaimer_start_applies_connection_kwargs(monkeypatch):
    """start() builds its client from the forwarded connection dict — credentials, db
    and resilience kwargs all reach it — while pinning decode_responses=False (callers
    cannot override the binary-passthrough flag)."""
    from eggai.transport import pending_reclaimer
    from eggai.transport.pending_reclaimer import PendingReclaimerManager

    captured: dict = {}

    class _FakeClient:
        async def aclose(self):
            pass

    def fake_pool(**kwargs):
        captured["kwargs"] = kwargs
        return object()

    monkeypatch.setattr(pending_reclaimer.aioredis, "ConnectionPool", fake_pool)
    monkeypatch.setattr(
        pending_reclaimer.aioredis.Redis,
        "from_pool",
        staticmethod(lambda pool: _FakeClient()),
    )

    provider = object()
    manager = PendingReclaimerManager(
        connection_kwargs={
            "host": "db.example",
            "port": 6380,
            "db": 3,
            "password": "s3cret",
            "credential_provider": provider,
            "socket_timeout": 10.0,
            # Even if a caller sneaks decode_responses in, it must stay False.
            "decode_responses": True,
        },
    )
    await manager.start()

    assert captured["kwargs"]["db"] == 3
    assert captured["kwargs"]["password"] == "s3cret"
    assert captured["kwargs"]["credential_provider"] is provider
    assert captured["kwargs"]["socket_timeout"] == 10.0
    assert captured["kwargs"]["decode_responses"] is False

    await manager.stop()


@pytest.mark.asyncio
async def test_monitor_applies_connection_kwargs(monkeypatch):
    """The group monitor's background client dials the same server as the broker — db,
    password and credential_provider all reach it — while pinning decode_responses=True
    (its string commands need decoding, and that flag must not be overridable)."""
    from eggai.transport import redis as redis_module

    provider = object()
    transport = RedisTransport(
        url="redis://localhost:6379/3",
        password="s3cret",
        credential_provider=provider,
        socket_timeout=10.0,
    )

    captured: dict = {}

    class _FakeClient:
        async def aclose(self):
            pass

    def fake_pool(**kwargs):
        captured["kwargs"] = kwargs
        return object()

    monkeypatch.setattr(redis_module.aioredis, "ConnectionPool", fake_pool)
    monkeypatch.setattr(
        redis_module.aioredis.Redis,
        "from_pool",
        staticmethod(lambda pool: _FakeClient()),
    )

    # _running stays False, so the monitor creates its client, skips the loop body,
    # and closes the client via the finally block — enough to capture the pool kwargs.
    await transport._monitor_stream_groups()

    assert captured["kwargs"]["db"] == 3
    assert captured["kwargs"]["password"] == "s3cret"
    assert captured["kwargs"]["credential_provider"] is provider
    assert captured["kwargs"]["socket_timeout"] == 10.0
    assert captured["kwargs"]["decode_responses"] is True


def test_prebuilt_broker_forwards_its_connection_settings():
    """With an explicit broker=, the background clients take their settings from the
    broker's own connection dict, so they dial its server/db/credentials rather than a
    default localhost. This is the case the old kwargs whitelist could not cover."""
    from faststream.redis import RedisBroker

    provider = object()
    broker = RedisBroker(
        "rediss://redis.example:10000/4",
        password="s3cret",
        credential_provider=provider,
    )
    transport = RedisTransport(broker=broker)

    ck = transport._connection_kwargs
    assert ck["host"] == "redis.example"
    assert ck["db"] == 4
    assert ck["password"] == "s3cret"
    assert ck["credential_provider"] is provider


@pytest.mark.asyncio
async def test_publish_maxlen_bounds_stream_length():
    """Integration: publishing well past max_len keeps the stream approximately
    bounded (XADD MAXLEN ~). Approximate trimming works on whole-node boundaries,
    so we publish far more than the cap and assert it stays within a generous
    multiple rather than an exact count."""
    redis_client = redis.Redis(host="localhost", port=6379, decode_responses=True)

    test_id = uuid.uuid4().hex[:8]
    channel_name = f"test-maxlen-{test_id}"
    stream_name = f"eggai.{channel_name}"

    max_len = 100
    transport = RedisTransport(max_len=max_len)
    channel = Channel(channel_name, transport=transport)

    # Publish 20x the cap so trimming definitely crosses node boundaries.
    for i in range(max_len * 20):
        await channel.publish({"type": "test", "n": i, "test_id": test_id})

    length = await redis_client.xlen(stream_name)

    # Approximate trimming never trims below the cap and only slightly above it;
    # without trimming the length would be 2000. Assert it is meaningfully bounded.
    await redis_client.delete(stream_name)
    await redis_client.aclose()
    await transport.disconnect()

    assert length < max_len * 5, (
        f"Stream length {length} not bounded by max_len~{max_len} "
        f"(expected well under {max_len * 5}, unbounded would be {max_len * 20})"
    )


# --- Filtering / typed subscriptions (FastStream 0.7 middleware removal) ------
#
# These prove that filter_by_message / data_type / filter_by_data work on the
# Redis transport without FastStream subscriber middlewares (removed in 0.7), and
# that data_type delivers the *typed model instance* to the handler — the same
# contract the InMemory transport and test_typed_subscribe.py already rely on.


class _Order(BaseModel):
    order_id: int
    status: str


class _OrderMessage(BaseMessage[_Order]):
    type: str = "_OrderMessage"


class _PaymentMessage(BaseMessage[_Order]):
    type: str = "_PaymentMessage"


@pytest.mark.asyncio
async def test_redis_filter_by_message_routes_dicts():
    """filter_by_message invokes the handler (with the dict) only for matches."""
    test_id = uuid.uuid4().hex[:8]
    transport = RedisTransport()
    agent = Agent(f"filter-agent-{test_id}", transport=transport)
    channel = Channel(f"test-filter-msg-{test_id}", transport=transport)

    seen = []
    got = asyncio.Event()

    @agent.subscribe(
        channel=channel,
        filter_by_message=lambda m: m.get("type") == "wanted",
    )
    async def handler(message):
        seen.append(message["type"])
        got.set()

    await agent.start()
    await channel.publish({"type": "unwanted", "v": 1})
    await channel.publish({"type": "wanted", "v": 2})

    await asyncio.wait_for(got.wait(), timeout=5.0)
    await asyncio.sleep(0.3)  # give the unwanted message a chance to (not) arrive
    await agent.stop()

    assert seen == ["wanted"], f"filter_by_message let through: {seen}"


@pytest.mark.asyncio
async def test_redis_data_type_delivers_typed_instance():
    """data_type passes the validated *typed model* (not a dict) to the handler,
    and skips messages whose type doesn't match."""
    test_id = uuid.uuid4().hex[:8]
    transport = RedisTransport()
    agent = Agent(f"typed-agent-{test_id}", transport=transport)
    channel = Channel(f"test-typed-{test_id}", transport=transport)

    received = []
    got = asyncio.Event()

    @agent.subscribe(channel=channel, data_type=_OrderMessage)
    async def handle_order(order: _OrderMessage):
        received.append(order)
        got.set()

    await agent.start()

    # Wrong type → skipped.
    await channel.publish(
        _PaymentMessage(source="t", data=_Order(order_id=1, status="x"))
    )
    # Right type → delivered as a typed instance.
    await channel.publish(
        _OrderMessage(source="t", data=_Order(order_id=42, status="new"))
    )

    await asyncio.wait_for(got.wait(), timeout=5.0)
    await asyncio.sleep(0.3)
    await agent.stop()

    assert len(received) == 1, f"expected 1 matching message, got {len(received)}"
    order = received[0]
    # The headline contract: a typed model instance, not a dict.
    assert isinstance(order, _OrderMessage), f"handler got {type(order)!r}, not typed"
    assert isinstance(order.data, _Order)
    assert order.data.order_id == 42
    assert order.data.status == "new"


@pytest.mark.asyncio
async def test_redis_filter_by_data_on_typed_message():
    """filter_by_data narrows typed messages by their validated content."""
    test_id = uuid.uuid4().hex[:8]
    transport = RedisTransport()
    agent = Agent(f"fbd-agent-{test_id}", transport=transport)
    channel = Channel(f"test-fbd-{test_id}", transport=transport)

    received = []
    got = asyncio.Event()

    @agent.subscribe(
        channel=channel,
        data_type=_OrderMessage,
        filter_by_data=lambda o: o.data.status == "shipped",
    )
    async def handle_shipped(order: _OrderMessage):
        received.append(order.data.order_id)
        got.set()

    await agent.start()
    await channel.publish(
        _OrderMessage(source="t", data=_Order(order_id=1, status="new"))
    )
    await channel.publish(
        _OrderMessage(source="t", data=_Order(order_id=2, status="shipped"))
    )

    await asyncio.wait_for(got.wait(), timeout=5.0)
    await asyncio.sleep(0.3)
    await agent.stop()

    assert received == [2], f"filter_by_data let through: {received}"


@pytest.mark.asyncio
async def test_redis_invalid_payload_is_skipped_not_retried():
    """A message of the right type but invalid payload is skipped silently
    (validation fails → no handler call, no error/retry)."""
    test_id = uuid.uuid4().hex[:8]
    transport = RedisTransport()
    agent = Agent(f"invalid-agent-{test_id}", transport=transport)
    channel = Channel(f"test-invalid-{test_id}", transport=transport)

    calls = []

    @agent.subscribe(channel=channel, data_type=_OrderMessage)
    async def handler(order: _OrderMessage):
        calls.append(order)

    await agent.start()
    # Correct type, but data is missing required fields → ValidationError → skip.
    await channel.publish({"type": "_OrderMessage", "source": "t", "data": {"bad": 1}})
    await asyncio.sleep(0.6)
    await agent.stop()

    assert calls == [], "invalid-payload message should not reach the handler"


# ---------------------------------------------------------------------------
# Retry backoff: escalate the reclaimer's idle threshold by retry count so
# repeatedly-failing messages are retried progressively less often.
# ---------------------------------------------------------------------------


async def _make_envelope(body: dict) -> bytes:
    """Build a FastStream BinaryMessageFormatV1 envelope around a JSON body.

    Used by the backoff tests to plant a stream entry with a known _retry_count.
    ``encode`` is sync in FastStream 0.6 and async from 0.7.
    """
    from faststream.redis.parser.binary import BinaryMessageFormatV1

    envelope = BinaryMessageFormatV1.encode(
        message=body, reply_to=None, headers=None, correlation_id="test-cid"
    )
    if inspect.isawaitable(envelope):
        envelope = await envelope
    return envelope


def _make_backoff_config(stream: str, retry_stream: str, **overrides):
    from eggai.transport.pending_reclaimer import ReclaimerConfig

    base = {
        "stream": stream,
        "group": "g",
        "consumer": "g-reclaimer",
        "retry_stream": retry_stream,
        "min_idle_ms": 1000,
        "interval_s": 60.0,
        **overrides,
    }
    return ReclaimerConfig(**base)


@pytest.mark.asyncio
async def test_effective_idle_ms_escalates_and_caps():
    """_effective_idle_ms grows geometrically with retry count and respects the cap."""
    from eggai.transport.pending_reclaimer import PendingReclaimerManager

    manager = PendingReclaimerManager()
    config = _make_backoff_config(
        "s", "s.retry", backoff_multiplier=2.0, backoff_max_ms=5000
    )

    assert manager._effective_idle_ms(config, 0) == 1000
    assert manager._effective_idle_ms(config, 1) == 2000
    assert manager._effective_idle_ms(config, 2) == 4000
    # 1000 * 2**3 = 8000, capped at 5000
    assert manager._effective_idle_ms(config, 3) == 5000
    assert manager._effective_idle_ms(config, 10) == 5000


@pytest.mark.asyncio
async def test_effective_idle_ms_huge_retry_count_does_not_overflow():
    """A retry_count large enough to overflow multiplier**retry_count must not raise.

    Capped: clamps to backoff_max_ms (the float overflow becomes +inf, then min()
    pins it to the cap). Uncapped: returns +inf so the entry just isn't due — but
    crucially the reclaimer cycle never dies on an OverflowError, which would
    otherwise starve every other message on the stream.
    """
    from eggai.transport.pending_reclaimer import PendingReclaimerManager

    manager = PendingReclaimerManager()

    # 2.0 ** 5000 overflows the max float (~1.8e308) several times over.
    capped = _make_backoff_config(
        "s", "s.retry", backoff_multiplier=2.0, backoff_max_ms=900_000
    )
    assert manager._effective_idle_ms(capped, 5000) == 900_000

    uncapped = _make_backoff_config("s", "s.retry", backoff_multiplier=2.0)
    assert manager._effective_idle_ms(uncapped, 5000) == float("inf")

    # Jitter must not turn +inf into a NaN or raise.
    jittered = _make_backoff_config(
        "s", "s.retry", backoff_multiplier=2.0, backoff_jitter=0.5
    )
    assert manager._effective_idle_ms(jittered, 5000) == float("inf")


@pytest.mark.asyncio
async def test_effective_idle_ms_constant_when_multiplier_one():
    """multiplier=1.0 reproduces the original constant cadence at every count."""
    from eggai.transport.pending_reclaimer import PendingReclaimerManager

    manager = PendingReclaimerManager()
    config = _make_backoff_config("s", "s.retry")  # multiplier defaults to 1.0
    for count in range(5):
        assert manager._effective_idle_ms(config, count) == 1000


@pytest.mark.asyncio
async def test_effective_idle_ms_jitter_spreads_upward_above_base():
    """Jitter spreads *upward* — [base, base*(1+jitter)] — never below the base floor.

    Downward jitter would be invisible: the reclaim scan and XCLAIM both floor at
    min_idle_ms, so a threshold below the base is never observable. Spreading upward
    keeps every reclaim at/after the visibility timeout while still decorrelating a
    cohort. This is the constant-cadence (multiplier=1.0) case — the one where the
    old downward jitter was a complete no-op.
    """
    from eggai.transport.pending_reclaimer import PendingReclaimerManager

    manager = PendingReclaimerManager()
    config = _make_backoff_config("s", "s.retry", backoff_jitter=0.5)  # multiplier 1.0
    samples = [manager._effective_idle_ms(config, 0) for _ in range(200)]
    # Upward only: never below the base floor (1000), never above base*(1+jitter).
    assert all(1000.0 <= s <= 1500.0 for s in samples), (
        f"jitter out of bounds: min={min(samples)}, max={max(samples)}"
    )
    # Genuinely observable past the base floor (the bug this guards against), and
    # actually spread rather than constant.
    assert max(samples) > 1000.0
    assert len(set(samples)) > 1


@pytest.mark.asyncio
async def test_effective_idle_ms_jitter_stays_under_cap():
    """Jitter is applied before the cap, so backoff_max_ms remains a hard ceiling."""
    from eggai.transport.pending_reclaimer import PendingReclaimerManager

    manager = PendingReclaimerManager()
    # base*mult^count = 1000*2**3 = 8000; jitter would push to 12000, but the cap
    # pins it at 5000 regardless.
    config = _make_backoff_config(
        "s", "s.retry", backoff_multiplier=2.0, backoff_max_ms=5000, backoff_jitter=0.5
    )
    samples = [manager._effective_idle_ms(config, 3) for _ in range(50)]
    assert all(s == 5000 for s in samples), f"cap breached: max={max(samples)}"


@pytest.mark.asyncio
async def test_backoff_validation():
    """retry_backoff_* knobs reject invalid values and require retry_on_idle_ms."""
    transport = RedisTransport()
    agent = Agent("backoff-val-agent", transport=transport)
    channel = Channel("test-backoff-val", transport=transport)

    with pytest.raises(ValueError, match="require retry_on_idle_ms"):

        @agent.subscribe(channel=channel, retry_backoff_multiplier=2.0)
        async def h_no_idle(message):
            pass

    with pytest.raises(ValueError, match="retry_backoff_multiplier must be >= 1.0"):

        @agent.subscribe(
            channel=channel, retry_on_idle_ms=500, retry_backoff_multiplier=0.5
        )
        async def h_low_mult(message):
            pass

    with pytest.raises(ValueError, match="retry_backoff_jitter must be between"):

        @agent.subscribe(
            channel=channel, retry_on_idle_ms=500, retry_backoff_jitter=1.5
        )
        async def h_bad_jitter(message):
            pass

    with pytest.raises(ValueError, match="retry_backoff_max_ms must be >="):

        @agent.subscribe(
            channel=channel, retry_on_idle_ms=500, retry_backoff_max_ms=100
        )
        async def h_low_cap(message):
            pass


@pytest.mark.asyncio
async def test_backoff_params_propagate_to_reclaimer_configs():
    """Backoff kwargs flow into every reclaimer config (main + retry streams)."""
    transport = RedisTransport()

    async def handler(message):
        return message

    await transport.subscribe(
        "orders",
        handler,
        handler_id="orders-backoff-1",
        retry_on_idle_ms=500,
        retry_backoff_multiplier=3.0,
        retry_backoff_max_ms=60_000,
        retry_backoff_jitter=0.2,
    )

    configs = list(transport._reclaimer_manager._configs.values())
    assert len(configs) == 2, "expected a main-stream and a retry-stream reclaimer"
    for config in configs:
        assert config.backoff_multiplier == 3.0
        assert config.backoff_max_ms == 60_000
        assert config.backoff_jitter == 0.2


async def _deliver_to_pel(client, stream, group, consumer, envelope):
    """XADD an envelope, create the group, and XREADGROUP it so it lands in the PEL.

    Returns the message id (bytes) of the delivered entry.
    """
    await client.xadd(stream, {b"__data__": envelope})
    await client.xgroup_create(name=stream, groupname=group, id="0", mkstream=True)
    delivered = await client.xreadgroup(
        groupname=group, consumername=consumer, streams={stream: ">"}, count=10
    )
    # delivered: [[stream, [(id, fields), ...]]]
    return delivered[0][1][0][0]


@pytest.mark.asyncio
async def test_backoff_skips_high_retry_count_message_not_yet_due():
    """A high-_retry_count entry whose escalated threshold hasn't elapsed is left
    in the PEL — not prematurely moved to the retry stream."""
    from eggai.transport.pending_reclaimer import PendingReclaimerManager

    test_id = uuid.uuid4().hex[:8]
    stream = f"eggai.backoff-skip-{test_id}"
    retry_stream = f"{stream}.retry"
    group = f"g-{test_id}"

    client = redis.Redis(host="localhost", port=6379, decode_responses=False)
    # _retry_count=3 with multiplier=10, base=100ms → threshold = 100 * 10**3 = 100s.
    envelope = await _make_envelope({"type": "t", "_retry_count": "3", "id": test_id})
    await _deliver_to_pel(client, stream, group, f"{group}-live", envelope)

    manager = PendingReclaimerManager()
    manager._redis_client = redis.Redis(
        host="localhost", port=6379, decode_responses=False
    )
    config = _make_backoff_config(
        stream, retry_stream, group=group, min_idle_ms=100, backoff_multiplier=10.0
    )

    # Idle is now ~0ms; wait past the BASE threshold (100ms) but nowhere near the
    # escalated 100s threshold for _retry_count=3.
    await asyncio.sleep(0.3)
    await manager._reclaim_once(config)

    # Message must still be pending on the original stream, retry stream empty.
    pending = await client.xpending(stream, group)
    assert pending["pending"] == 1, (
        "high-retry-count message should not be reclaimed yet"
    )
    # xlen returns 0 for a never-created stream, so this covers "retry stream empty".
    assert await client.xlen(retry_stream) == 0

    await manager._redis_client.aclose()
    await client.delete(stream, retry_stream)
    await client.aclose()


@pytest.mark.asyncio
async def test_backoff_reclaims_message_once_threshold_elapsed():
    """A low-_retry_count entry past its (small) threshold is reclaimed normally."""
    from eggai.transport.pending_reclaimer import PendingReclaimerManager

    test_id = uuid.uuid4().hex[:8]
    stream = f"eggai.backoff-due-{test_id}"
    retry_stream = f"{stream}.retry"
    group = f"g-{test_id}"

    client = redis.Redis(host="localhost", port=6379, decode_responses=False)
    # _retry_count=0 with multiplier=10, base=100ms → threshold = 100ms.
    envelope = await _make_envelope({"type": "t", "_retry_count": "0", "id": test_id})
    await _deliver_to_pel(client, stream, group, f"{group}-live", envelope)

    manager = PendingReclaimerManager()
    manager._redis_client = redis.Redis(
        host="localhost", port=6379, decode_responses=False
    )
    config = _make_backoff_config(
        stream, retry_stream, group=group, min_idle_ms=100, backoff_multiplier=10.0
    )

    await asyncio.sleep(0.3)  # idle ~300ms >= 100ms threshold for _retry_count=0
    await manager._reclaim_once(config)

    # Reclaimed: original PEL drained, message moved to the retry stream with
    # _retry_count bumped to 1.
    pending = await client.xpending(stream, group)
    assert pending["pending"] == 0, "due message should have been reclaimed"
    assert await client.xlen(retry_stream) == 1

    entries = await client.xrange(retry_stream)
    from faststream.redis.parser.binary import BinaryMessageFormatV1

    body_bytes, _ = BinaryMessageFormatV1.parse(entries[0][1][b"__data__"])
    assert int(json.loads(body_bytes)["_retry_count"]) == 1

    await manager._redis_client.aclose()
    await client.delete(stream, retry_stream)
    await client.aclose()


@pytest.mark.asyncio
async def test_reclaimer_claims_stale_entries_in_bounded_batches():
    """A large stale PEL is XCLAIMed ceil(N/k) times with <= k ids each, never in
    one call: one XCLAIM reply holds every claimed payload, so claiming a whole
    backlog at once would load all of it into memory. Every entry is still
    re-queued and acked."""
    from eggai.transport.pending_reclaimer import PendingReclaimerManager

    test_id = uuid.uuid4().hex[:8]
    stream = f"eggai.reclaim-batches-{test_id}"
    retry_stream = f"{stream}.retry"
    group = f"g-{test_id}"
    total, batch_size = 25, 10

    client = redis.Redis(host="localhost", port=6379, decode_responses=False)
    await client.xgroup_create(name=stream, groupname=group, id="0", mkstream=True)
    for i in range(total):
        envelope = await _make_envelope({"type": "t", "id": f"{test_id}-{i}"})
        await client.xadd(stream, {b"__data__": envelope})
    await client.xreadgroup(
        groupname=group,
        consumername=f"{group}-live",
        streams={stream: ">"},
        count=total,
    )

    manager = PendingReclaimerManager()
    manager._redis_client = redis.Redis(
        host="localhost", port=6379, decode_responses=False
    )
    claim_sizes: list[int] = []
    real_xclaim = manager._redis_client.xclaim

    async def counting_xclaim(*args, **kwargs):
        claim_sizes.append(len(kwargs["message_ids"]))
        return await real_xclaim(*args, **kwargs)

    manager._redis_client.xclaim = counting_xclaim
    config = _make_backoff_config(
        stream,
        retry_stream,
        group=group,
        consumer=f"{group}-reclaimer",
        min_idle_ms=100,
        claim_batch_size=batch_size,
    )

    try:
        await asyncio.sleep(0.3)  # every entry idle past min_idle_ms
        await manager._reclaim_once(config)

        assert claim_sizes == [10, 10, 5]
        pending = await client.xpending(stream, group)
        assert pending["pending"] == 0, "every stale entry should have been acked"
        entries = await client.xrange(retry_stream)
        from faststream.redis.parser.binary import BinaryMessageFormatV1

        ids = set()
        for _, fields in entries:
            body = json.loads(BinaryMessageFormatV1.parse(fields[b"__data__"])[0])
            assert body["_retry_count"] == "1"
            ids.add(body["id"])
        assert ids == {f"{test_id}-{i}" for i in range(total)}
    finally:
        await manager._redis_client.aclose()
        await client.delete(stream, retry_stream)
        await client.aclose()


def test_reclaimer_config_rejects_non_positive_claim_batch_size():
    with pytest.raises(ValueError, match="claim_batch_size"):
        _make_backoff_config("s", "s.retry", claim_batch_size=0)


@pytest.mark.asyncio
async def test_retry_reclaim_batch_size_propagates_and_validates():
    """retry_reclaim_batch_size reaches both reclaimers (default 10); non-int or < 1 is rejected."""
    transport = RedisTransport()

    async def handler(message):
        return message

    await transport.subscribe(
        "orders", handler, handler_id="orders-batch-default", retry_on_idle_ms=500
    )
    await transport.subscribe(
        "orders",
        handler,
        handler_id="orders-batch-3",
        retry_on_idle_ms=500,
        retry_reclaim_batch_size=3,
    )
    sizes = {
        config.group: config.claim_batch_size
        for config in transport._reclaimer_manager._configs.values()
    }
    assert len(sizes) == 4, "expected a main and a retry reclaimer per subscription"
    for group, size in sizes.items():
        assert size == (3 if "orders-batch-3" in group else 10), group

    with pytest.raises(ValueError, match="retry_reclaim_batch_size"):
        await transport.subscribe(
            "orders",
            handler,
            handler_id="orders-batch-0",
            retry_on_idle_ms=500,
            retry_reclaim_batch_size=0,
        )
    for bad in (2.5, True):
        with pytest.raises(ValueError, match="retry_reclaim_batch_size"):
            await transport.subscribe(
                "orders",
                handler,
                handler_id=f"orders-batch-{bad}",
                retry_on_idle_ms=500,
                retry_reclaim_batch_size=bad,
            )


@pytest.mark.asyncio
async def test_reclaimer_stop_completes_when_cancellation_is_swallowed(monkeypatch):
    """stop() must return even if the cancellation never reaches _run().

    redis-py >= 8 sends every command through asyncio.wait_for (socket_timeout
    now defaults to 5s); on CPython < 3.12 wait_for can swallow the
    CancelledError when the inner await completes concurrently, so the reclaim
    call returns normally and the loop must exit on its own.
    """
    from eggai.transport.pending_reclaimer import (
        PendingReclaimerManager,
        ReclaimerConfig,
    )

    manager = PendingReclaimerManager()
    manager.add(
        ReclaimerConfig(
            stream="eggai.swallow",
            group="g",
            consumer="g-reclaimer",
            retry_stream="eggai.swallow.g.retry",
            min_idle_ms=1,
            interval_s=0.01,
        )
    )
    entered = asyncio.Event()
    swallowed = False

    async def swallowing_reclaim(config):
        nonlocal swallowed
        entered.set()
        try:
            await asyncio.sleep(10)
        except asyncio.CancelledError:
            if swallowed:
                raise
            swallowed = True

    monkeypatch.setattr(manager, "_reclaim_once", swallowing_reclaim)

    await manager.start()
    await asyncio.wait_for(entered.wait(), timeout=2)

    stop_task = asyncio.create_task(manager.stop())
    await asyncio.wait({stop_task}, timeout=2)
    assert stop_task.done(), "stop() hung after the cancellation was swallowed"
    await stop_task


@pytest.mark.asyncio
async def test_last_id_with_group_is_rejected():
    transport = RedisTransport()

    async def handler(message):
        return message

    with pytest.raises(ValueError, match="group_start"):
        await transport.subscribe(
            "orders", handler, handler_id="orders-handler-1", last_id="0"
        )


@pytest.mark.asyncio
async def test_group_start_zero_delivers_backlog_and_new_entries():
    """A new consumer with group_start="0" receives the entries published before
    it existed and the ones published afterwards; a restart (group already
    exists) keeps delivering only new entries (issue #260)."""
    test_id = uuid.uuid4().hex[:8]
    channel_name = f"test-group-start-{test_id}"
    group = f"group-start-agent-{test_id}-handler-1"

    producer = RedisTransport()
    await producer.connect()
    channel = Channel(channel_name, transport=producer)
    await channel.publish({"type": "t", "data": {"n": 1}})
    await channel.publish({"type": "t", "data": {"n": 2}})

    async def run(expected, **sub_kwargs):
        received = []
        done = asyncio.Event()
        transport = RedisTransport()
        agent = Agent(f"group-start-agent-{test_id}", transport=transport)

        @agent.subscribe(
            channel=Channel(channel_name, transport=transport), **sub_kwargs
        )
        async def handler(message):
            received.append(message["data"]["n"])
            if len(received) == len(expected):
                done.set()

        await agent.start()
        await channel.publish({"type": "t", "data": {"n": expected[-1]}})
        await asyncio.wait_for(done.wait(), timeout=5.0)
        await agent.stop()
        assert received == expected

    await run([1, 2, 3], group=group, group_start="0")
    # Restart with the same, now existing, group: only new entries, no replay.
    await run([4], group=group, group_start="0")

    redis_client = redis.Redis(host="localhost", port=6379)
    await redis_client.delete(f"eggai.{channel_name}")
    await redis_client.aclose()
    await producer.disconnect()


@pytest.mark.asyncio
async def test_group_monitor_restarts_subscribers_faststream_stopped(caplog):
    """FastStream >= 0.7.6 stops a subscriber for good on NOGROUP. The monitor
    restarts subscribers connect() started, once their stop() has finished;
    running ones and ones still stopping are left alone, and a failed restart
    is logged and retried on the next pass."""
    from types import SimpleNamespace

    transport = RedisTransport()
    transport._running = True

    class FakeSubscriber:
        def __init__(self, running, tasks=(), fail=False):
            self.stream_sub = SimpleNamespace(name="s", group="g")
            self.running = running
            self.tasks = list(tasks)
            self.fail = fail
            self.starts = 0

        async def start(self):
            self.starts += 1
            if self.fail:
                raise ConnectionError("redis down")
            self.running = True

    pending = asyncio.get_running_loop().create_future()
    stopped = FakeSubscriber(running=False)
    stopping = FakeSubscriber(running=False, tasks=[pending])
    running = FakeSubscriber(running=True)
    failing = FakeSubscriber(running=False, fail=True)
    for sub in (stopped, stopping, running, failing):
        transport._started_subscribers[id(sub)] = sub

    caplog.set_level(logging.WARNING)
    await transport._restart_stopped_subscribers()

    assert (stopped.starts, stopping.starts, running.starts) == (1, 0, 0)
    assert stopped.running
    assert failing.starts == 1 and "Failed to restart the consumer" in caplog.text
    assert "Restarted the consumer for stream s group g" in caplog.text

    failing.fail = False
    pending.cancel()
    await transport._restart_stopped_subscribers()
    assert failing.starts == 2 and failing.running
    assert stopping.starts == 1 and stopped.starts == 1

    transport._running = False
    stopped.running = False
    await transport._restart_stopped_subscribers()
    assert stopped.starts == 1  # never restarted once disconnect() began


@pytest.mark.asyncio
async def test_connect_and_monitor_never_both_start_a_subscriber():
    """FastStream's start() awaits XGROUP CREATE before it sets running, so
    connect() (on a shared transport) and the monitor's restart could both
    start the same stopped subscriber, each adding a consume loop. Starts are
    serialised and re-check running."""
    from types import SimpleNamespace

    transport = RedisTransport()
    transport._running = True

    class SlowStart:
        def __init__(self):
            self.stream_sub = SimpleNamespace(name="s", group="g")
            self.running = False
            self.tasks = []
            self.starts = 0

        async def start(self):
            self.starts += 1
            await asyncio.sleep(0.05)  # XGROUP CREATE round trip
            self.running = True

    sub = SlowStart()
    transport._started_subscribers[id(sub)] = sub
    results = await asyncio.gather(
        transport._start_if_stopped(sub),  # connect()'s path
        transport._restart_stopped_subscribers(),
    )
    assert sub.starts == 1 and sub.running
    assert results[0] is True  # connect() won; the monitor saw it running
    assert await transport._start_if_stopped(sub) is False


@pytest.mark.asyncio
async def test_group_monitor_backs_off_a_subscriber_that_keeps_stopping(
    monkeypatch, caplog
):
    """FastStream also stops a subscriber for errors a restart can't fix (e.g.
    min_idle_time on Redis < 6.2), which then stops again right after every
    restart. Those restarts back off exponentially (capped) and are logged as
    errors; a subscriber that stays up for a monitor pass resets the backoff."""
    from types import SimpleNamespace

    import eggai.transport.redis as redis_mod

    now = 1000.0
    monkeypatch.setattr(redis_mod.time, "monotonic", lambda: now)
    transport = RedisTransport(group_monitor_interval_s=1.0)
    transport._running = True

    class StopsRightAway:
        def __init__(self):
            self.stream_sub = SimpleNamespace(name="s", group="g")
            self.running = False
            self.tasks = []
            self.starts = 0

        async def start(self):
            self.starts += 1
            self.running = True

    sub = StopsRightAway()
    transport._started_subscribers[id(sub)] = sub

    async def monitor_pass(after_s, stops_again=True):
        nonlocal now
        now += after_s
        if stops_again:
            sub.running = False  # the terminal error hit right after start()
        await transport._restart_stopped_subscribers()

    caplog.set_level(logging.WARNING)
    await transport._restart_stopped_subscribers()
    assert sub.starts == 1  # first restart: immediate, a warning
    assert "Restarted the consumer for stream s group g" in caplog.text

    await monitor_pass(1.0)
    assert sub.starts == 2  # stopped again: restarted, then backs off 2 s
    assert "stopped again by FastStream right after its restart (1 time" in (
        caplog.text
    )
    await monitor_pass(1.0)
    assert sub.starts == 2  # within the backoff
    await monitor_pass(1.0)
    assert sub.starts == 3  # 2 s later; next backoff 4 s
    for _ in range(3):
        await monitor_pass(1.0)
    assert sub.starts == 3
    await monitor_pass(1.0)
    assert sub.starts == 4

    # Capped: many failures in a row never wait longer than the cap.
    transport._restart_states[id(sub)].failures = 20
    await monitor_pass(1000.0)
    assert sub.starts == 5
    state = transport._restart_states[id(sub)]
    assert state.not_before - now == redis_mod._MAX_RESTART_BACKOFF_S

    # Stays up through a pass: the backoff is gone, the next stop restarts at once.
    await monitor_pass(redis_mod._MAX_RESTART_BACKOFF_S, stops_again=False)
    assert id(sub) not in transport._restart_states
    await monitor_pass(1.0)
    assert sub.starts == 6


@pytest.mark.asyncio
async def test_restarted_agent_keeps_its_consumer_group():
    """stop() + start() must reuse the handler's group: a second group would get
    its own copy of every message and run the handler twice."""
    test_id = uuid.uuid4().hex[:8]
    transport = RedisTransport()
    channel = Channel(f"test-restart-{test_id}", transport=transport)
    agent = Agent(f"restart-{test_id}", transport=transport)
    received = []

    @agent.subscribe(channel=channel)
    async def handler(message):
        received.append(message["n"])

    await agent.start()
    await channel.publish({"n": 1})
    await asyncio.sleep(0.5)
    await agent.stop()

    await agent.start()
    await channel.publish({"n": 2})
    await asyncio.sleep(0.5)

    client = redis.Redis(decode_responses=True)
    try:
        groups = [g["name"] for g in await client.xinfo_groups(channel.get_name())]
    finally:
        await client.aclose()
        await agent.stop()

    assert received == [1, 2]
    assert groups == [f"restart-{test_id}-handler-1"]
