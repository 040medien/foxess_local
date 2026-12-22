"""Session-scoped logger startup data for a new FoxCloud connection."""

import asyncio

from . import protocol as p

# The trailing four header bytes in cloud replies vary between connections.
_STAGES = (
    (0x2A, 28, b"\x01\x01\x01\x00\x00"),
    (0x2C, 4, b""),
    (0x2B, 1, b"\x01"),
)


class RelayStartup:
    """Keep only login requests and bounded, ordered device announcements."""

    def __init__(self) -> None:
        self.requests: list[bytes] = []
        self.metadata: list[bytes] = []

    @property
    def ready(self) -> bool:
        return len(self.requests) == len(_STAGES)

    def observe(self, frame: p.Frame) -> None:
        if not self.ready:
            kind, length, _ = _STAGES[len(self.requests)]
            if (
                frame.start == b"~~"
                and frame.device[0] == kind
                and frame.payload_len == length
                and (self.requests or p.startup_registration_serial(frame))
            ):
                self.requests.append(frame.raw)
        elif len(self.metadata) < 8 and (
            p.is_module_info(frame)
            or p.is_product_info(frame)
            or p.is_mesh_root_frame(frame)
            or p.is_mesh_follower_frame(frame)
        ):
            self.metadata.append(frame.raw)

    async def replay(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        """Consume exactly three replies, leaving any coalesced commands unread."""
        for request, (kind, _, payload) in zip(self.requests, _STAGES, strict=True):
            writer.write(request)
            await writer.drain()
            reply = p.parse_frame(await reader.readexactly(13 + len(payload)))
            if not (
                reply.valid_crc
                and reply.start == b"~~"
                and reply.end == b"\xe7\xe7"
                and reply.device[0] == kind | 0x80
                and reply.payload == payload
            ):
                raise ValueError("unexpected FoxCloud startup acknowledgement")
        writer.writelines(self.metadata)
