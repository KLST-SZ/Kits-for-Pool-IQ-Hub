# Kits for Pool IQ Hub

A custom integration that brings your Pool IQ Hub devices into Home Assistant. A controller hub gives you water temperatures and on/off/auto control of everything plugged into it (filter pump, lights, blowers, jet pump). A salt chlorinator gives you salt level, output, cell status, power pack temperature and full chlorinator control. Other Pool IQ Hub devices appear with the readings they report.

The Pool IQ app has no official Home Assistant integration. This talks to the same cloud backend the app uses (`47.107.254.12:8850` for REST, `47.107.254.12:9220` for live WebSocket), authenticating with a `thirdSession` shared from the companion app and subscribing to each device's live reports over the app's WebSocket channel. Changes made in the app or on the unit appear within a second; if the live channel drops, it reconnects automatically.

> **New installing this?** See [INSTALL.md](INSTALL.md) for a step-by-step guide with screenshots.

## Kits for Pool IQ Hub sidebar page

After setup, a **Kits for Pool IQ Hub** item appears in the Home Assistant sidebar: a ready-made control page. A controller hub shows pool and spa temperatures and every socket with an on/off toggle and an On/Off/Auto selector. A chlorinator shows power, mode, output, boost timer, salt reading with a salt test button, status readings and pH dosing. It follows your light/dark theme and works on mobile. No dashboard editing required.

![Kits for Pool IQ Hub page](docs/screenshots/panel-dark.png)

Turn it off under **Kits for Pool IQ Hub → Configure → Show Kits for Pool IQ Hub in the sidebar** if you'd rather build your own dashboard.

## Entities

### Socket control

Every socket the controller hub reports gets two entities, named from the names set in the Pool IQ app (e.g. Pool Light, Blower, Jet Pump):

- **Switch**: on forces the socket on, off forces it off.
- **Mode select** (On / Off / Auto): Auto hands the socket back to its built-in timer, the same as "off" in the Pool IQ app.

In Auto, the switch shows whether the timer currently has the socket on. The timer windows are shown as attributes. Sockets appear once the hub has reported them; if one is missing after setup, toggle it once in the Pool IQ app and it will show up within a polling interval.

### Pool and spa lights

Sockets set up as a light in the Pool IQ Hub app also get a Home Assistant **light**, using the light type chosen in the app:

- **Aqua-Quip InstaTouch:** on/off plus colours (Aqua, Blue, Green, Gold, Magenta, Red, White) and shows (Seaside, Slow scroll, Fast scroll, Fireworks, Disco, Flash). This profile also works well with Waterco lights.
- **Other light types** (Aqua-Quip, Aquatight, Aquatight Supa Nova, Astral Pool, Jandy, Mod-Lite, Neptune, PAL, Spa Electrics, Spa Electrics Multi-Plus): on/off for now. Their colour lists can be added once captured.

The hub only changes colour while the light is on, so choosing a colour for a light that's off turns it on first. On the Kits for Pool IQ Hub page, each light tile has colour swatches and show buttons.

Colours work in automations. For example, turn the pool light red when the chlorinator reports a fault:

```yaml
automation:
  - alias: Pool light red on a pool fault
    triggers:
      - trigger: state
        entity_id: sensor.pool_iq_chlorinator_status
    conditions:
      - condition: template
        value_template: "{{ trigger.to_state.state not in ['OK', 'unknown', 'unavailable'] }}"
    actions:
      - action: light.turn_on
        target:
          entity_id: light.pool_iq_controller_pool_light
        data:
          effect: Red
```

Or show green when the pool reaches 28°C:

```yaml
automation:
  - alias: Pool light green at temperature
    triggers:
      - trigger: numeric_state
        entity_id: sensor.pool_iq_controller_pool_temperature
        above: 27.9
    actions:
      - action: light.turn_on
        target:
          entity_id: light.pool_iq_controller_pool_light
        data:
          effect: Green
```

(Entity IDs depend on your device names; check yours under Settings → Devices & services → Kits for Pool IQ Hub.)

### Chlorinator control

When the device is a salt chlorinator (it reports an output setpoint), it gets:

- **Chlorinator mode** (On / Off / Auto) and an **Output setpoint** slider (0 to 100%) for the active mode
- **Mode** (Normal / Winter / Spa), with the output control adjusting the setting for the active mode
- **pH dosing** on/off, with **pH1 run time** (min/day), **pH2 Prime / Demand amount** (ml) and **Start / Stop Prime / Demand Dosing** buttons. The amount is only sent when you press Start.
- **Start boost** / **Stop boost** buttons, a **Boost duration** setting (hours, locked while boost runs) and a **Boost ends** countdown
- **Test Salt Level** button
- **Special mode** (Normal, Boost, Backwash, Salt test), **Running on** (which timer is active), and **Timer 1 / Timer 2** windows
- **Power pack temperature** (°C)
- **Salt reading** (ppm): the salt test result, the figure the unit and the Pool IQ app show at the end of a salt test.
- **Status**: "Normal", or every active fault decoded from the 16-bit alarm bitmap in bit order, for example "WATER FLOW FAULT" or "LOW TDS -SEE MANUAL; LON OUT-SEE MANUAL" (undefined bits show as "Unknown alarm (bit N)"). The raw number is in the **Fault code** sensor.

Backwash is a multi-step routine on the unit and is left to the Pool IQ app.

### Readings

Enabled by default:

- **Water temperatures** (°C), named from the hub's probe labels (e.g. Pool temperature, Spa temperature)
- **Salt level** (ppm)
- **Actual output** (%) and **Output setpoint** (%)
- **Chlorine production** (g)
- **Work mode**, **Power mode**, **Cell status**
- **Pump** (running / not running, binary sensor)
- **Fault code**

Disabled by default (enable per entity if you want them): copper level, WiFi signal, pump/cell/power running hours, firmware version, pH dosing pump, cell direction.

Some properties (salt, pump, output, cell) only report while the unit is actively running, so they may read as unknown when it is idle. They populate once the pump and cell come on.

## Requirements

- Home Assistant 2026.11 or newer (built-in **Marketplace**), or 2026.10 and earlier with HACS
- A **share link** from the companion Pool IQ app containing your `thirdSession`. No email or password is entered in Home Assistant — all devices on your account are added automatically.

## Install

### Option A: Marketplace (Home Assistant 2026.11+, recommended)

[![Open Kits for Pool IQ Hub in Marketplace](https://my.home-assistant.io/badges/marketplace_repository.svg)](https://my.home-assistant.io/redirect/marketplace_repository/?owner=KLST-SZ&repository=Kits-for-Pool-IQ-Hub&category=integration)

Or open the link manually and sign in to your Home Assistant. Connect GitHub once when prompted (custom repository), add it, then click **Install** — no restart needed for a new integration.

### Option B: HACS (Home Assistant 2026.10 and earlier)

1. In HACS, go to **Integrations → three-dot menu → Custom repositories**.
2. Add `https://github.com/KLST-SZ/Kits-for-Pool-IQ-Hub`, category **Integration**.
3. Install **Pool IQ**, then restart Home Assistant.

### Option C: Manual

1. Copy the `custom_components/kits_for_pool_iq_hub` folder into your Home Assistant `config/custom_components/` directory, so you end up with `config/custom_components/kits_for_pool_iq_hub/`.
2. Restart Home Assistant.

## Set up

Open the share link from the companion Pool IQ app in your browser:

```
http://<your-home-assistant>:8123/api/kits_for_pool_iq_hub/share?token=<thirdSession>
```

The integration validates the credential and adds every device on the account automatically — controller hubs, chlorinators and any other Pool IQ Hub devices. They all appear on the same Kits for Pool IQ Hub sidebar page. There is no manual "Add integration" form.

- **Credential expired?** Share a fresh link from the app and open it again — existing devices and entities are renewed in place.
- **New device added to your account later?** Open the Kits for Pool IQ Hub sidebar page or the share link again; it refreshes the device list automatically.

Devices are named Pool IQ Controller, Pool IQ Chlorinator or Pool IQ Device depending on what they report. Rename any of them in Home Assistant (for example "Water filler") and the sidebar page follows.

Change the polling interval (default 30 seconds) any time via the integration's **Configure** button.

## Example dashboard card

```yaml
type: entities
title: Pool
entities:
  - entity: sensor.pool_iq_chlorinator_pool_temperature
  - entity: sensor.pool_iq_chlorinator_salt_level
  - entity: binary_sensor.pool_iq_chlorinator_chlorinator_pump
  - entity: sensor.pool_iq_chlorinator_actual_output
  - entity: switch.pool_iq_chlorinator_pool_light
```

(Entity IDs depend on your device name; adjust to match.)

## Notes and caveats

- **Control goes through the vendor cloud.** Commands are sent over the app's WebSocket channel in the same format the Pool IQ app uses (`WRITE_PROPERTY` / `INVOKE_FUNCTION`), so they need the hub online and the cloud reachable. State is read back from the hub's own live reports.
- **Unofficial.** It relies on the vendor's private cloud API, discovered by inspecting the app. A vendor app/server update could change the endpoints and break it.
- Temperatures are reported x10 by the device (e.g. `368` = 36.8°C) and divided back here.
- The Pool IQ cloud currently uses plain HTTP, which is the vendor's design, not a choice of this integration.

## Security

This integration connects to the Pool IQ cloud exactly as the official app does, and holds no access the app doesn't already have. Security observations about the Pool IQ platform have been reported privately to the vendor. Keep your login details private.

## License

MIT. Provided as-is.
