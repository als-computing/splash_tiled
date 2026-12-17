"""Push detector frames to Tiled as they are written, one per Bluesky event.

``frame-uploader`` is its own process. It receives Bluesky documents over 0MQ,
records them in an on-disk queue, reads each frame from the local HDF5 file, and
sends it to Tiled over HTTP.
"""

from splash_tiled.frame_upload.callback import QueueCallback

__all__ = ["QueueCallback"]
