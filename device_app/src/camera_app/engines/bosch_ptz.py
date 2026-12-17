from .bosch_base import BoschCameraBase
from .onvif_ptz import OnvifPTZMixin


class BoschPTZCamera(OnvifPTZMixin, BoschCameraBase):
    # The motors have stopped, but the on-camera JPEG snapshot endpoint caches stale
    # frames for 2-4s after settle (measured: transition between 2s and 4s across all
    # presets on AUTODOME 5100i) — without this the snapshot reflects the previous
    # preset.
    PRESET_SETTLE_SECS = 5.0

    def __init__(self, *args, **kwargs):
        self.last_position = None
        super().__init__(*args, **kwargs)
