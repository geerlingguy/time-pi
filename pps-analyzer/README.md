# PPS Analyzer Logger

A Raspberry Pi that continuously logs a [NetTimeLogic Universal PPS Analyzer](https://www.nettimelogic.com/tools-pps-analyzer.php) and serves a dashboard with offset history, ADEV/MDEV/TDEV, and statistics. It replaces NetTimeLogic's desktop app for long-running measurements.

## Hardware

- Raspberry Pi 4 or 5 (wired Ethernet preferred)
- NetTimeLogic PPS Analyzer (Digilent Arty board with the PPS shield and NetTimeLogic's bitstream), connected over either:
  - **Ethernet** (Arty A7 only): plain UDP on port 48879 (`0xBEEF`) to the analyzer's IP. It can go through a switch, but keep the Pi and the analyzer on the same subnet. The analyzer's default IP is `192.168.1.128`; if your LAN uses a different subnet, either set the analyzer's IP in NetTimeLogic's app, or give the Pi a second address on its subnet:

    ```
    sudo nmcli connection modify "Wired connection 1" +ipv4.addresses 192.168.1.2/24
    sudo nmcli connection up "Wired connection 1"
    ```

  - **USB** (the Arty's micro USB port): the UART is the FTDI chip's second interface, usually `/dev/ttyUSB1`. Use its `/dev/serial/by-id/...-if01-port0` path so it survives renumbering. The logger tries 1000000, 500000, 460800 and 115200 baud, like NetTimeLogic's app.

Only one program can talk to the analyzer at a time, so close NetTimeLogic's app before starting the logger.

## Install

1. Flash Raspberry Pi OS Lite (64-bit, Trixie) with Raspberry Pi Imager, setting the hostname, user, and SSH key.
2. In this directory, copy `example.hosts.ini` to `hosts.ini`, and `example.config.yml` to `config.yml`. Set the connection, and the default names and cable delays for the inputs, in `config.yml`.
3. Install the required roles and run the playbook:

   ```
   ansible-galaxy role install -r requirements.yml
   ansible-playbook main.yml
   ```

4. Open `http://pps-pi.mmoffice.net/` (or your Pi's hostname).

The playbook applies [`geerlingguy.security`](https://github.com/geerlingguy/ansible-role-security) and [`geerlingguy.firewall`](https://github.com/geerlingguy/ansible-role-firewall), with only SSH and the dashboard port open, and without automatic reboots, so updates don't interrupt logging. It then installs the logger as the `pps-analyzer` systemd service.

To change the default input names, cable delays, or the connection, edit `config.yml` and rerun the playbook.

## Dashboard

All eight inputs and the reference are logged, whether or not anything is plugged in.

- **Tiles:** each input's latest offset, with its mean and σ over the selected range.
- **Offset from reference:** mean per point, with the min/max shaded, over 1h to 30d. Click a name in the legend to hide it.
- **Stability:** overlapping ADEV, MDEV and TDEV from the 1 s phase data, at τ = 1, 2, 5, 10, … s, up to a fifth of the data in the range. Gaps only drop the terms they overlap.
- **Statistics:** mean, σ, min, max, peak-to-peak, coverage, and missed pulses (from the analyzer's event counters) per input.
- **Configuration** (the ⚙ section): show or hide each input, and change its name and color. These are saved in your browser only, and don't change what's logged. The offsets (cable delays) shown there are set in `config.yml`.
- **Download CSV:** the raw per-second offsets for the selected range, in the same format as NetTimeLogic's app logs (`;`-separated, `-` for no pulse), with UTC timestamps. It drops into [Clock Stability Lab](https://github.com/geerlingguy/random) or other tools that read those logs.

The JSON behind it is at `/api/status`, `/api/history?range=24h`, and `/api/stability?range=24h` (ranges: `1h`, `6h`, `24h`, `7d`, `30d`); the CSV is at `/api/csv?range=24h`.

## How offsets are calculated

The analyzer timestamps each PPS edge against its own clock, which it synchronizes to the reference input. Every second, the logger:

1. Subtracts each input's `delay` (in ns) from its timestamp.
2. Stores each input's offset from the reference's pulse in that same second, like NetTimeLogic's app does by default (its "Compensate Values" setting). Positive means the input's pulse comes after the reference's.
3. Stores the reference's own offset from the analyzer's clock, as a check on the analyzer's sync. It's shown as "(analyzer sync)".

If the reference pulse is missing for a second, the inputs aren't stored for that second.

The logger polls each input's timestamp-ready flag 5 times a second, and timestamps rows with the Pi's clock, rounded to the second (the analyzer's own seconds count isn't UTC).

## Data

Samples are kept in SQLite at `/var/lib/pps-analyzer/pps-analyzer.db`, one row per second, for `pps_analyzer_retention_days`. To start over:

```
sudo systemctl stop pps-analyzer
sudo rm -f /var/lib/pps-analyzer/pps-analyzer.db{,-wal,-shm}
sudo systemctl start pps-analyzer
```

Check the logger with `journalctl -u pps-analyzer -f`.

## Credits

The register map and command protocol come from NetTimeLogic's open source [UniversalPpsAnalyzer](https://github.com/NetTimeLogic-OpenSource/UniversalPpsAnalyzer) (LGPL), particularly `Tools/PpsAnalyzerPython.py` (Copyright (c) 2020 NetTimeLogic GmbH, by Martin Burri and Sven Meier) and the app's PPS tab. This logger is licensed GPLv3 or later, like the rest of this repository.
