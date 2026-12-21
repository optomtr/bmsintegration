# BMS Integration

Custom Home Assistant integration branded for BMS Smart Home, focused on stable local Tuya device control.

## Attribution and license

This project is a fork of [LocalTuya](https://github.com/xZetsubou/hass-localtuya)
by xZetsubou, itself derived from
[rospogrigio/localtuya](https://github.com/rospogrigio/localtuya) and the
original [pytuya](https://github.com/clach04/python-tuya) work. The bundled
protocol layer under `custom_components/bms_integration/core/pytuya/` also
carries work from [TinyTuya](https://github.com/jasonacox/tinytuya), and the
device preset tables under `core/ha_entities/` originate from the official
Home Assistant Tuya integration.

Like its upstream, this integration is distributed under the **GPL-3.0**
license (see `LICENSE`). Any redistribution must keep this attribution and
the license text.

## Features

- Local Tuya control for Wi-Fi devices and Tuya hub sub-devices.
- BMS Smart Home branding and Home Assistant integration metadata.
- Anti-flap availability handling for short Wi-Fi or hub reconnects.
- Availability diagnostics are written to `/config/bms_integration_availability.jsonl`.
- Local reconnect backoff to reduce noisy unavailable/available history entries.
- A connected Tuya gateway is actively checked every 30 seconds and reconnects automatically if it stops answering.
- Gate/garage cover support with a separate open/closed sensor DP.
- On-demand DP refresh service for supported Tuya devices.
- Cloud-assisted setup support.

## What changed

- The whole Home Assistant options menu now lives in the panel. A single entity
  is edited straight from the device card - before, fixing one sensor's decimal
  point meant stepping through the forms of every entity of that device. Pick
  the reading that is right («1,1 / 11 / 110 °C») and the multiplier sets
  itself, on the running sensor, without reconnecting the house. Also there:
  adding and removing entities, device address / key / protocol (a hub's new
  address follows to its children), adding devices with the wizard's own steps,
  the Tuya account and the cloud lock. Forms come from the same schemas as the
  wizard; keys never reach the browser from the edit forms.
- The wizard refuses an empty Tuya account in words instead of an error 500, and
  a device that does not answer is reported as such, not as an unknown error.
- `DeviceInfo` is built from fields, not assigned by key: core 2026.12
  deprecates that and 2027.12 removes it.
- An honest device status in the panel. "Online" used to mean only that the
  hub's socket is open, so it was shown for a lamp the hub itself lists as
  offline and for an air conditioner that accepts commands and does nothing
  (nine VRF units on site, all "online"). Two states are new: «Шлюз не видит» -
  the hub is up and reported the device offline three polls in a row - and
  «Не слушается» - two on/off commands in a row were accepted but neither
  reported back nor confirmed when asked. Every state carries its reason in
  words; a child of a dead hub names the hub instead of an empty cell. A device
  that reports its new state costs no extra request. Gates, locks and buttons
  are not judged: their datapoint is a pulse that falls back by itself.
- House accidents are rehearsed end to end (`tests/test_house_accidents.py`,
  protocols 3.4 and 3.5, a real socket against the simulator): a power cut with
  Home Assistant up before the hub, a hub that forgot its children, a re-paired
  hub with new keys, a new address, one device unplugged, a device that ignores
  commands. In each the house must come back without hands.
- A re-paired hub gets its new keys by itself. Re-pairing a hub in Smart Life
  changes the local_key of the hub and of everything behind it. A 3.4 hub
  shown the old key accepts the TCP connection and resets it on the handshake;
  that reset cancelled the connect attempt before the code that asks the cloud
  for a key was ever reached, so the integration went round in silence - no
  log line, every device unavailable, until someone pressed «Обновить ключи»
  (seen on site: three hubs, 79 keys). Two handshake rejections in a row with
  no successful exchange between them now make the integration compare the
  keys of the whole entry with the cloud and replace the changed ones in one
  write. If the cloud returns the same keys the question is asked less and
  less often (15 min, 1 h, 6 h, then daily). An entry without a cloud account,
  or in isolated mode, is told why in the log and never calls the cloud.
- Cloud: a token the cloud rejects before its expiry («1010 token invalid») is
  dropped at once, and the next request logs in again. It used to be trusted
  until its own expiry, so every cloud request failed until the entry was
  reloaded.
- Climate: a hub that forgot its child no longer turns the switch into text.
  After a hub is re-paired or restarted it answers a child's status query with
  nothing, and the integration shows what Home Assistant remembers. For a
  thermostat that memory is the word "off", and the entity took it for the
  device's own value: from then on it switched the unit on with the string
  "on". An air conditioner whose switch is a boolean silently ignores that -
  Smart Life worked, Home Assistant did not, until the entry was reloaded
  (seen on site with nine VRF units after three hubs were re-paired). The
  on/off values are now learned from real device reports only, a boolean
  report corrects an entity that guessed wrong, and a remembered "off" is
  shown as off.
- **Longevity audit (November 2026): built to run unattended for years.**
  Five independent code reviews, a soak on a real Home Assistant core (260
  entry reloads, 15 gateway drops, idle with dead devices), a protocol fuzzer
  and the 720-device stress stand. What it changed:
  - *Home Assistant 2027 will not break it.* Core 2026.11 announces four
    removals the integration depended on: `DeviceRegistry.async_get_device`
    (gone in 2027.8, eight call sites), `DeviceEntry.config_entries`
    (2027.10), the climate / water heater temperature properties (2027.11,
    now provided under both the old and the `native_*` names) and the
    remove-and-re-add path on an entity-id rename (2027.11, entities now
    implement `async_entity_id_changed`). All four work on 2026.1 as well.
    `tools/core_canary.py` runs the integration on a real core against the
    simulator - entry loads, entities get state, a command makes the round
    trip - and fails on any deprecation core reports; CI runs it weekly on
    the current core and on the beta of the next one.
  - *A command is acknowledged only by its own acknowledgement.* The client
    follows the gateway's frame counter, so the gateway's next status report
    carries the same number as our next command. A report from ANY other
    sub-device that arrived first closed the wait: the command counted as
    accepted even when the gateway had dropped it, the display stayed "off"
    and the lamp stayed on. A command to a sub-device now needs a real reply;
    a missing one takes the existing "keep the value, verify later" path. A
    late reply to a status query is used instead of being thrown away.
  - *A motion sensor no longer fires on a battery report.* With a reset timer
    the trigger value stayed in the device cache and came back with every
    unrelated report of that device - a fake motion event, automations
    included. The reset now clears it from the device and protocol caches.
  - *The log cannot fill the disk.* home-assistant.log is rotated at startup
    only. Repeats are now remembered per device (not per connection object,
    which is rebuilt on every attempt), numbers in the text do not make a
    message new, errors and tracebacks are de-duplicated like warnings, a
    recovery makes the next outage loud again, and no device writes more than
    30 non-debug lines an hour whatever happens. An exception while parsing a
    device report is contained in the entity (logged once, state still
    written) instead of a traceback from core on every push. Oddly shaped but
    correctly signed JSON from a device is ignored quietly. Turning the debug
    switch off lowers the logger again. The availability journal de-duplicates
    alternating events and is capped at 20 lines per device per hour.
  - *Nothing gives up for good.* Discovery keeps retrying forever (it stopped
    after 30 attempts, or after a failed first bind, until the next restart);
    an address frozen for flapping thaws after a day; a connect task that
    finished without clearing its reference no longer blocks recovery; closing
    a connection cannot cancel the caller; the 3.5 frame counter wraps at 32
    bits instead of failing every send.
  - *Clocks.* Cloud token and device-list ages and time-based cover travel use
    the monotonic clock: a wall clock corrected by NTP after boot left the
    token "valid" for years or snapped a curtain to 0/100. A cloud answer
    "token invalid" now drops the token.
  - *Platforms survive odd values:* text on a numeric sensor, a non-string
    colour mode, zero-width ranges, a string brightness, an enum fan speed
    (warned once, not on every push), a water heater stuck at "Off".
  - *Smaller ones:* a device that never came up shows `unavailable` once the
    startup window is over, instead of staying `unknown` for good (entities
    only write state on a device signal, and such a device never gave one);
    a 3.3 device re-paired in the app is sent for its new key like 3.4/3.5; a broadcast without an address no longer raises on every
    packet, and a product-key change needs the same confirmations as an
    address; diagnostics never spend cloud quota; a failed re-read of the IR
    codes file refuses to save instead of wiping every other remote; a stale
    "gateway down" notification is cleared on reload; interval polling timers
    are not leaked.
- A LocalTuya entry can be taken over from the UI, while Home Assistant
  runs. With LocalTuya installed, adding BMS Integration offers «Перенести
  запись из LocalTuya»: the new entry gets the old entry's data and, before
  creating a single entity, unloads the LocalTuya entry, moves its entities and
  devices to itself through Home Assistant's own registries and removes the
  LocalTuya entry. Registry entries stay the same, so entity ids, device ids,
  rooms, history, switch_as_x helpers and automations are kept. Entities move
  before devices: a device moved first makes the entity registry delete the
  old entry's entities on it, helpers included (found on a 2026.9 test
  instance). On cores before 2026.9 a device is moved in two calls (add, then
  remove): in one call 2026.1 loses the new entry from the device's subentry
  map and every entity then fails to add. Everything is checked before
  LocalTuya is unloaded; a conflict leaves the house as it was.
- A Wi-Fi lock that opens only on a request at the door says so instead of
  showing «открыт» on a closed door. A simple `ms` lock may have exactly one
  writable DP, `reply_unlock_request`: someone at the door asks for remote
  opening (the bell key), the lock wakes and reports `unlock_request` - how
  many seconds it waits for an answer. Without that request the cloud accepts
  «open» and publishes the answer, the lock ignores it (five such openings on
  site, two while the lock was online, no `unlock_app`), and the entity showed
  «открыт» for 10 s. Such a lock is now asked first (one request to its shadow
  properties): no live request - a clear refusal and no ticket spent; a live
  one - it opens as before. «Lock» is refused for it, because door-operate
  would reach it as the same answer and open the door during a request. Locks
  with `remote_no_*` codes, other categories, and an unreadable shadow behave
  as before.
- Protocol «auto» reaches 3.5. A 3.5 device closes the session when it gets
  a 3.3 frame; that arrived as a connection error and the wizard took it for
  a wrong address, stopping at the first version - a 3.5 Wi-Fi thermostat
  could only be added with the version picked by hand. A session the device
  closed after a successful connect now moves on to the next version; an
  unreachable address still stops at once. The same holds for a device that
  stays silent on a foreign version until the 5 s timeout (TimeoutError is an
  OSError too).
- A Wi-Fi device that never announces itself on the LAN can be added from
  the cloud. The add-device wizard used to list only devices heard over UDP
  and filled the local_key only for them, so a thermostat that answered on
  port 6668 but sent no broadcasts could not be added at all - its key lives
  only in the cloud. Such devices now appear in the list marked «адрес не
  найден — впишите IP»: name and key come from the cloud, only the address
  is typed in. A blank key on the manual form is also taken from the cloud,
  and a device id typed by hand is now recognised as a cloud device (the
  check compared it against a list holding a dict). The device id is filled
  from the cloud as well, and a device without an id is refused instead of
  being saved under an empty key with entities named `local__1`.
- Commands to the sub-devices of one gateway go one at a time. «Алиса,
  выключи свет» is dozens of commands in the same second; sent as one burst
  they overflowed the Tuya gateway, some were lost and those lights stayed on
  while Home Assistant showed them off. Now the next command leaves as soon as
  the gateway acknowledged the previous one, but no more often than every
  50 ms, and a late acknowledgement holds the queue for at most 0.5 s.
  Channels of one device that arrive while it waits go out as one command.
  Wi-Fi devices with their own connection are not queued, and each gateway
  has its own queue.
- Integration domain is `bms_integration`.
- BMS Smart Home brand assets are included under `brand/`.
- Entity availability no longer drops immediately on a short socket/Wi-Fi disconnect.
- Devices enter a reconnecting grace window for 120 seconds before entities are marked unavailable.
- Successful status updates cancel pending shutdown/unavailable tasks.
- Reconnect attempts use a softer backoff: 1, 2, 5, 10, 20, 30, then 60 seconds
  and stay at 60 seconds for as long as the device remains unreachable.
- Lights and switches apply commands optimistically by default (the new state
  shows immediately and is corrected by the device's own status update); the
  state is rolled back if the command fails.
- Cover entities can use a dedicated gate sensor DP.
- The gateway watchdog and the startup recovery passes now actually run. Both
  were scheduled as plain sync listeners, which Home Assistant runs in an
  executor thread, so every firing failed with "loop is not the running loop"
  and a device left without a recovery task stayed unavailable until the
  integration was reloaded by hand.
- A repeated warning is logged at debug level instead of being dropped, and a
  sub-device that cannot reach its gateway now says why.
- Turning several lights of one device on or off together no longer bounces
  some of them back for a second: optimistic values are recorded in the device
  and protocol caches, so the first partial confirmation from the device cannot
  resurrect the stale cached state of its sibling channels.
- **Adding and removing devices from the panel.** A discovered device is added
  in place: name, key, address - and optionally a template, an already
  configured device of the same model whose entity set is copied over with the
  names rewritten for the newcomer. The panel verifies it can actually talk to
  the device before writing anything, refuses an address another standalone
  device already occupies (the integration would silently never start the
  second one), and removal also sweeps the device's entities and registry row
  instead of leaving them permanently unavailable.
- **Изолированный режим (lockdown).** The cloud is only a helper here - it
  fetches keys and the device list during setup, while control is always local
  - but on a site where nothing may leave the network, "only a helper" is not
  good enough. The switch forbids the exchange outright, in the single place
  the integration reaches the internet from, ahead of even the token refresh.
  It is a process-wide latch, so the client the config flow builds for itself
  is stopped too, and blocked attempts are counted and shown in the panel.
  A one-click button in the panel header - visible on every screen - toggles
  the mode: the latch engages immediately, ahead of the entry reload the
  settings write triggers, so not a single request slips through the window,
  and the flag persists across Home Assistant restarts.
  Local control is untouched. With a cloud account attached, keys stop being
  refreshed - replace such a device from the panel instead.
- **Replacing a device keeps its identity in Home Assistant.** Hardware breaks;
  the wiring of an installation does not. Behind a device sits a long tail:
  entity ids referenced by dozens of automations and cards, its room, history
  and long-term statistics, learned IR codes. Two cases are handled from the
  panel. Same device id but a new key - after a hub is swapped or a device is
  re-paired - only updates the credentials and touches no registry at all. A
  physical replacement gives the new hardware the old device's identity: the
  entity configuration is carried over, `unique_id`s and the device-registry
  identifier are rewritten, learned IR codes move with it, and a replaced
  gateway relinks its children. Home Assistant keeps treating it as the same
  device.
- New **Комнаты** screen: every area with the integration's devices in it,
  assignment from the panel, and creating an area without leaving it.
- **Настройки дома**: the availability window, the startup window and the
  gateway watchdog interval are tunable per installation, and integration-wide
  debug logging is a switch rather than an edit to configuration.yaml.
  Unset values keep the previous behaviour exactly.
- New sidebar panel **BMS Control Center** (admin only): overview with health
  tiles, the full connection map from config entry down to each datapoint, a device
  card with status/entities/DPS/diagnostics/configuration, discovered devices,
  an event timeline over the availability report, and integration settings.
  Backed by admin-only WebSocket commands that never serialize local keys or
  cloud credentials.
- The Control Center overview can count entities instead of devices, its
  incident feed can be cleared (and brought back), and it draws a health ring
  plus breakdowns by connection type and by room, animated once per visit.
- Cloud-only locks: a Tuya Wi-Fi lock that accepts no local connection at all
  (the radio sleeps, every port is closed) can be added from the entry's
  **Configure → Add cloud-only lock**. It opens through the Tuya cloud
  (Smart Lock Open Service must be enabled in the cloud project) and shows
  "unlocked" for a few seconds after a successful command. Nothing is polled:
  the cloud hears from the integration only when the door is opened, two
  requests per opening. Refusals from the cloud are shown in plain words: no
  subscription, lock offline, remote unlock switched off in the app, isolation
  mode.
- One address, two hubs: when devices of different hubs are configured on the
  same address, the address goes to the hub that announces itself there (or,
  right after start, to the one with more devices there), and the others are
  parked with a plain reason in the panel. Before, the connection was built
  from whichever device came first - on one site with the key of a hub that
  was gone - and all 40 devices on the address were down, the healthy hub's
  included. A hub that announces itself later corrects the choice with one
  reload.
- Maximum brightness limit for a strip that flickers at full brightness
  (the power supply cannot carry all three channels at once): set in the
  manual calibration screen («Максимальная яркость», applied and saved at
  once) or in the entity settings. 100% in Home Assistant becomes that
  limit - for both colour formats, including addressable strips - a colour
  change never climbs back above it, the calibration preview stays under
  it, and a strip already lit at full is dimmed straight away.
- Manual calibration presets in sections: «Цвета Home Assistant» - exactly
  the circles on the light's card in Home Assistant (four colour
  temperatures spread over the lamp's own range, as the frontend computes
  them - 2700/3967/5233/6500 K for 2700-6500 - and its blue, purple, pink
  and red), «Температура белого» 2700-6500 K every 500 K plus 3000 K, and
  the plain colours; up to 40 colours.
- Manual colour calibration, tuned by eye. The camera result did not suit
  the owner ("не то"), so a strip's card in the BMS panel gets «Ручная
  калибровка»: pick a colour (white, 3000 K, 4000 K, nine colours or your
  own), move two sliders - hue and saturation of what the strip receives -
  watching the strip change live until it looks like the swatch on the
  phone, and save the colour. The points themselves go out exactly; every
  other colour, white and colour temperature is taken smoothly from the
  nearest points, and Home Assistant shows the colour that was chosen. Any
  colour can be tried before saving. While there are manual colours they
  are used instead of the camera calibration; clearing them brings it back.
- White from RGB: for an RGB strip on an RGB+W controller (the strip has no
  white LEDs), white lit the controller's empty white channel and the strip
  went dark. A light now has the option "White from RGB (the strip has no
  white LEDs)" - in the entity settings and as a button on the strip's card
  in the BMS panel, applied at once without a reload. White, the white
  button, plain "turn on" from white mode, dimming in white mode and colour
  temperatures then go out as colour from the RGB channels (corrected, if
  the strip is calibrated), and Home Assistant keeps showing the colour
  temperature. Calibration skips the lamp's white mode for such a strip, and
  a white mode that gives no light at all is read as "no white LEDs" instead
  of failing the measurement.
- Colour calibration no longer fails on a real phone camera. On an iPhone it
  stopped with "the mixed colours failed" every time: the strength of each
  channel came from pure red, green and blue alone, which a phone distorts
  (adds saturation, clips weak channels to zero, rounds dark values), and
  one bad frame stopped everything. The strip model is now fitted to all
  20 frames at once, out-of-range points are dropped, and only a typical
  frame - not the worst - decides whether the measurement was steady. On a
  modelled phone camera it now calibrates every time with white within
  0.0005 u'v'. The screen asks for a white sheet of paper with the strip
  itself out of the frame, says so when the strip shines in the frame, and
  warns when the white comes out strongly tinted - a wooden or coloured wall
  tints the light and the strip would be tuned to it.
- Colour calibration, second round, after a real GLEDOPTO SPI RGB strip (no
  white LEDs): white came out exact, but 3000 K and yellow/sandy shades were
  poor and a warm colour-temperature preset lit the strip plain white. Colour
  temperatures now go through the correction too (the lamp's own white mode
  is the firmware's mix of the same LEDs), and Home Assistant keeps showing
  the colour-temperature mode. The measurement grows to 20 colours - each
  channel at three levels plus yellow, amber, orange, sand and cream - so
  the channel curves are right where warm shades need them; the check pass
  adds 3000 K, sand and yellow. The white can be tuned by eye with two
  sliders (warmer/cooler, pinker/greener), live on the strip and saved with
  the calibration; a saved calibration can be tuned without measuring
  again. Like Apple TV's colour balance, the result screen switches the
  strip between "as it was" and "corrected", for white and for 3000 K.
- Colour calibration of RGB strips with a phone camera, the way Apple TV
  balances a TV with an iPhone. Controllers and LEDs differ: the same command
  gives a greenish white on one strip and a red "orange" on another. In the
  BMS panel a colour light gets **Калибровка цвета**: in a dark room the phone's
  rear camera looks at a wall lit by the strip, the strip shows red, green,
  blue, white and a few mixes, and the integration computes a correction for
  that strip - the strength of each channel, the firmware's own curve, and
  whether the lamp's own white mode is daylight white. From then on every
  colour goes out corrected and Home Assistant shows the colour that was
  chosen; a check pass reports in plain words how close the result is.
  Works on Android (Chrome fixes the camera's white balance at 6500 K) and on
  iPhone (Safari can only freeze it, so it is frozen on a white laptop/TV
  screen first). Needs the https address of the site: browsers give a page
  the camera only over a secure connection. Saving does not reload the
  integration, and the strip is put back the way it was afterwards.
- A device behind a hub can be added while the hub holds no state for it. A
  hub only keeps what a device has reported since the hub was switched on, so
  a switch nobody has touched comes back empty, and the setup refused it
  ("no datapoints found"). Installers worked around that by typing 0 into the
  manual DPS, and 0 then made the integration treat the device as Bluetooth:
  every command was written into its state as if done (55 Zigbee devices on
  one site). Now the datapoints come from the cloud or from the manual list,
  with a plain message asking for the DP numbers when neither is there, and 0
  no longer means Bluetooth. Every device behind a hub that comes back empty
  shows its last known state until it reports, and is asked again.
- Works again on Home Assistant older than 2026.9: those cores do not accept
  via_device_id, and every entity behind a gateway failed to load (121 of 136
  on one site). The integration now asks the core and uses via_device there.
- A light sends only the latest of a burst of commands. The colour wheel sends
  a command for every movement of the finger, and all of them went out at
  once: a Zigbee strip behind a busy gateway worked through them for seconds,
  skipped the last ones and was left on a colour passed along the way. While
  one command is on its way, newer ones are merged and sent as one when it is
  done. Buttons and IR remotes still send every press.
- A light no longer resends its mode with every colour. On a Zigbee strip
  "mode = colour" was a second Zigbee command per change; without it the strip
  reported the new colour 5 times in 6 instead of 5 in 10, and twice as fast.
  Merged commands to a Zigbee device also wait 0.5 s after the gateway's
  acknowledgement, which only means the gateway received the command.
- Cover calibration: two optional fields in a cover's settings say what the
  motor reports when fully open and when fully closed (for example 7 and 100
  for a motor that counts backwards and stops short of the scale's end). Home
  Assistant then sees a true 0-100, and position commands are converted back.
  Covers without these fields behave exactly as before. A **Calibrate** button
  on every cover that reports its position does it by itself: it opens the
  cover, closes it, reads the motor at each end (waiting out the full travel
  and asking the motor again before trusting a reading) and saves both ends
  without reloading the entry. The result arrives as a notification.
- Cover calibration from the BMS panel, the way colour calibration works: a
  cover's card gets «Калибровка шторы». The screen shows live what the motor
  reports and what Home Assistant shows; «Откалибровать автоматически» runs
  the same open-close pass as the button and shows the result right there;
  manually, the cover is driven with Открыть / Стоп / Закрыть to where it
  should stop, and «Это полностью открыто» / «Это полностью закрыто» take the
  motor's reading at that moment. Ends that almost coincide are refused, a
  reset needs a confirmation, and everything applies without reloading the
  entry. Admin only.
- Fully manual cover calibration: each end is a number on the screen - typed
  in, or nudged with − and + - and «Поехать сюда» sends the motor exactly
  that number, bypassing the calibration, so the end is found by eye. Saved
  ends come back into the fields for fine-tuning. A motor that does not
  report its position at all can now be calibrated this way (only the
  automatic pass needs the reading).
- Cloud requests with a body are signed over the exact text that is sent. The
  first POST the integration ever made - the unlock ticket - was refused with
  "sign invalid" (1004).
- Saving anything through an entry's **Configure** dialog no longer erases the
  settings kept by the Control Center (isolation mode, debug, availability
  windows, watchdog interval).
- A gateway that reports its sub-devices in several reply frames no longer
  gets a fixed subset of them flap-disconnected: absence is now judged over
  the union of all frames of a poll cycle, across two consecutive cycles,
  and "nearby" devices count as present.
- A reachable sub-device that the gateway drops from its LAN status table is no
  longer failed on its initial handshake and left permanently disconnected
  (previously it only revived for a few seconds after a press in the cloud app).
  A sub-device shares the gateway's validated key, so an empty initial status is
  treated as a cold gateway table, not a bad key: the shared session is kept and
  commands go through, while a genuinely departed child is still caught by the
  offline/absent path.
- Adding a Zigbee gateway itself as a device no longer takes every sub-device
  behind it offline. A hub's own datapoints are often cloud-pull only, so its
  LAN status query returns nothing; that is no longer treated as a failed
  handshake when the device has sub-devices.
- A corrupt or hostile frame, a payload the device reports as "data unvalid",
  or a fault in a listener no longer closes the socket. Everything in that
  path runs inside `data_received`, and on a Zigbee hub that socket is shared
  by every sub-device behind it, so one bad frame took a whole floor offline.
- A command that fails no longer looks like a command that succeeded: a lost
  write raises instead of returning None, `set_status` re-raises instead of
  swallowing, and the entity's optimistic value is rolled back for real.
- A reply timeout on one sub-device no longer reconnects its gateway. The
  shared session is reset immediately only on a connection-level error, and
  otherwise after three failures in a row. The pilot site logged 29 lost
  commands and 138 gateway handshakes in one day before this.
- Repeated INFO messages are demoted to debug for an hour, so a permanent
  fault cannot fill the log; session-key material and the discovery table are
  no longer written to logs or diagnostics.
- An address heard over UDP is confirmed over several broadcasts before it is
  applied, and a device whose address keeps flipping is left alone instead of
  reloading the whole config entry once a minute forever.
- Two devices configured on one address no longer collapse into one object -
  the integration says which device is parked and why.
- Motion sensors, base64 power sensors and the reconnect loop no longer grow
  a list, respawn entities or spin at 1 Hz for the life of the installation.
- Covers, lights, thermostats, selects, fans and the IR remote survive a
  datapoint that is missing, empty or of the wrong type instead of freezing
  the entity until Home Assistant restarts.
- The panel escapes every value it renders, ignores a late answer for a device
  the operator has navigated away from, keeps focus and scroll during its
  background refresh, and stops polling while the tab is hidden.
- A gateway dropping mid-command no longer cancels the caller. Pending waiters
  were released by cancelling their futures, so a CancelledError travelled out
  of the service call - which in Home Assistant is not an error message but
  task cancellation, stopping a script halfway through a batch. They now get a
  connection error instead. A stress run of 18 315 commands across 30 flapping
  hubs surfaced 53 of these.
- The `set_dp` and `reload` services are admin-only, matching the panel, and
  answer with a readable error instead of a bare `KeyError` when the device or
  its entry is gone.
- UDP discovery rebinds itself if its socket dies. It used to be opened once
  and never checked, so a listener that died left the installation unable to
  notice an address change for the rest of the run.
- Dispatcher signals and remote storage/service domain use the BMS Integration domain.

### Hardened after the brutal stress pass

- Replacing a device now verifies the new hardware answers before any registry
  is touched, refuses an address another standalone device already occupies,
  and absorbs the duplicate row a crash inside the replace window leaves
  behind - re-running the replace converges instead of colliding.
- Add, replace and remove serialize on one lock: each of them awaits a network
  probe between reading and writing the config entry, so two concurrent calls
  used to overwrite each other's device silently.
- The simulator can now poison the wire (`--corrupt-every N`) and the stress
  harness gained full-fleet blackout and dirty-wire phases. Measured on 40
  hubs / 720 devices: 28 224 commands through 5 rounds of flapping hubs with
  zero unexpected exceptions, 3 back-to-back full blackouts with full
  self-recovery, 7 072/7 072 commands delivered while garbage preceded every
  third reply, and a soak with zero task/listener/memory growth.

### The panel stuck on "Загрузка…" (the real cause)

Home Assistant assigns `el.hass` before `connectedCallback` runs, i.e. before
the panel has built its DOM. `refresh()` painted the header first, so
`getElementById("hactions")` returned null and the setter threw - out into
Home Assistant's own property-assignment loop. Worse, `_inflight` had already
been latched `true` and its `finally` sat inside a `try` the code never
reached, so the flag stayed set forever and every later tick returned
immediately. Nothing was ever fetched.

Three fixes: the busy flag is released in a `finally` that wraps the whole
call, the header and navigation refuse to paint before the DOM exists, and the
setter can no longer throw into Home Assistant. Registering the element name is
also guarded now - on an upgrade Home Assistant loads the new module into the
same document, and the duplicate `customElements.define` threw, leaving the
old class running until a full page reload.

### Also hardened along the way

Home Assistant assigns `el.hass` as soon as it creates a panel element. If the
panel module has not finished loading, the element is not upgraded yet and
that assignment lands as an **own property**, shadowing the prototype setter
for good: the setter never runs, `refresh()` returns on its first line, and
the panel sits on its loading placeholder forever. The race gets likelier as
the file grows, which is why it only started biting recently. The element now
reclaims such properties on connect.

Found alongside it: a throw while painting the header or the navigation bar
aborted `paint()` before the main area was written, which looks identical to
the same freeze. Those two are now painted inside their own guard, and the
navigation no longer assumes the overview reply carries a summary.

### A wrong key now says so

The one failure a Zigbee installation hits most - a `local_key` that does not
match, typically because the child carries its own key instead of the
gateway's - used to be invisible. The 3.4/3.5 session negotiation failed, the
reply was dropped in the parser as "bad CRC/HMAC", `status()` returned an
empty dict, and the device sat in an endless reconnect loop with an **empty**
error in the panel. Seen on a live site: 72 devices unavailable, not one word
about why.

Now the negotiation failure is named at every level - the dropped negotiation
reply, the HMAC mismatch and the failed handshake all say the key does not
fit - the failure is raised instead of swallowed, the reason is stored so the
panel's device card shows it, and because the text names `local_key` the
coordinator also asks the cloud for a fresh one.

`tools/stress_test.py --wrong-child-keys` reproduces exactly that fault, and
`--fake-gateways` reproduces the topology it happens on: gateways that are not
configured as devices, so a child is promoted to carry the socket.

### One button to re-key a site after re-pairing

Re-pairing devices rotates every `local_key` at once while the device ids stay
the same. Adding them again would mean losing entity ids, automations, areas
and history for the whole site. **Обновить ключи из облака** matches the
configured devices against the cloud account by device id and updates the keys
in place: the devices in Home Assistant remain the same devices.

It previews first - how many will change, how many already match, how many are
missing from the cloud - and only writes on confirmation. Keys are never sent
to the frontend, in either direction. If a device now sits behind a different
gateway (its `node_id` changed in the cloud) that is called out separately: the
key alone will not bring it back, it needs a replacement.

The button appears on the overview whenever a cloud account is configured and
something is off, and always in home settings.

### Sensors stop forgetting what they know

A battery sensor sends its temperature often and its charge once a day, and the
gateway only caches what it was given. A report about ONE datapoint wakes every
entity of that device - so the entity whose datapoint was not in the report used
to overwrite its own value with "unknown". Silence is not a new reading: an
absent datapoint now leaves the value alone.

The same sensors also came up "unknown" after a restart and stayed that way
until the device felt like reporting, even though the value had been known a
minute earlier and the Tuya app shows it always (the cloud keeps the last one).
The last known measurement is now shown immediately and is replaced by the
device's first real report.

### Silence is never a reading, on any platform

The sensor fix above turned out to be one case of a general rule, so the rule
now lives in the base entity: a report about ONE datapoint wakes every entity
of that device, and an entity whose datapoint is absent from that report keeps
what it had instead of writing None over it.

The worst instance was the binary sensor: an absent datapoint read as the
string "none", matched no "on" value, and the entity reported off. A leak
sensor that had actually tripped therefore cleared itself the moment the device
sent its next battery or temperature report. Fan, light, cover, climate and
water heater carried the same pattern and are guarded too.

### A device added from a template no longer inherits someone else's parent

Adding "по образцу" copied the template's `gateway_id`, so a standalone device
became a false child of a gateway it does not sit behind. Replacing that
gateway then silently rewrote the impostor's address to the gateway's, taking a
working device down. Parentage now comes only from the hardware being added,
and a record claiming a gateway without a node id is rejected as malformed.

### Panel writes no longer revert someone else's change

Replace and add read the configured devices, then go to the network to verify
the hardware, then write. The config entry is written by others too - the UDP
address change and the cloud key refresh both write it directly - so a write
landing inside that window used to be silently reverted by the stale snapshot.
Both now re-read the entry after the network round trip and re-validate before
writing.

### A curtain can no longer be "closing" forever

The control datapoint holds the last command, not the state. The entity left
the moving state only when the reported position hit exactly 0 or exactly 100,
so one lost position report stranded it there - and Home Assistant hides the
direction arrow while a cover is moving. A movement is now bounded by the
motor's own travel time in every positioning mode; no stop command is sent,
because it is our belief that is stale, not the hardware.

### A silent sub-device is asked again

A child that answers the initial status query with nothing is deliberately let
through the handshake, or one sleeping sensor would tear down the shared
gateway session for every sibling. But the real status query ran exactly once,
at connect, so whoever came up empty stayed empty for good - the periodic
refresh cannot help, since its interval is off by default and update_dps
requires no answer. Such devices are now re-queried on a backoff, from one
minute up to ten, and only while they hold no datapoints at all.

### A setpoint outside the device's own range is refused

An air conditioner reported a target of 0 against its own range of 16-30. Zero
there is a placeholder, not a reading, but it was accepted as real - and Home
Assistant hides the setpoint control when the target falls outside min/max. The
last good setpoint is now kept instead. The unit conversion also ran on every
status update, including ones carrying no temperature, so an already-converted
value drifted toward -40; it now applies only to a fresh reading.

### Problem AC: nudge the setpoint on every command

Some air conditioners will not start until the target temperature changes: you
turn them on and they sit there until the setpoint is moved by hand. A per
entity checkbox makes the integration do it - the setpoint goes one device step
up and immediately back to what the user set, after any command. The push lives
at the command level and never reaches the thermostat card, and it is sized by
the device's own precision, not by the display step, so the hardware actually
notices it.

Turning the unit off stops the push: the return to the user's setpoint travels
in the same packet as the off command, never after it. A setpoint write that
lands after "off" is exactly what starts these air conditioners again, which
looked to the owner like a unit that refuses to switch off.

### A failed connection always says why

A gateway changed address and started answering "connection refused". The
whole house went down, and the log carried not one line about the cause -
only "Trying to connect" forever. Exactly one error was logged, EHOSTUNREACH;
everything else fell into silence, including a refused connection, a reset,
and a timeout (TimeoutError is an OSError too). The reason now reaches both
the log and the availability journal, once per connect attempt rather than
once per internal retry.

### A gateway everyone depends on retries often enough to get back in

The site outage had a second half. The gateway was only accepting connections
in short windows; a probe every 5 seconds got in almost at once, while the
integration - 60 seconds of backoff, doubled after a long outage - sampled
once every two minutes and missed those windows for hours. The house came back
because a connect attempt was made by hand at the right second, not because
anything was repaired.

A device other devices depend on now keeps a short retry interval instead of
backing off to minutes: while it is down, so is everything behind it. A
refused or unreachable connection also no longer costs three back-to-back
attempts - the answer is instant and authoritative, and the burst was pure
load on a gateway that was already choking. And when a gateway stays down for
fifteen minutes, the integration says so, with the reason and with the one
thing it cannot do itself: power-cycle the hardware.

### A gateway hiccup no longer sends every child to the cloud

A site has 70 sub-devices behind one gateway. A sharp mass toggle disturbed
the shared session for a moment, and every child then asked the Tuya cloud for
a fresh local key: 82 failed handshakes produced 69 cloud round trips, each
awaited inside a connect attempt, so recovery dragged on for tens of seconds.

The key was never the problem. A sub-device runs on the gateway's
already-validated session key and never opens a session with its own, so a
failure caused by a gateway that was not up yet says nothing about the key. The
cloud is now asked only when the error actually implicates it; a genuinely
rotated key is still caught where it always was, by comparing against the
gateway's key. The real error text is also kept instead of being overwritten
with "Sub device is not connected", which had left every child of a gateway
showing the same line instead of what happened.

### A busy gateway is not a broken one

Each device counts its own failed commands, but the socket belongs to all of
them: three unanswered replies from one lamp reset the shared session for every
device behind the hub. During a sharp pass over a room the timeouts pile up at
once, and the reset kills every command still in flight, which produces more
failures. A reset causes a reset.

Measured on site: one sharp pass over 36 lights produced 297 reply timeouts, 88
closed sessions and 69 reconnects, and the lights stayed on. A live gateway is
told from a dead one by fresh traffic - while it works through a queue it still
answers its other children, and a dead one answers nobody. The shared socket is
now left alone while anything has recently come through it; a genuinely broken
transport is still reset at once, as before.

### A missing acknowledgement is not a refusal

Reported from the site, and it turned out to be the real complaint: "the light
does switch off, the status in Home Assistant is wrong, the hub itself has no
trouble". A busy Zigbee hub carries the command out and is late with the
acknowledgement, or never sends one. The optimistic value was rolled back at
that moment, which turned a successful action into a false display - and
nothing could correct it afterwards, because the device had in fact changed and
therefore had no update to send.

A reply timeout now keeps the expected value and schedules one delayed
verification per device, which asks the device for its real state once the
queue has drained; asking immediately, per command, would only join the very
jam that caused this. A genuine refusal - a reset, a closed session, a
transport that is gone - still rolls back at once, because there the device
really did not change.

### Findings from a 238-device site

An audit of a site with 238 devices, 844 entities and ten gateways produced
five fixes, two of them to work shipped days earlier.

An address change no longer reloads the whole entry. Any device's new DHCP
address used to rewrite the config entry, and a write to it reloads the
integration: one lease renewal took all 238 devices down for a minute. The
address is now applied to the live objects, only the affected gateway and its
children reconnect, and the reload is skipped by a token.

A gateway that has been down since startup is now counted as down. The outage
timer only ever started for a device that had previously been connected, so the
"gateway down for fifteen minutes" notice never fired for a hub that never came
up at all - the very case it exists for. On the site two hubs were down for over
half an hour, 54 devices were unavailable, and nothing was reported.

A long-dead gateway is asked less often, and the availability journal no longer
repeats itself. Two dead hubs were writing 156 identical entries every 23
minutes - about 5000 a day against a journal that rotates at 2 MiB, which
crowded out everything worth reading.

A hub with no datapoints of its own can now be added as a device. Refusing it
left nine of the site's ten gateways unconfigured, their role taken by arbitrary
sub-devices - and the connection watchdog deliberately skips such stand-ins, so
nine of ten sockets had nobody watching them.

And a slow background sweep verifies devices in turn, one every few seconds.
The integration is push-only by design, but a lost push means a wrong state
forever, because the device has already changed and has nothing more to send.

### A remote has nothing to report, and that is not a reason to refuse it

From a site: `remote.ir_rf_remote_control` showed "on" while no command could
ever leave, because the device never connected at all. The log named it - the
connection was made, the device answered the status query with nothing, and the
handshake was then declared failed:

    Connected attempt to detect the device DPS
    Total DPS: {}
    Handshake with 192.168.1.15 failed due to: Failed to retrieve status

That is how an IR/RF blaster is built: its datapoints are write-only and it has
no state of its own, so an empty answer is the correct one. The device's key was
checked against the cloud and matched, which rules out the decryption failure
the refusal exists to catch.

A device whose entities are all command-only now connects on an empty status. A
switch or a light still does not: there an empty answer means a rotated key or
an error frame, and refusing is right.

### The IR blaster is now an emitter Home Assistant can build on

Home Assistant has an `infrared` entity domain: adapters publish an emitter, and
brand integrations - Samsung Infrared, LG Infrared and the rest - put their own
code databases on top of whichever emitter is available. Our blaster was
invisible to them, because it was published as a `remote` entity, a different
domain entirely. Asked to set up, Samsung Infrared aborted with `no_emitters`
before its first question.

A device configured with an IR remote now also gets an emitter entity. The core
hands over a command as raw microsecond timings plus a carrier; the blaster
speaks its own code instead - 16-bit durations, FastLZ-packed, base64 - so the
translation between the two lives in `core/ir_codec.py`, tested both ways.

The platform is added only where the core knows the domain, which arrived in
2026.4; older installations, down to the supported 2025.1, are untouched.

RF is covered too, by the second entity. Home Assistant keeps infrared and radio
on two separate domains - `infrared` and `radio_frequency` - built the same way,
and the blaster does both, so it publishes both. The difference that matters is
the frequency: a learned RF button carries its own, but the core passes one as a
separate field, and sending it the learned-button way would have put a 315 MHz
request out on 433.92.

### Addressable strips take their colour from paint_colour_data

From a site: a GLEDOPTO SPI controller would not turn blue. Home Assistant showed
blue while the strip stayed as it was, because the colour went to `colour_data`
(DP 5), the format of ordinary RGB bulbs. Addressable-strip controllers carry
that datapoint and ignore it; their colour lives in `paint_colour_data` (DP 61),
a binary HSV frame in base64. The layout was confirmed on the hardware byte for
byte - a hand-sent frame turned the strip blue - and is now encoded and decoded
by the light platform whenever the colour datapoint is 61. Auto-configure puts
`paint_colour_data` first for strip and string lights, since the first matching
code wins and these controllers also expose DP 5.

### Probing Tuya Zigbee groups

A Tuya Zigbee group switches every lamp in it with one radio transmission: the
app sends the gateway a single command carrying `ctype: 2` and `mbid`, the
group's address inside the gateway. That would replace a burst of per-lamp
commands queuing behind one radio. Two admin-only panel commands exist to verify
it on real hardware before anything is built on top: `cloud_groups` asks the
cloud which groups a device belongs to and returns the raw answer, to see
whether it carries the group's local id; `group_send` sends one group command
through a member lamp's gateway socket, in either framing.

### Brightness follows the mode the call asks for, not the one the lamp is in

Reported from a site with a local fix: from colour mode, a single `light.turn_on`
carrying both brightness and a colour temperature left the lamp in colour. The
brightness branch looked at the lamp's current mode and wrote `colour_data` with
the colour mode; the temperature branch then wrote DP 3/4 with the white mode,
so one frame told the lamp to be both. Reviewing that fix turned up two more
calls with the same root: brightness plus `white` from colour sent `colour_data`
with the white mode, and brightness plus a colour from white sent a stray white
brightness inside a colour command. When the call also sets a colour, a
temperature or white, that branch now writes the brightness itself, in its own
mode; the brightness branch acts on the current mode only when brightness is all
that was asked.

### A sub-device names its gateway through via_device_id

Reported from a site and checked against Home Assistant core 2026.9.3: the
`via_device` key in `DeviceInfo` is deprecated and goes away in 2027.8. The core
warns about it on every start, and renaming an entity through the registry
already raises there, leaving the entity unadded until the entry is reloaded.
Sub-devices now name their parent with `via_device_id`, the registry id of the
gateway's record. That record used to appear only alongside the gateway's own
entities - a hub with cloud-only datapoints had none, and never got one - so
real gateways are now registered explicitly before the platforms start. The
record's fields come from one helper shared with the entities, so it is not
rewritten back and forth on every start.

### The overview counts devices or entities

A toggle above the overview tiles switches every count - total, online, the
state tiles and the health bar - between devices and entities, where each
device weighs as many entities as it carries. The choice is the viewer's, kept
in the browser, not a setting of the site. The attention list stays a list of
devices either way.

## Install

### Manual

Copy this folder into your Home Assistant config:

```text
custom_components/bms_integration
```

Then restart Home Assistant and add the integration named `BMS Integration`.

### HACS Custom Repository

After publishing this repository, add its GitHub URL to HACS as a custom repository of type `Integration`, install it, then restart Home Assistant.

## First test

Add one Tuya hub and several sub-devices through `BMS Integration`. Then briefly interrupt Wi-Fi or hub connectivity for less than 120 seconds. Entities should keep their last known state instead of producing one-second `unavailable` entries in history.

If a device is truly offline for more than 120 seconds, it should still become unavailable.

## Gate/Garage Covers

For gate relays that have a separate open/closed sensor DP, configure the entity as a cover and set `Gate open/closed sensor DP` to the sensor DP. By default, `true` means open and `false` means closed, matching common Tuya gate sensors. If your device uses text values, set `Gate sensor/action value for open` and `Gate sensor/action value for closed` accordingly.

If the device also exposes a movement/action DP, set `Gate movement/action DP`. The default movement values are `opening` and `closing`.

If the reed switch is mounted the other way round - it reports `closed` while the gate is actually open - tick **`Invert gate sensor`** instead of swapping the open/closed values. The inversion applies to the sensor DP only: the reported state, the position (0/100) and `is_closed` all follow it. The movement/action DP is not affected.

## Migrating from LocalTuya

The simplest way: install BMS Integration, then Settings -> Devices &
services -> Add integration -> BMS Integration -> «Перенести запись из
LocalTuya», once per LocalTuya entry. Home Assistant keeps running; entity
ids, rooms, history and helpers stay. Remove LocalTuya from HACS afterwards.
The script below does the same with Home Assistant stopped.

This integration is a fork of LocalTuya and keeps the same config entry
layout, the same entity `unique_id` format and the same entry version, so an
existing LocalTuya installation can be carried over by renaming the domain in
Home Assistant's storage instead of re-adding every device. Entity ids are
preserved, which keeps automations, dashboards, history and long-term
statistics working.

1. **Back up Home Assistant** and **stop it** (the storage files must not be
   written while the script runs).
2. Put `custom_components/bms_integration` in place and remove
   `custom_components/localtuya`, so both integrations do not claim the same
   devices.
3. Run a dry run, then apply:

   ```bash
   python3 tools/migrate_from_localtuya.py /config
   python3 tools/migrate_from_localtuya.py /config --apply
   ```

   The script backs up every file it touches as `<file>.bak`, only rewrites
   entries whose domain is `localtuya`, and leaves other integrations alone.
   Learned IR/RF codes and user device templates are carried over as well.
4. Start Home Assistant and check the devices under
   Settings -> Devices & services -> BMS Integration.

### What changes in behaviour

The device configuration is carried over unchanged, but this fork does not
behave exactly like upstream. The differences that show up on a migrated
system:

- **Optimistic commands.** Upstream entries carry no `optimistic` option, so
  this fork's default (on) applies to lights and switches: a command shows in
  the interface immediately, and a command sent to an offline device raises an
  error instead of being dropped silently. Run the script with
  `--optimistic off` to write the option out explicitly and keep the previous
  behaviour; it can be changed per entity later.
- **Availability.** Entities stay available through a 120 second reconnect
  window (300 seconds at startup) instead of going unavailable at once, and a
  connected gateway is probed every 30 seconds.
- **Diagnostics.** Availability events are appended to
  `/config/bms_integration_availability.jsonl` (rotated at 2 MiB).

### Limits

- Entries created by the pre-2022 version of LocalTuya (one config entry per
  device, entry version 1) cannot be converted automatically - the script
  reports them and those devices have to be re-added through the UI.
- If the installation runs a **newer** upstream whose entry version is above
  the one this fork understands, the script refuses to touch anything and says
  so: relabelling such an entry would leave Home Assistant unable to load it.

To roll back, stop Home Assistant and restore the `.bak` files.

## Icon and logo (HACS shows a placeholder)

Home Assistant and HACS do not take icons from this repository: they are
served from `brands.home-assistant.io`, which is built from the
[home-assistant/brands](https://github.com/home-assistant/brands) repository.
While the domain is missing there, HACS shows "Icon not available" and the
integration page shows a generic icon - regardless of what is stored under
`custom_components/bms_integration/brand/`.

The ready-to-submit payload is in `brands-submission/`, already sized to the
specification (icon 256x256 and 512x512, logo 512x198 and 1024x396). See
`brands-submission/README.md` for the pull request steps. This is also why the
HACS validation job in CI runs with `ignore: brands`; that flag can be dropped
once the pull request is merged.

## Availability Diagnostics

When a device disconnects, reconnects, or is finally marked unavailable after the grace period, BMS Integration appends a JSON line to:

```text
/config/bms_integration_availability.jsonl
```

Each entry includes the UTC timestamp, device id/name, host, node id, gateway id, disconnect reason, disconnect duration, reconnect attempts, and whether the device was a Tuya hub sub-device. Use this file to compare Home Assistant availability events with router/Wi-Fi logs.

## On-Demand DPS Refresh

Use the `bms_integration.update_dps` service to ask a connected device to publish its current datapoint values. The optional `dps` field accepts a list such as `[18, 19, 20]`; omit it to use the device defaults. This is useful for a dashboard or targeted automation, but it does not replace the automatic gateway watchdog.

## License

This repository is distributed under GPL-3.0.

## Development

Run the test suites (no Home Assistant installation required):

```bash
pip install cryptography
python3 tests/run_all.py
```

Suites are discovered, not listed: a new `tests/test_*.py` runs automatically.
`tools/stress_test.py` runs the whole fleet without hardware: it starts N hub
simulators, builds real `TuyaDevice` objects on top of them and drives a cold
start, a command storm, hub outages, address changes (as entry reloads) and a
chaos phase where slow hubs flap under continuous load, checking that nothing
is left without a recovery task and that tasks, listeners and memory do not
grow. The default is 30 hubs and 720 devices.

```bash
python3 tools/stress_test.py --hubs 30 --per-hub 23 --chaos 5
```

`tools/tuya_device_sim.py` simulates a Zigbee hub with sub-devices over
protocol 3.3, 3.4 or 3.5 - including a session-key handshake, a reply split
over several frames, children reported offline or only "nearby", and a device
that answers nothing at all - so the protocol can be exercised against a real
socket without hardware.
See `tests/README.md` for what each suite covers. CI runs these suites plus
`hassfest` and HACS validation on every push.
