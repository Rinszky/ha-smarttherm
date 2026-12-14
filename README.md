# SmartTherm for Home Assistant

[![hacs_badge](https://img.shields.io/badge/HACS-Custom-41BDF5.svg)](https://github.com/hacs/integration)
![Version](https://img.shields.io/badge/version-1.1.0-blue.svg)

A custom integration for Home Assistant to control SmartTherm (OCStat / `HF-LPD100E`) Wi-Fi thermostats with **local LAN control** and optional HTTPS cloud fallback.

## Features

- **Local LAN Control (TCP 8805 + UDP 48899 Discovery):** Automatically discovers `HF-LPD100E` OCStat thermostats on your LAN and provisions their secondary socket (`AT+SOCKB`) for real-time local updates and instant commands—even when the cloud is offline.
- **3 Connection Modes (Configurable via UI):**
  - `Hybrid (Local TCP + Cloud)` — Uses local TCP first with HTTPS cloud fallback.
  - `Local Only (TCP 8805)` — 100% local, zero cloud traffic (no account credentials required).
  - `Cloud Only (OCStat API)` — HTTPS cloud API only.
- **Full Climate Control:** Target temperature (`0.5 °C` step), HVAC mode (`Heat` / `Off`), and preset modes (`Scheduled`, `Manual`, `Off`, `Hold`).
- **Re-authentication & Error Handling:** Uses HTTPS for all cloud requests, supports HA reauth flow on expired tokens, and never exposes tokens in entity attributes.

## Installation

### Method 1: HACS (Recommended)

1. Open **HACS** in your Home Assistant instance.
2. Click the three dots in the top right corner and select **Custom repositories**.
3. Paste the URL of this repository: `https://github.com/Rinszky/ha-smarttherm`
4. Select **Integration** as the category and click **Add**.
5. Search for **SmartTherm**, click **Download**, and restart Home Assistant.

### Method 2: Manual Installation

1. Download the latest release.
2. Copy `custom_components/smarttherm` into your Home Assistant `custom_components/` directory.
3. Restart Home Assistant.

## Configuration

1. Go to **Settings** → **Devices & Services** → **Add Integration** → **SmartTherm**.
2. Choose your preferred connection mode (`Hybrid`, `Local Only`, or `Cloud Only`).
3. For `Hybrid` or `Cloud Only`, enter your SmartTherm app email and password.
4. You can switch modes anytime under **Configure** on the integration card.
