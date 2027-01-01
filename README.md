# Verse Panel

A touch panel for Star Citizen on an Android tablet: live ship, flight and mission data, and keys
that act in the game when you touch them. It is made for a sim pit and meant to be changed.

This project is unofficial and independent. It is neither endorsed nor supported by Roberts Space
Industries or Cloud Imperium Games.

## How it works

```
Star Citizen --telemetry--> StarDeck plugin <--> verse_panel.py <--USB or Wi-Fi--> tablet browser
```

`verse_panel.py` runs on the gaming PC. It starts Cloud Imperium's StarDeck plugin, which reads the
game's official telemetry and draws the keys, and shows those keys on a web page on the tablet.

## Files

| File | What it is |
|---|---|
| `verse_panel.py` | The PC side. Python 3.9 or later, no other packages. |
| `pages/tablet.html` | What the tablet shows. Edit it, then reload the page. |
| `pages/editor.html` | The key editor, on the PC at `http://localhost:8420/edit`. |
| `pages/pair.html` | Asks for the pairing code on Wi-Fi. |
| `Start Verse Panel.bat` | Starts it with live game data, over USB. |
| `Start Verse Panel on Wi-Fi.bat` | The same without the cable. See [Use it on Wi-Fi](#use-it-on-wi-fi). |
| `Try with demo data.bat` | Starts it with made-up data. Nothing is sent to the game. |
| `test_verse_panel.py` | Quick checks: `python -m unittest` |

`tablet.html` must work in the tablet's old browser. It was checked in Chrome 63 and 70, so avoid
newer JavaScript (`??`, `?.`, object spread) and CSS (`inset`, `gap` in flex boxes).

## Two folders that are not in this repository

Put both next to `verse_panel.py`:

1. `com.cloudimperiumgames.stardeck.sdPlugin`: the built StarDeck plugin. Its licence says to keep
   its icons out of repositories. Copy the folder from a working Verse Panel, or build it from
   [cig-oss/sc-stardeck-plugin](https://github.com/cig-oss/sc-stardeck-plugin) (v1.0.1 was used).
2. `platform-tools`, for USB: Google's
   [SDK Platform-Tools for Windows](https://developer.android.com/tools/releases/platform-tools).

## Set up

1. On the tablet, turn on Developer options, USB debugging and Stay awake.
2. In Star Citizen, open Options > Comms, FOIP, VR & Head Tracking and scroll to the end. Set "Game
   Telemetry" to Yes. For keys that control the ship, also set "Game Telemetry Actions" to Yes.
3. Plug in the tablet and double-click `Start Verse Panel.bat`.

## Use it on Wi-Fi

1. Put the tablet on the same home network as the PC. The PC itself can be on a network cable.
2. Close the Verse Panel window if one is open, then double-click `Start Verse Panel on Wi-Fi.bat`.
   The first time, Windows may ask about Python and networks. Allow it on private networks.
3. In Chrome on the tablet, open the address that the window shows, such as
   `http://192.168.1.20:8420`. Type the pairing code from the window. The tablet asks for it only
   once. Then bookmark the page.

If the page does not open, leave the window open: after 90 seconds it lists what to check. Your
router may give the PC a new address one day. Then open the new address from the window and pair
again, or reserve the PC's address in the router's settings to prevent it.

Keeping the screen on: "Stay awake" works only while the tablet is charging. With no charger, raise
the tablet's screen timeout, or open the address in Fully Kiosk Browser, which can keep the screen on.

## Your data

Telemetry stays on the PC and the tablet. A key sends an action to the game only when you touch it.
On Wi-Fi the link is not encrypted, so use it only at home. The plugin can keep the game's telemetry
passphrase in `settings.json`, so Git ignores that file. Never commit it. To remove everything,
delete the folder. For questions or problems, use this repository's issues.

## Licence

Adapted from `deckview` in Cloud Imperium Games' sc-stardeck-plugin, under the Star Citizen
Developer Terms and Licence in [LICENSE](LICENSE): free, non-commercial Star Citizen use only.
Changes: rewritten in Python, a tablet page over USB or Wi-Fi, pairing by code, saved settings, an
unplug reminder, and live game data by default. See also [TRADEMARKS.md](TRADEMARKS.md).
