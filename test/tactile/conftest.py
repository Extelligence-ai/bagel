"""Tactile test isolation.

``bagel_mcp.message.mcap.DECODER_FACTORIES`` are process-wide and cache decoders by
MCAP schema id, which is only unique within a file (pre-existing; see the tactile PR).
The pipeline's cadence step decodes the synthetic fixture through them, so reset them
after each tactile test: a later test reading another MCAP must not get our decoders.
"""

from collections.abc import Iterator

import pytest
from mcap_protobuf.decoder import DecoderFactory as ProtobufDecoderFactory
from mcap_ros1.decoder import DecoderFactory as Ros1DecoderFactory
from mcap_ros2.decoder import DecoderFactory as Ros2DecoderFactory

from bagel_mcp.message import mcap as mcap_messages


@pytest.fixture(autouse=True)
def fresh_mcap_decoders() -> Iterator[None]:
    """Give each tactile test, and whatever runs after it, empty decoder caches."""
    yield
    mcap_messages.DECODER_FACTORIES[:] = [
        Ros1DecoderFactory(),
        Ros2DecoderFactory(),
        ProtobufDecoderFactory(),
    ]
