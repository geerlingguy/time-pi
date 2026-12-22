# PPS Analyzer Logger

A Raspberry Pi that continuously logs a [NetTimeLogic Universal PPS Analyzer](https://www.nettimelogic.com/tools-pps-analyzer.php) and serves a dashboard with offset history, ADEV/MDEV/TDEV, and statistics. It replaces NetTimeLogic's desktop app for long-running measurements.

<p align="center"><img alt="PPS Analyzer dashboard" src="/resources/pps-analyzer-dashboard.png" height="auto" width="500"></p>

## Hardware

- Raspberry Pi 4 or 5 (wired Ethernet preferred)
- NetTimeLogic PPS Analyzer (Digilent Arty board with the PPS shield and NetTimeLogic's bitstream), connected over either:
  - **Ethernet** (Arty A7 only): plain UDP on port 48879 (`0xBEEF`) to the analyzer's IP. It can go through a switch, but keep the Pi and the analyzer on the same subnet. The analyzer's default IP is `192.168.1.128`; if your LAN uses a different subnet, either [change the analyzer's IP](#changing-the-analyzers-ip), or give the Pi a second address on its subnet:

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

The playbook applies [`geerlingguy.security`](https://github.com/geerlingguy/ansible-role-security) and [`geerlingguy.firewall`](https://github.com/geerlingguy/ansible-role-firewall), with only SSH and the dashboard port open, and without automatic reboots, so updates don't interrupt logging. [`geerlingguy.ntp`](https://github.com/geerlingguy/ansible-role-ntp) sets up chrony to sync the Pi's clock to `pps_analyzer_ntp_servers` (the Time Pi by default, with `time.apple.com` and `1.pool.ntp.org` as backups; the Time Pi must allow the Pi in its `chrony_allow`), and sets the timezone to UTC. It then installs the logger as the `pps-analyzer` systemd service.

To change the default input names, cable delays, or the connection, edit `config.yml` and rerun the playbook.

## Dashboard

All eight inputs and the reference are logged, whether or not anything is plugged in.

- **Tiles:** each input's latest offset, with its mean and σ over the selected range.
- **Offset from reference:** mean per point, with the min/max shaded, over 1h to 30d. Rare, brief spikes run off the edge, marked with an arrow and the peak value, so they don't flatten the rest. Click a name in the legend to hide it.
- **Stability:** overlapping ADEV, MDEV and TDEV from the 1 s phase data, at τ = 1, 2, 5, 10, … s, up to a fifth of the data in the range. Gaps only drop the terms they overlap. Points with fewer than 10 independent averages (about n / τ) are drawn dashed with hollow markers, since they'll still move as data builds up.
- **Statistics:** mean, σ, min, max, peak-to-peak, coverage, and missed pulses (from the analyzer's event counters) per input, plus a suggested delay: the delay that would bring the input's mean offset over the selected range to zero, ± its TDEV at the longest τ. It's highlighted when it differs from the current delay by more than that (after 10 minutes of data). It assumes the input should line up with the reference, so don't apply it to a source with a real offset you want to measure.
- **Configuration** (the ⚙ box, click to expand): show or hide each input, and change its name and color. These are saved in your browser only, and don't change what's logged. The offsets (cable delays) shown there are set in `config.yml`.
- **Refresh** (at the bottom): how often the page updates, every 2 s by default, or off. Saved in your browser.
- **Download SVG | PNG | CSV** (on each chart): the chart as an image, with its title and legend. The offset chart's CSV is the raw per-second offsets for the selected range, in the same format as NetTimeLogic's app logs (`;`-separated, `-` for no pulse), with UTC timestamps. It drops into [Clock Stability Lab](https://github.com/geerlingguy/random) or other tools that read those logs. The stability chart's CSV has one row per τ and a column per shown input.

The JSON behind it is at `/api/status`, `/api/history?range=24h`, and `/api/stability?range=24h` (ranges: `1h`, `6h`, `24h`, `7d`, `30d`); the raw CSV is at `/api/csv?range=24h`.

## How offsets are calculated

The analyzer timestamps each PPS edge against its own clock, which it synchronizes to the reference input. Every second, the logger:

1. Subtracts each input's `delay` (in ns) from its timestamp.
2. Stores each input's offset from the reference's pulse in that same second, like NetTimeLogic's app does by default (its "Compensate Values" setting). Positive means the input's pulse comes after the reference's.
3. Stores the reference's own offset from the analyzer's clock, as a check on the analyzer's sync. It's shown as "(analyzer sync)".

If the reference pulse is missing for a second, the inputs aren't stored for that second.

The logger polls each input's timestamp-ready flag 5 times a second, and timestamps rows with the Pi's clock, rounded to the second (the analyzer's own seconds count isn't UTC). At boot, the service waits for chrony to sync the clock first (`chrony-wait.service`), and the first 10 seconds after each connection to the analyzer are dropped, so restarts don't leave stray samples. Check the Pi's sync with `chronyc tracking`.

## Data

Samples are kept in SQLite at `/var/lib/pps-analyzer/pps-analyzer.db`, one row per second, for `pps_analyzer_retention_days`. To start over:

```
sudo systemctl stop pps-analyzer
sudo rm -f /var/lib/pps-analyzer/pps-analyzer.db{,-wal,-shm}
sudo systemctl start pps-analyzer
```

Check the logger with `journalctl -u pps-analyzer -f`, and the Pi's clock sync with `sudo chronyc tracking` or [chronytop](https://github.com/geerlingguy/chronytop) (`sudo chronytop`; the playbook installs the latest stable release, or set `chronytop_install: false` to skip it).

## Changing the analyzer's IP

The analyzer reads its IP and MAC from the EEPROM on its shield at power-on, and falls back to `192.168.1.128` (MAC `4e:54:4c:10:00:00`) if it's blank. There's no netmask or gateway setting, so keep it on the same subnet as the logger.

`pps_analyzer_set_ip.py` writes the EEPROM the same way the "Write MAC + IP" button on the Calibrate tab of NetTimeLogic's app does. **It's untested on real hardware**: try it when you can recover with NetTimeLogic's app (USB or a direct cable), before relying on it.

On the Pi, stop the logger first (only one program can talk to the analyzer), and make sure the Pi can reach the analyzer's current IP (e.g. with the second address above). Then, to move the analyzer from `192.168.1.128` to `10.0.2.90`:

```
sudo systemctl stop pps-analyzer
cd /opt/pps-analyzer
python3 pps_analyzer_set_ip.py udp:192.168.1.128             # shows the current MAC and IP
python3 pps_analyzer_set_ip.py udp:192.168.1.128 10.0.2.90   # writes the new IP and reads it back
```

Over USB, use `serial:/dev/serial/by-id/...-if01-port0` instead of `udp:...`. If the stored MAC is blank, the script also writes the default MAC, so the analyzer doesn't come up with `ff:ff:ff:ff:ff:ff`; pass `--mac` to set a different one (e.g. if you have more than one analyzer).

Then power-cycle the analyzer, set `pps_analyzer_connection: udp:10.0.2.90` in `config.yml`, and rerun the playbook (which starts the logger again).

## Credits

The register map and command protocol come from NetTimeLogic's open source [UniversalPpsAnalyzer](https://github.com/NetTimeLogic-OpenSource/UniversalPpsAnalyzer) (LGPL), particularly `Tools/PpsAnalyzerPython.py` (Copyright (c) 2020 NetTimeLogic GmbH, by Martin Burri and Sven Meier) and the app's PPS tab. This logger is licensed GPLv3 or later, like the rest of this repository.
