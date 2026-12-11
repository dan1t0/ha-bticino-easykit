# Examples

Ready-made pieces for the entities of the integration. They are written for a
door entry system named **Home** in the BTicino app, with a lock called "Gate"
and one called "Door": replace `home` in the entity ids with the name of
yours. A test in the repository checks that every entity named here is one the
integration really creates, and that Home Assistant accepts every automation.

| File | What it does |
| --- | --- |
| [`dashboard-intercom.yaml`](dashboard-intercom.yaml) | A dashboard view: live video, status, the photo and list of the last calls, buttons to open the gate or the door that ask "Open ... now?" first |
| [`automation-ring-notification.yaml`](automation-ring-notification.yaml) | Ring: sends the photo of who is at the door to the phone, with a button to open the gate |
| [`automation-missed-call.yaml`](automation-missed-call.yaml) | Missed call: a note in Home Assistant with the photo, gone when the calls are marked as seen |
| [`automation-light-at-night.yaml`](automation-light-at-night.yaml) | Outside light for five minutes when somebody rings or a gate opens after sunset |
| [`automation-tablet-popup.yaml`](automation-tablet-popup.yaml) | Popup with the live video on a wall tablet when somebody rings (needs [Browser Mod](https://github.com/thomasloven/hass-browser_mod), a separate custom integration from the Marketplace) |
| [`automation-lock-opened.yaml`](automation-lock-opened.yaml) | A record in the logbook and a notification each time a gate or door is opened from Home Assistant |
| [`automation-connection-lost.yaml`](automation-connection-lost.yaml) | A note when the connection to the BTicino service is lost for ten minutes |

## How to add them

- **Dashboard:** edit a dashboard, add a view, open the three dots menu and
  choose *Raw configuration editor*, paste the file.
- **Automations:** Settings > Automations & scenes, create an automation, open
  the three dots menu, choose *Edit in YAML*, paste one automation. A file that
  has two (separated by `---`) gives two automations.

## About opening a door from an automation

The lock buttons are disabled when the integration is set up. Enable the ones
you want in Settings > Devices & services > BTicino EASYKIT > *1 disabled
entity*. What protects the opening then:

- Home Assistant has no "ask before running" on an entity. The examples ask
  with `confirmation`, a dashboard option: it covers that button on the
  dashboard, and nothing else.
- The integration itself opens only the locks it found when it was set up, and
  never sends the same open command twice within three seconds.
- A notification button, a script or an automation that presses the button
  opens without asking. The "Open the gate" button of
  `automation-ring-notification.yaml` does exactly that: look at the photo
  before you tap it.
- Every opening that the gateway accepted fires the event
  `bticino_easykit_lock_opened`, so `automation-lock-opened.yaml` keeps a
  record.
