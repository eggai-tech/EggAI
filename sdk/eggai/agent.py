import asyncio
import logging
from collections import defaultdict
from collections.abc import Callable
from typing import Any, TypeVar

from .channel import Channel, resolve_dlq_channel
from .hooks import eggai_register_stop
from .transport import get_default_transport
from .transport.base import Transport
from .transport.lease import LEASE_OPTION_KEYS, resolve_lease_options

HANDLERS_IDS: defaultdict[str, int] = defaultdict(int)

PLUGIN_LIST = ["a2a"]


T = TypeVar("T")
logger = logging.getLogger(__name__)


class Agent:
    """
    A message-based agent for subscribing to events and handling messages
    with user-defined functions.
    """

    def __init__(self, name: str, transport: Transport | None = None, **kwargs):
        """
        Initializes the Agent instance.

        Args:
            name (str): The name of the agent (used as an identifier).
            transport (Optional[Transport]): A concrete transport instance (e.g., KafkaTransport, InMemoryTransport).
                If None, defaults to InMemoryTransport.
            **kwargs: Plugin-specific configuration (e.g., a2a_config for A2A plugin).
        """
        self._name = name
        self._transport = transport
        self._subscriptions: list[
            tuple[str, Callable[[dict[str, Any]], asyncio.Future], dict]
        ] = []
        # How many of _subscriptions the transport already has, see start().
        self._registered_count = 0
        self._started = False
        self._stop_registered = False

        # Initialize plugins system
        self.plugins: dict[Any, dict[str, Any]] = {}

        # Initialize plugins generically
        for plugin_name in PLUGIN_LIST:
            plugin_kwargs = {}
            for key, value in kwargs.items():
                if key.startswith(plugin_name):
                    plugin_kwargs[key] = value

            if plugin_kwargs:
                self.plugins[plugin_name] = {}
                self.plugins[plugin_name].update(plugin_kwargs)

                if plugin_name == "a2a":
                    from .adapters.a2a.plugin import A2APlugin

                    plugin_instance = A2APlugin()
                    plugin_instance.init(self, name, transport, **kwargs)
                    self.plugins[plugin_name]["_instance"] = plugin_instance

    def _get_transport(self):
        if self._transport is None:
            self._transport = get_default_transport()
        return self._transport

    def subscribe(self, channel: Channel | None = None, **subscribe_kwargs):
        """
        Decorator for adding a subscription.

        Args:
            channel (Optional[Channel]): The channel to subscribe to. If None, defaults to "<namespace>.channel".
            **kwargs: Additional keyword arguments for the subscription and plugins.

        Returns:
            Callable: A decorator that registers the given handler for the subscription.
        """

        def decorator(handler: Callable[[dict[str, Any]], "asyncio.Future"]):
            # Work on a copy: the decorator object may be applied to several
            # handlers, and the resolution/popping below must not leak from one
            # application into the next (e.g. re-namespacing an already-resolved
            # dlq_channel into "<ns>.<ns>.dlq").
            kwargs = dict(subscribe_kwargs)
            channel_name = (channel or Channel()).get_name()
            if "min_idle_time" in kwargs and "retry_on_idle_ms" in kwargs:
                raise ValueError(
                    "min_idle_time and retry_on_idle_ms are mutually exclusive. "
                    "Use retry_on_idle_ms for SDK-managed retry streams, or "
                    "min_idle_time for FastStream's built-in XAUTOCLAIM."
                )
            if "max_retries" in kwargs:
                max_retries = kwargs["max_retries"]
                if max_retries is not None and "retry_on_idle_ms" not in kwargs:
                    raise ValueError(
                        "max_retries requires retry_on_idle_ms to be set. "
                        "Set retry_on_idle_ms to enable SDK-managed retries with a DLQ."
                    )
                if max_retries is not None and max_retries < 1:
                    raise ValueError("max_retries must be >= 1")
            _backoff_keys = (
                "retry_backoff_multiplier",
                "retry_backoff_max_ms",
                "retry_backoff_jitter",
            )
            if any(k in kwargs for k in _backoff_keys):
                if "retry_on_idle_ms" not in kwargs:
                    raise ValueError(
                        "retry_backoff_multiplier / retry_backoff_max_ms / "
                        "retry_backoff_jitter require retry_on_idle_ms to be set."
                    )
                if kwargs.get("retry_backoff_multiplier", 1.0) < 1.0:
                    raise ValueError(
                        "retry_backoff_multiplier must be >= 1.0 (1.0 = constant "
                        "cadence; values <1 would retry faster the more a message fails)."
                    )
                if not 0.0 <= kwargs.get("retry_backoff_jitter", 0.0) <= 1.0:
                    raise ValueError("retry_backoff_jitter must be between 0.0 and 1.0")
                _cap = kwargs.get("retry_backoff_max_ms")
                if _cap is not None and _cap < kwargs["retry_on_idle_ms"]:
                    raise ValueError(
                        "retry_backoff_max_ms must be >= retry_on_idle_ms (the base "
                        "idle threshold); a cap below the base would disable backoff "
                        "entirely."
                    )
            # renew_lease / max_processing_ms: same checks as the transport,
            # but at decoration time. Validation only: kwargs is read, not
            # changed, and the transport resolves the options again.
            if any(k in kwargs for k in LEASE_OPTION_KEYS):
                resolve_lease_options(
                    kwargs,
                    kwargs.get("retry_on_idle_ms"),
                    no_ack=kwargs.get("no_ack", False),
                )
            # Plugins see the kwargs as the caller wrote them (before the DLQ
            # key below is resolved to its namespaced form).
            original_kwargs = kwargs.copy()

            # Shared DLQ: resolve Channel / topic name to a full key here (the
            # transport only knows keys) and fail at decoration time, like the
            # other retry knobs, so a typo can't silently no-op.
            if kwargs.get("dlq_channel") is not None:
                if "retry_on_idle_ms" not in kwargs:
                    raise ValueError(
                        "dlq_channel requires retry_on_idle_ms to be set. "
                        "Set retry_on_idle_ms to enable SDK-managed retries with a DLQ."
                    )
                if "max_retries" in kwargs and kwargs["max_retries"] is None:
                    raise ValueError(
                        "dlq_channel requires max_retries: max_retries=None disables "
                        "the DLQ entirely, so there is nothing to route to the shared "
                        "channel."
                    )
                dlq_key = resolve_dlq_channel(kwargs["dlq_channel"])
                if dlq_key is None:  # unreachable: input checked non-None above
                    raise ValueError("dlq_channel could not be resolved to a key")
                if dlq_key == channel_name:
                    raise ValueError(
                        f"dlq_channel {dlq_key!r} is the channel this handler "
                        "subscribes to; dead-lettering into its own input would loop."
                    )
                if dlq_key.endswith(".retry"):
                    raise ValueError(
                        f"dlq_channel {dlq_key!r} names an SDK-managed retry stream "
                        "('.retry' suffix); dead-lettering into a retry stream would "
                        "feed a handler's retry loop. Pick a different name."
                    )
                kwargs["dlq_channel"] = dlq_key

            # Extract plugin-specific kwargs dynamically and clean them from kwargs
            plugin_found_keys = set()
            for plugin_name in PLUGIN_LIST:
                for key in list(kwargs.keys()):
                    if key.startswith(plugin_name):
                        kwargs.pop(key)
                        plugin_found_keys.add(plugin_name)

            # Call plugin subscribe methods if they have relevant kwargs. Validate
            # before registering the subscription so a misconfiguration doesn't leave
            # a half-registered handler in self._subscriptions.
            for plugin_found_key in plugin_found_keys:
                plugin = self.plugins.get(plugin_found_key)
                if plugin is None or "_instance" not in plugin:
                    # Plugin-prefixed kwargs were passed to subscribe(), but the
                    # plugin is only instantiated when matching kwargs are passed to
                    # Agent(...). Without that, self.plugins has no entry and the
                    # access below would raise an opaque KeyError.
                    raise ValueError(
                        f"Subscription passed {plugin_found_key!r}-prefixed kwargs, "
                        f"but the {plugin_found_key!r} plugin is not initialized on "
                        f"this agent. Pass {plugin_found_key!r} configuration to the "
                        "Agent(...) constructor to enable it."
                    )
                plugin["_instance"].subscribe(channel_name, handler, **original_kwargs)

            self._subscriptions.append((channel_name, handler, kwargs))

            return handler

        return decorator

    async def start(self):
        """
        Starts the agent by connecting the transport and subscribing to all registered channels.

        If no transport is provided, a default transport is used. Also registers a stop hook if not already registered.
        """
        if self._started:
            return

        # A transport keeps its subscriptions across disconnect(), and after a
        # connect() that failed. Registering them again on the next start() would
        # give every handler a second consumer group and run it twice per message.
        for channel, handler, kwargs in self._subscriptions[self._registered_count :]:
            handler_name = self._name + "-" + handler.__name__
            HANDLERS_IDS[handler_name] += 1
            kwargs["handler_id"] = f"{handler_name}-{HANDLERS_IDS[handler_name]}"
            await self._get_transport().subscribe(channel, handler, **kwargs)
            self._registered_count += 1

        await self._get_transport().connect()
        self._started = True

        if not self._stop_registered:
            await eggai_register_stop(self.stop)
            self._stop_registered = True

    async def stop(self):
        """
        Stops the agent by disconnecting the transport.
        """
        if self._started:
            await self._get_transport().disconnect()
            self._started = False

    async def to_a2a(self, host: str = "0.0.0.0", port: int = 8080):
        await self.plugins["a2a"]["_instance"].start_server(host, port)
