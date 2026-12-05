# Jailbroken Kindle HUD

A jailbroken **Kindle Basic (10th gen)** turned into an always-on e-ink desk HUD for a Windows gaming laptop: weather, now playing, and live PC stats.

![The HUD on the Kindle](docs/images/kindle-hud.jpg)

![Desk setup](docs/images/desk-setup.jpg)

## What it shows

- **Weather:** temperature, condition, AQI, humidity, wind, today's temperature curve, next 3 days ([Open-Meteo](https://open-meteo.com), no API key)
- **Now playing:** album art, title, artist, progress, play/pause and next (anything in Windows media controls: Spotify, YouTube in any browser, VLC…)
- **PC stats:** FPS (while a game runs), network speed, GPU and CPU usage / temp / clock / power / fan, memory
- **Kindle battery:** sideways next to the close button
- **Touch:** tap the album art or ▶ to play/pause, ⏭ for next, ✕ to go back to the Kindle home screen

| Playing | Idle / other states | Weather icons |
|---|---|---|
| ![](docs/images/render-playing.png) | ![](docs/images/render-states.png) | ![](docs/images/render-weather-icons.png) |

## How it works

```
Windows laptop (hub.py / LegionHub.exe)            Kindle (khub.sh)
  reads sensors, music, weather                       every 2 s:
  draws one 800x600 grayscale PNG   <-- Wi-Fi -->       GET /hub.png  ->  fbink draws it
  hosts its own Wi-Fi hotspot                         taps -> GET /tap?x=&y=
```

- The laptop does all the drawing; the Kindle only fetches a picture and shows it with [FBInk](https://github.com/NiLuJe/FBInk).
- The laptop hosts its own hotspot, so it works on any network (college LAN with a proxy, phone tether, home Wi-Fi).
- No picture requested for 30 s → the hub idles: ~0% CPU, ~90 MB RAM, GPU polling off.

## You need

- A Kindle on firmware **5.16.3 – 5.19.5** (this one: Kindle Basic 10th gen, 5.18.1.1.1)
- A Windows 10/11 PC with Wi-Fi, Python 3.12+
- Optional: an NVIDIA GPU (`nvidia-smi`) for GPU stats, a Lenovo Legion for CPU temp/fan

## Download

From [Releases](https://github.com/subzt/jailbroken-kindle-hud/releases/latest):

- **LegionHub.exe** – the PC app, no Python needed
- **kindle-files.zip** – copy its `documents` and `khub` folders to the Kindle's root

## Step 1 – Jailbreak the Kindle (SpiderCat)

We used **SpiderCat** by the KindleModding team. Follow the official guide: **[kindlemodding.org/jailbreaking/SpiderCat](https://kindlemodding.org/jailbreaking/SpiderCat/)**.

1. Check your model and firmware with the [Jailbreak Wizard](https://kindlemodding.org/jailbreak-wizard.html).
2. Fill the Kindle's storage first so it can't auto-update ([guide](https://kindlemodding.org/jailbreaking/prevent-auto-update/)).
3. Keep Wi-Fi **on**.
4. Put `spidercat.azw3` in the Kindle's `documents` folder (or download it in the Kindle's browser).
5. Open the SpiderCat book and wait (blank page, then scrolling text, ignore error popups).
6. The Kindle restarts – it's jailbroken.
7. Delete the filler files and any `update*.bin` files from the Kindle root.

Older firmware: [WinterBreak](https://kindlemodding.org/jailbreaking/WinterBreak/) (≤ 5.18.0.x) or [LanguageBreak](https://kindlemodding.org/jailbreaking/Legacy/LanguageBreak.html) (≤ 5.16.2.1.1).

## Step 2 – After the jailbreak

1. The jailbreak installs **KPM** (package manager, run from the search bar: `;kpm update`) and **FBInk** at `/mnt/us/libkh/bin/fbink`.
2. `.sh` files in `documents` show up as books (**scriptlets**) and run as root when opened – that's how the HUD starts.
3. Nothing else is needed. KUAL is obsolete on this stack.

## Step 3 – PC setup

```powershell
git clone https://github.com/subzt/jailbroken-kindle-hud
cd jailbroken-kindle-hud\pc
python -m pip install -r requirements.txt
```

1. Optional FPS: put [PresentMon](https://github.com/GameTechDev/PresentMon/releases) (`PresentMon-*.exe`) in `pc\tools\PresentMon\`.
2. Run `python hub.py` (or build the exe, below) and accept the admin prompt (needed for CPU temp/fan, FPS, hotspot and firewall).
3. On first run it:
   - turns on Windows **Mobile hotspot** (2.4 GHz) and prints its name and password
   - adds firewall rules for ports 8000 and 80, hotspot addresses only
   - adds one hosts-file line so the Kindle's "am I online?" check passes on networks that block it
4. Preview the screen at <http://127.0.0.1:8000/hub.png>.

Build a single exe:

```powershell
python -m PyInstaller --onefile --console --name LegionHub --collect-submodules winrt --collect-submodules pycaw --collect-submodules comtypes hub.py
```

## Step 4 – Kindle setup

1. Copy `kindle\khub.sh` and `kindle\kdash-stop.sh` into the Kindle's `documents` folder.
2. Copy the `kindle\khub` folder to the Kindle's root.
3. Eject the Kindle in Windows, then unplug it.
4. On the Kindle: Settings → Wi-Fi → join the laptop's hotspot.
5. Open the **khub** book.

## Step 5 – Use it

- **Exit:** tap ✕ (bottom right). Closing the PC app also sends the Kindle home after ~45 s.
- **Upside down / sideways:** set `ROTATE` in `hub.py` and `ROT` in `khub.sh` (90 or 270).
- **USB charging:** fine while running – it runs from internal memory.
- **Logs:** `khub.log` on the Kindle drive, `hub.log` next to the hub, <http://127.0.0.1:8000/debug>.

## Settings

| File | Setting | What |
|---|---|---|
| `hub.py` | `WEATHER_PLACE` | `""` = auto from your IP, or `"lat,lon,Name"` |
| `hub.py` | `ROTATE` | 90 / 270 |
| `hub.py` | `HOTSPOT` | `False` = don't manage the hotspot |
| `hub.py` | `IDLE_AFTER_S` | idle after this many seconds without the Kindle |
| `khub.sh` | `PC_IPS` | addresses to try (hotspot first) |
| `khub.sh` | `INTERVAL`, `FLASH_EVERY` | refresh every N s, full e-ink clean-up every N frames |

Fonts: drop Schibsted Grotesk / IBM Plex Mono `.ttf` files into `pc\fonts\` to match the design exactly; otherwise Segoe UI / Consolas.

## Troubleshooting

| Problem | Fix |
|---|---|
| Kindle asks to "sign in" to the hotspot | Run the hub as admin once (adds the hosts line), forget the network on the Kindle, join again |
| "Can't reach the PC" | Hub not running, Kindle not on the hotspot, or the hub prints "Hotspot: OFF" with the reason |
| Drops out for 10–60 s, then reconnects | Handled by the Kindle script (v17): it keeps its Wi-Fi power saving off and pins the laptop's address, so other devices joining or leaving the hotspot can't cut it off. The hub runs the hotspot as WPA2 on 2.4 GHz. On a Realtek laptop card also set **Leisure Power Save** to off (Device Manager → adapter → Advanced; registry value `LpsEn` = 0, labelled "Low") |
| Hotspot won't start | Windows needs some connection to share (Ethernet, Wi-Fi or phone) |
| Wrong album art from a browser | Browsers re-send the previous thumbnail; the hub ignores pictures it saw on another track |
| Screen shows an old version | Hold power → Restart |

## What we achieved

- Jailbroke a Kindle Basic on 5.18.1.1.1 with SpiderCat; no KUAL, no USBNetwork, no extra packages
- One-tap scriptlet launcher that pauses the Kindle UI, survives USB plug-in, and always restores the home screen
- PC renders the whole UI (Python + Pillow), dithered for 16-level e-ink, partial refreshes without flashing
- Weather + AQI + forecast, now playing with transport controls, FPS via PresentMon, GPU via nvidia-smi, CPU temp/fan via Lenovo WMI
- Laptop-hosted hotspot: works behind a college proxy; Kindle's captive-portal check answered locally
- Touch handling with debounce for a touchscreen that reports each tap twice
- Idle mode for 24/7 use: ~0% CPU and ~90 MB RAM when the Kindle isn't watching
- Off-device test harness (fake touchscreen, fake FBInk, fake PC): 47 scenarios

## Related projects and lists

- [Awesome-Kindle](https://github.com/KindleTweaks/Awesome-Kindle) – list of Kindle homebrew
- [KindleModding](https://kindlemodding.org) – jailbreaks and guides ([GitHub](https://github.com/KindleModding))
- [MobileRead – Kindle Hacks](https://wiki.mobileread.com/wiki/Kindle_Hacks_Information)
- Other Kindle dashboards: [kindle-dash](https://github.com/pascalw/kindle-dash), [Life-Dashboard](https://github.com/davidhampgonsalves/Life-Dashboard), [TRMNL on Kindle](https://trmnl.com/guides/turn-your-amazon-kindle-into-a-trmnl)

## Credits

- **SpiderCat:** released by sparklerfish; thanks to fabrissou, Penguins, ava, Marek and the KindleModding team
- **FBInk:** NiLuJe
- **Weather / AQI:** Open-Meteo
- **FPS:** Intel PresentMon

## License

[MIT](LICENSE). SpiderCat, FBInk, PresentMon and Open-Meteo are separate projects under their own terms.

## Disclaimer

Jailbreaking can void your warranty and can brick your device. You do it at your own risk. Not affiliated with Amazon, Lenovo or NVIDIA.
