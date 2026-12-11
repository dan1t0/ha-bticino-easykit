# Compared with the add-on

What the add-on v1.1.1 did, and what this integration does instead. The add-on
is the reference for the behaviour; the differences are deliberate and each
has a reason.

## The installation

| | Add-on | Integration |
| --- | --- | --- |
| Runs on | Home Assistant OS, Supervised | Any installation type, including Container and Core |
| Needs | Supervisor, Ingress, the MQTT service of the Supervisor, Mosquitto, an ffmpeg container, Node.js | Nothing but Home Assistant 2026.12.0 |
| The button in the README | "Add app repository" — refuses anything that is not Home Assistant OS | The Marketplace / HACS, or copy a folder |
| After the install | Configure the add-on, log in from its page | The usual dialog of an integration |

## What the door entry system does

| Behaviour | Add-on | Integration |
| --- | --- | --- |
| Ring | MQTT topic → `binary_sensor` + `event` | Native `event` (`ring`, `missed_call`, `answered_elsewhere`) and `binary_sensor` |
| "Answered elsewhere" and the 25-second rule | Same | Same |
| Missed call | Same | Same |
| Call in progress (somebody on the monitor) | MQTT | Native `binary_sensor` |
| Video | MJPEG server on a local port, through a loopback RTSP server and ffmpeg | MJPEG from the camera entity, decoded in process |
| Video while ringing | Yes (experimental) | Yes (experimental), with a switch |
| Snapshot at a ring, green/uniform frames thrown away | Yes | Same, and a button to take one at any time |
| History of the last 10 calls with photos | MQTT + its own web page | Native entities: the sensor, a select, buttons for the unseen count and clearing |
| Opening a lock | MQTT buttons, always enabled | Native buttons, **disabled until the user enables them** |
| Report of an opening | MQTT topic | The event `bticino_easykit_lock_opened`, with the lock and the button |
| Connection lost | No signal | A `binary_sensor` and, after ten minutes, a repair |
| Login expired | Restart the add-on and log in again | A repair with a button, both ways of logging in, everything kept |
| Certificates renewed | Only when the add-on restarts | A month before they end, by itself |

## Security

| | Add-on | Integration |
| --- | --- | --- |
| TLS to the SIP service | Verification disabled | On, against the pinned Legrand root |
| Photos of visitors | In `www`, served without a login | Private storage, served to signed-in users only |
| The local login page | Up while the add-on runs, no gate | Up to ten minutes, closed to other clients |
| Secrets in logs | Possible in debug paths | Never; the diagnostics are checked by a test |
| Opening | Any MQTT client on the network could send the topic | Only the locks of this system, never the same command twice in three seconds |

See [SECURITY.md](../SECURITY.md) for the details.

## Not carried over

- The **two-way audio**: neither the add-on nor this integration has it.
- The **card examples of the add-on** (its own HTML): replaced by native
  examples in [`examples/`](../examples/).
- The **RTSP server**: the add-on needed it for the RTSP camera it created
  through the Supervisor; the integration does not create such a camera.
- The **web page of the history**: the entities and the examples cover it.

## Known from the add-on and kept in mind

- The video of a real panel ends each call after about 30 seconds: the
  integration re-dials like the library does.
- A panel answers "busy" while somebody talks on the indoor monitor: the viewer
  waits, and a snapshot is never forced on a busy panel.
- The first frames of the video can be green (no keyframe yet): the frame
  validation of 1.1.1 is kept.
