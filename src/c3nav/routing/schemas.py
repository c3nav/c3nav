from typing import Annotated, Union, Optional, Any
from uuid import UUID

from annotated_types import Lt
from pydantic import Field as APIField
from pydantic import NegativeInt, PositiveInt
from pydantic.functional_validators import BeforeValidator
from pydantic.types import NonNegativeInt, NonNegativeFloat
from pydantic_extra_types.mac_address import MacAddress

from c3nav.api.schema import BaseSchema
from c3nav.api.utils import NonEmptyStr


class WifiPeerInformationElement(BaseSchema):
    id: PositiveInt
    id_ext: PositiveInt
    data: Annotated[list[Annotated[NonNegativeInt, Lt(2**8)]], APIField(description="list of bytes")]


class LocateWifiPeerSchema(BaseSchema):
    bssid: MacAddress = APIField(
        title="BSSID",
        description="BSSID of the peer",
        example="c3:42:13:37:ac:ab",
    )
    ssid: str = APIField(
        title="SSID",
        description="(E)SSID of the peer",
        example="c3nav-locate",
    )
    rssi: NegativeInt = APIField(
        title="RSSI",
        description="RSSI in dBm",
        example=-42,
    )
    frequency: Union[
        PositiveInt,
        Annotated[None, APIField(title="null", description="frequency not given")]
    ] = APIField(
        default=None,
        title="frequency",
        description="frequency in KHz",
        example=2472,
    )
    supports80211mc: Union[
        bool,
        Annotated[None, APIField(title="null", description="802.11mc support was not determined")]
    ] = APIField(
        default=None,
        title="supports80211mc",
        description="access point supports 802.11mc",
        example=True
    )
    distance: Union[
        float,
        Annotated[None, APIField(title="null", description="distance was not measured")]
    ] = APIField(
        default=None,
        title="distance",
        description="measured distance in meters",
        example=8.32
    )
    distance_sd: Union[
        float,
        Annotated[None, APIField(title="null", description="distance standard deviation not available")]
    ] = APIField(
        default=None,
        title="distance standard deviation",
        description="standard deviation of measurements in meters",
        example=1.23
    )
    ap_name: Union[
        NonEmptyStr,
        Annotated[None, APIField(title="null", description="AP name not available")]
    ] = APIField(
        default=None,
        title="AP name",
        description="as broadcasted, for example, by aruba APs",
        example="AP042"
    )
    info_elems: list[WifiPeerInformationElement] = APIField(
        default=[],
        title="information elements / vendor data",
        description="if available",
    )
    scan_timestamp: int | float | None = APIField(
        default=None,
        title="timestamp of this scan measurement",
        description="unix timestamp of when the non-ranging data was measured, in seconds. redundant if using moved_since.",
    )
    ranging_timestamp: int | float | None = APIField(
        default=None,
        title="timestamp of this measurement",
        description="unix timestamp of when the ranging data was measured, in seconds. redundant if using moved_since.",
    )
    moved_since: int | float | None = APIField(
        default=None,
        title="meters moved since measurement",
        description="how many meters you expect the device to have moved at most since this measurement. "
                    "specifying this vaule allows more precise positioning  for example: [number of seconds since "
                    "the measurement was taken] × 1.5. (for a maximum movement speed of 5.4km/h). "
                    "If available to you, you can use accelerometer data to estimate this more precisely or "
                    "determine whether movement occured at all.",
    )
    ranging_bandwidth: Union[
        int,
        Annotated[None, APIField(title="null", description="bandwidth not supplied")]
    ] = APIField(
        default=None,
        title="measurement bandwidth",
        description="as specified by https://developer.android.com/reference/kotlin/android/net/wifi/rtt/RangingResult",
        example=0
    )
    ranging_attempts: Union[
        int,
        Annotated[None, APIField(title="null", description="not supplied")]
    ] = APIField(
        default=None,
        title="number of ranging attempts",
        description="as specified by https://developer.android.com/reference/kotlin/android/net/wifi/rtt/RangingResult",
        example=10
    )
    ranging_successes: Union[
        int,
        Annotated[None, APIField(title="null", description="not supplied")]
    ] = APIField(
        default=None,
        title="number of successful ranging attempts",
        example=9
    )


class RangePeerSchema(BaseSchema):
    bssid: Union[MacAddress, str] = APIField(
        title="BSSID",
        description="BSSID of the peer",
        example="c3:42:13:37:ac:ab",
    )
    frequencies: list[PositiveInt] = APIField(
        default=[],
        title="frequencies",
        description="possible frequencies in KHz – sorted by likeliness descending",
        example=[2472, 5580],
    )


def negative_one_is_none(value: Any):
    return None if value == -1 else value


class LocateIBeaconPeerSchema(BaseSchema):
    uuid: UUID = APIField(
        title="UUID",
        description="UUID of the iBeacon",
        example="a142621a-2f42-09b3-245b-e1ac6356e9b0",
    )
    major: Annotated[NonNegativeInt, Lt(2 ** 16)] = APIField(
        title="major value of the iBeacon",
    )
    minor: Annotated[NonNegativeInt, Lt(2 ** 16)] = APIField(
        title="minor value of the iBeacon",
    )
    distance: Annotated[Optional[NonNegativeFloat], BeforeValidator(negative_one_is_none)] = APIField(
        default=None,
        title="determined iBeacon distance in meters",
    )
    last_seen_ago: Optional[NonNegativeInt ]= APIField(
        default=None,
        deprecated=True,
        title="how many milliseconds ago this beacon was last seen"
    )
    moved_since: int | float | None = APIField(
        default=None,
        title="meters moved since measurement",
        description="how many meters you expect the device to have moved at most since this measurement. "
                    "specifying this vaule allows more precise positioning  for example: [number of seconds since "
                    "the measurement was taken] × 1.5. (for a maximum movement speed of 5.4km/h). "
                    "If available to you, you can use accelerometer data to estimate this more precisely or "
                    "determine whether movement occured at all.",
    )


class BeaconMeasurementDataSchema(BaseSchema):
    wifi: list[list[LocateWifiPeerSchema]] = []
    ibeacon: list[list[LocateIBeaconPeerSchema]] = []

    def __bool__(self):
        return bool(self.wifi or self.ibeacon)