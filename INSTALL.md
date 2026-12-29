# Kits for Pool IQ Hub: Installation and Setup

This guide takes a fresh Home Assistant installation to a working Pool IQ setup. It takes about 10 minutes.

## What you need

- Home Assistant 2026.11 or newer (built-in **Marketplace**; older versions use HACS)
- A Pool IQ hub that is online and working in the Pool IQ app
- A **share link** from the companion Pool IQ app containing your `thirdSession` credential. No email or password is entered in Home Assistant — all devices on your account are added automatically.

## Step 1: Copy the integration into Home Assistant

You need to put the `kits_for_pool_iq_hub` folder from this package into Home Assistant's `config/custom_components/` folder. Choose one method.

**Option A: Marketplace (Home Assistant 2026.11+, recommended)**

Open this link in your browser and sign in to your Home Assistant:
```
https://my.home-assistant.io/redirect/marketplace_repository/?owner=KLST-SZ&repository=Kits-for-Pool-IQ-Hub&category=integration
```
It opens the Kits for Pool IQ Hub repository in **Settings → Marketplace**. Since this is a custom repository, connect GitHub once when prompted, add it, then click **Install** (installing a new integration needs no restart in 2026.11).

**Option B: HACS (Home Assistant 2026.10 and earlier)**

If HACS isn't installed yet, follow the official guide at https://hacs.xyz/docs/use/ first.

1. In Home Assistant, open **HACS** from the sidebar.
2. Click the three-dot menu (top right) and choose **Custom repositories**.
3. In **Repository**, paste: `https://github.com/KLST-SZ/Kits-for-Pool-IQ-Hub`
4. In **Type**, choose **Integration**, then click **Add**.
5. Close the dialog, search HACS for **Pool IQ**, open it and click **Download**.

**Option B: Manual copy**

1. Install the **File editor** or **Samba share** add-on (Settings → Add-ons → Add-on store), or use SSH.
2. Open the `config` folder. Create a folder called `custom_components` if it doesn't exist.
3. Copy the `kits_for_pool_iq_hub` folder from this package into it, so you have `config/custom_components/kits_for_pool_iq_hub/manifest.json`.

## Step 2: Restart Home Assistant

Go to **Settings → System → Restart** (top right) → **Restart Home Assistant**. A custom integration is only detected after a restart.

## Step 3: Add your devices with the share link

First, in Home Assistant go to **Settings → Devices & services → Add integration → Kits for Pool IQ Hub** once. A message appears telling you to open the share link — this also activates the share endpoint on a fresh install (Home Assistant only loads an integration's `async_setup` once it has at least one config entry, so this one click is needed the first time).

Then open the **share link** from the companion Pool IQ app in your browser:

```
http://<your-home-assistant>:8123/api/kits_for_pool_iq_hub/share?token=<thirdSession>
```

Replace `<your-home-assistant>` with your Home Assistant address (e.g. `192.168.1.10` or `homeassistant.local`) and `<thirdSession>` with the credential copied from the app.

The integration validates the credential and adds every device on your account automatically — controller hubs, chlorinators and any other Pool IQ Hub devices. You don't need to enter any email, password or device ID, and there is no manual "Add integration" form.

If the page says **"Credential expired"**, share a fresh link from the app and open it again — your existing devices and entities are kept and simply renewed. If it says **"Could not verify credential"**, check that Home Assistant has internet access.

**Added a new device to your Pool IQ account later?** Just open the **Kits for Pool IQ Hub** sidebar page, or open the share link again. Either refreshes the device list and adds any new devices automatically.

## Step 4: What you'll see

### Kits for Pool IQ Hub in the sidebar

A **Kits for Pool IQ Hub** item appears in the left sidebar. It shows:

- **Controller hub:** pool and spa temperatures, and every socket connected to the hub (pumps, lights, blowers) with an on/off toggle and an **On / Off / Auto** selector. Auto returns the socket to its timer, which is shown underneath.
- **Chlorinator:** power (On / Off / Auto), mode (Normal / Winter / Spa), output, a boost timer with countdown, the salt reading with a **Test Salt Level** button, water temperature, cell, pump, power pack and status readings, and pH dosing.

It follows the Home Assistant light or dark theme and works on phones.

![Kits for Pool IQ Hub page](docs/screenshots/panel-dark.png)

On a phone:

![Kits for Pool IQ Hub page on a phone](docs/screenshots/panel-phone.png)

To hide the sidebar item, go to **Settings → Devices & services → Kits for Pool IQ Hub → Configure** and untick **Show Kits for Pool IQ Hub in the sidebar**.

### Device page

**Settings → Devices & services → Kits for Pool IQ Hub → Pool IQ Controller** (or **Pool IQ Chlorinator**) shows the standard Home Assistant device page: socket switches under **Controls**, readings under **Sensors**, and On/Off/Auto modes under **Configuration**. Click **Add to dashboard** to put these on any dashboard.

![Device page](docs/screenshots/device-page.png)

### Entities

| Type | Examples |
|---|---|
| Switch (one per socket) | Filter Pump, Pool Light, Spa Light, Blower, Jet Pump |
| Select (one per socket) | On / Off / Auto mode |
| Sensor | Pool temperature, Spa temperature, Salt level, Chlorinator output, Cell status, Fault code |
| Binary sensor | Chlorinator pump |

Socket names come from the names set in the Pool IQ app. Sockets with the same name get the socket number added, e.g. "Blower (socket 4)". Rename anything in Home Assistant by opening the entity and clicking the settings cog.

### More than one Pool IQ device

All devices on your Pool IQ account (controller hub, chlorinator and so on) are added automatically at setup, and all appear on the same Kits for Pool IQ Hub sidebar page. If you add another device to your account later, open the **Kits for Pool IQ Hub** sidebar page once to refresh the device list and pick it up. A chlorinator gets a **Chlorinator** section with power (On / Off / Auto), mode (Normal / Winter / Spa), output for the active mode, pH dosing, boost and salt test.

## Step 5 (optional): Automations

Because each socket is a normal Home Assistant switch, you can use it in automations. For example, turn the pool light on at sunset:

```yaml
automation:
  - alias: Pool light at sunset
    triggers:
      - trigger: sun
        event: sunset
    actions:
      - action: switch.turn_on
        target:
          entity_id: switch.pool_iq_chlorinator_pool_light
```

## Troubleshooting

| Problem | Fix |
|---|---|
| HACS says "Repository structure is not compliant" | Make sure you pasted the repository URL exactly, and chose type **Integration**. |
| Kits for Pool IQ Hub doesn't appear in **Add integration** | Check the folder path is `config/custom_components/kits_for_pool_iq_hub/` and restart Home Assistant. |
| A socket is missing | Toggle that socket once in the Pool IQ app. It appears within a minute. |
| Values show "Unavailable" | The hub or the Pool IQ cloud is offline. Check the Pool IQ app. |
| Changes take a few seconds | Commands go through the Pool IQ cloud to the device. Updates normally arrive live within a second; if the live connection is down, Home Assistant polls instead. A chlorinator purges for about 15 seconds before the cell turns on. |
| Polling interval | Default is every 30 seconds, and faster for a short while after a command or during a fault. Change it under **Pool IQ → Configure**. |

For detailed logs, add this to `configuration.yaml` and restart:

```yaml
logger:
  logs:
    custom_components.kits_for_pool_iq_hub: debug
```

## Updating

Replace the `config/custom_components/kits_for_pool_iq_hub` folder with the new version (or click **Update** in Marketplace), then restart Home Assistant. Your settings and entity names are kept.

## Removing

**Settings → Devices & services → Kits for Pool IQ Hub → three-dot menu → Delete**, then delete the `config/custom_components/kits_for_pool_iq_hub` folder and restart.
