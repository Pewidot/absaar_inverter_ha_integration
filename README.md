# Absaar Inverter

[![HACS Custom](https://img.shields.io/badge/HACS-Custom-41BDF5)](https://www.hacs.xyz/docs/faq/custom_repositories/)
[![Validate](https://github.com/Pewidot/absaar_inverter_ha_integration/actions/workflows/validate.yml/badge.svg)](https://github.com/Pewidot/absaar_inverter_ha_integration/actions/workflows/validate.yml)

[![Add to HACS](https://my.home-assistant.io/badges/hacs_repository.svg)](https://my.home-assistant.io/redirect/hacs_repository/?owner=Pewidot&repository=absaar_inverter_ha_integration&category=integration)
[![Add integration](https://my.home-assistant.io/badges/config_flow_start.svg)](https://my.home-assistant.io/redirect/config_flow_start/?domain=absaar)

Home Assistant integration for Absaar inverters, with cloud and local connections.

Requires Home Assistant 2026.3 or newer. Tested with Home Assistant 2026.10.1.

| | Cloud | Local |
| --- | --- | --- |
| Connection | Absaar EMS / MINI-EMS account | Datalogger connects to Home Assistant |
| Updates | Every 2 minutes | Every 5 seconds by default |
| Account required | Yes | No |
| Internet required | Yes | No |

## Install

1. Install [HACS](https://www.hacs.xyz/docs/use/), click **Add to HACS** above and download **Absaar Inverter**.
2. Restart Home Assistant.
3. Click **Add integration** above, or open **Settings → Devices & services → Add integration → Absaar Inverter**.
4. Choose **Cloud** or **Local**.

Manual installation: copy `custom_components/absaar` into your Home Assistant `custom_components` directory, then follow steps 2–4. Setup is through the UI; YAML configuration is not supported.

### Updating to 2.4.0

- Local mode only accepts connections from your datalogger. Its address is learned from the first connection after the update, or you can set it under **Configure**.
- The datalogger's destination is only corrected automatically if **Home Assistant IP the datalogger sends to** is set. Open **Configure** once and confirm the pre-filled address.
- Cloud sensors are named after their device now, for example "Absaar Garage AC Power". Entity IDs stay the same.

### Updating from 2.2.1 or earlier

The repository folder changed from `custom_components/absaar_ems` to `custom_components/absaar` in 2.2.2. HACS can retain the old download path until Home Assistant restarts.

1. Restart Home Assistant **before** downloading the update.
2. Download the latest release in HACS, then restart Home Assistant again.

If HACS reports a missing `manifest.json` or **No content to download**, follow the same steps, even if you already uninstalled the integration. Refreshing the browser or uninstalling the integration does not reset HACS's in-memory download path.

Keep your existing Home Assistant integration entries; the domain and entity unique IDs have not changed. If you previously installed manually, remove any leftover `custom_components/absaar_ems` folder after installing the update.

## Cloud setup

Add your inverter in the Absaar EMS or MINI-EMS app first. In Home Assistant, enter your app **username (not email)** and password. Stations and inverters are discovered automatically.

If you change the app password, the integration stops polling and Home Assistant asks you to sign in again under **Settings → Devices & services**. If the cloud is only unreachable, it keeps retrying on its own.

## Local setup

Local mode has been tested with the **GT800TL**. Other models using the same datalogger protocol are unverified.

1. Reserve IP addresses for Home Assistant and the datalogger in your router.
2. Choose a **TCP listener port** (default **15444**). The datalogger must be able to reach this port on Home Assistant. For container installations, use host networking, so Home Assistant sees the datalogger's real address.
3. Enter the **Datalogger IP address**, or leave it empty to accept the first datalogger that connects. Connections from any other address are refused.
4. Optional: enter the datalogger's web address and web credentials to manage its destination automatically. **Home Assistant IP the datalogger sends to** is pre-filled with Home Assistant's address; check that the datalogger can reach it.
5. Submit. The inverter serial is learned from the first connection. After that, a datalogger reporting a different serial is refused.

For manual configuration, leave the datalogger web address empty and set its destination in its own web interface: **TCP client**, Home Assistant's IP and the chosen listener port.

Local mode redirects the datalogger away from the vendor cloud, so new readings may stop appearing in the EMS app. The integration only changes the destination address and port, sends the datalogger's other settings back exactly as it read them, and restarts it only after the change was saved. If the datalogger's settings page does not show its connection timeout, protocol and client/server mode, or shows a mode other than TCP client, nothing is written and a warning in the log names the destination to set by hand. Repeated corrections are spaced out, up to one hour apart. Without a set **Home Assistant IP the datalogger sends to**, a wrong destination is only reported in the log.

Use **Configure** on the integration entry to update the datalogger's IP address, web address, credentials or query interval later. If the datalogger gets a new IP address, the log shows which connection was refused.

## Sensors and energy

- **Both modes:** daily and lifetime energy, AC power/voltage/frequency, and PV string power/voltage/current.
- **Cloud:** AC current, inverter temperature and station totals, where reported by the device.
- **Local:** connection status and combined PV power. Daily energy is calculated from changes in the lifetime counter.

For the Energy dashboard, select the local **Total Energy** sensor or the cloud station's **Total Power Generation** sensor under solar production.

The GT800TL may power down overnight. Live local measurements become unavailable; the lifetime counter retains its last reading. If local data stays unavailable during daylight, check the datalogger destination, IP reservation and TCP port.

[Report an issue](https://github.com/Pewidot/absaar_inverter_ha_integration/issues) with your connection mode, inverter model and relevant logs. Remove credentials, tokens and serial numbers before sharing logs.
