# Printers and print history

**English** · [Deutsch](../de/printers.md) · [← Documentation](README.md)

![Settings with printers of three types](../screenshots/settings.png)

## Direct import from printers

PlateShelf can fetch sliced prints from your printers itself:

- **Bambu Lab** printers via FTPS from the SD card (port 990) and, where the printer
  firmware allows internal model downloads (such as the X2D), also from the printer’s
  built-in storage via port 6000, using the same access code. LAN-only mode is not required
  as long as the firmware allows file access.
  PlateShelf fetches the `.gcode.3mf` files from the main folder and the sliced projects
  from the `cache` folder, where the P1 and A1 series keep prints sent from Bambu Studio.
  The P1S needs a microSD card for this. When importing from internal storage, pre-installed
  factory demo models under `/userdata/model/bbl/` are skipped so only your own print jobs
  are added. Printers whose firmware does not allow downloading internal models (such as
  the P2S, H2C or H2D) still require an SD card or USB drive as storage target when
  sending, otherwise the print shows up in the history without a file (see below).
- **Prusa printers** via PrusaLink (MK4, MK3.9, XL, Mini, Core One). PlateShelf fetches
  the `.bgcode` and `.gcode` files from the USB drive or internal storage.
- **Klipper printers** via [Moonraker](https://moonraker.readthedocs.io), the interface
  behind Mainsail and Fluidd. This covers for example Creality K1 and K2, Sovol SV08,
  Qidi, Elegoo Neptune 4 and Voron. PlateShelf fetches the `.gcode` files from the
  printer’s G-code folder.
- **OctoPrint**, for example OctoPi on an Ender, on Anycubic printers or on a Prusa MK3.
  PlateShelf fetches the `.gcode` files from OctoPrint’s file storage.

**Set up in the interface:** Add your printers under “Settings” → “Printers for direct
import” and pick the type. Instead of the IP address you can also enter a hostname such as
`printer.local` or `mini.fritz.box`, as long as PlateShelf can resolve it (inside the Docker
container this does not always work for `.local` names).

- *Bambu Lab:* name, IP address or hostname, serial number and access code. You find these in the
  network settings on the printer.
- *Prusa (PrusaLink):* name, IP address or hostname and the PrusaLink password. You find it on the
  printer under Settings → Network → PrusaLink; the user name is `maker`. Older firmware
  that uses an API key instead: enter the key as password.
- *Klipper (Moonraker):* name and address of the printer. Without a port, PlateShelf
  uses Moonraker’s default port 7125; you can also enter a full address such as
  `http://192.0.2.21:7125`. An API key is only needed if Moonraker does not list the
  PlateShelf host under `trusted_clients`. You find the key in Mainsail or Fluidd, or
  via `http://<printer>:7125/access/api_key` from a trusted device.
- *OctoPrint:* name, address and an API key. Create the key in OctoPrint under Settings →
  Application Keys, for example named “PlateShelf”. Without a port, port 80 is used, as
  with OctoPi.

The dot in front of each printer in the settings shows every few seconds whether it is
reachable. When a printer comes back, PlateShelf fetches its files right away.


Access codes and API keys are stored but never shown again; leave the field empty when
editing to keep them. After saving, the printers are queried right away and the result
is shown next to each printer.

**Set up via `.env`:** Alternatively, define the printers numbered from 1:

```bash
PRINTER_1_NAME=P2S
PRINTER_1_IP=192.0.2.20
PRINTER_1_SERIAL=<serial number>
PRINTER_1_CODE=<access code>
PRINTER_2_TYPE=moonraker
PRINTER_2_NAME=K1
PRINTER_2_IP=192.0.2.21
PRINTER_2_API_KEY=<optional>
PRINTER_3_TYPE=prusalink
PRINTER_3_NAME=MK4S
PRINTER_3_IP=192.0.2.22
PRINTER_3_PASSWORD=<PrusaLink password>
PRINTER_4_TYPE=octoprint
PRINTER_4_NAME=Ender
PRINTER_4_IP=192.0.2.23
PRINTER_4_API_KEY=<application key>
# …
```

`PRINTER_<n>_TYPE` is `bambu` (default), `prusalink`, `moonraker` or `octoprint`. Printers set up this way appear
read-only in the settings. If a printer is set in both places, the `.env` wins.

**How it works:**

- Every `PRINTER_SYNC_INTERVAL` seconds (default 600), or immediately via “Fetch from
  printers” in the overview, PlateShelf lists the files on the printer.
- New prints are stored under `From printer/<printer name>/` in the library and grouped
  into projects by name.
- The printer always saves a project under the same name and overwrites it when a
  different plate is printed. PlateShelf therefore stores each printed plate as a file
  of its own (`…_plate_2.gcode.3mf`), so nothing gets lost. Prusa and Klipper printers
  keep their file names; a changed file replaces the previous copy.
- Each file is fetched only once. What you delete in the archive is not imported again.
- Files on the printer are only read, never changed or deleted.
- If a printer is switched off or in standby, it is simply queried again next time. Only
  a wrong access code, password or API key shows up as a warning in the overview.

## Print history

For printers set up for the direct import, PlateShelf records every print: start, end,
duration, printer and outcome (finished, cancelled, failed). Under Settings → Print
history → Printers in history you can exclude individual configured printers from
recording (direct file import and existing prints remain untouched). “History” in the top bar
lists all prints; the project page shows the prints of its files, and the overview shows
how often a project was printed. The overview can be sorted by “Recently printed” or
“Most printed” and filtered by “Printed before”, “Never printed” or “Partly printed”.

**Plates printed:** for projects with several plates, the overview shows how many of them
are printed (“3/4 plates printed”), and the project page marks each printed plate with a
check mark and “Printed (2×)”. If every plate is its own file, as with plates fetched from a
Bambu printer or G-code files, each print of that file counts; if a file holds several
plates, the plate the printer reported counts. “Partly printed” lists the projects where
plates are still missing.

A running print appears in the top bar with printer, project, progress and remaining
time, on the project's card in the overview and in the browser tab title; everything
refreshes every 15 seconds. With several prints running, the top bar shows the one that
finishes next; “+2” opens a list of all of them. If the same project prints on several
printers, its card shows for example “Printing 2× 80 % / 20 %”. Printers are queried at the
same time, so one that is switched off doesn't hold up the others.
Bambu and Prusa report the remaining time themselves, for Klipper it is estimated from the
progress so far.

- **Bambu Lab:** PlateShelf keeps an MQTT connection to the printer (port 8883, same
  access code) and learns about each print right away.
- **Klipper:** Moonraker keeps its own history, which PlateShelf reads every minute.
- **Prusa:** PrusaLink only knows the current print; PlateShelf queries it every minute
  and records it.
- **OctoPrint:** keeps no history without an extra plugin; PlateShelf queries the current
  print every minute. If it ends at 100 % it counts as finished, otherwise as cancelled.

A print is matched to the file fetched from the printer, and thus to its project. If the
file is not in the library yet, PlateShelf fetches it right away and links the print
afterwards. A finished print sets a project without status to “Printed”.

If the printer has no file to fetch, for example because it was sent to the internal
storage, the print stays in the history without a project. Export the sliced file in Bambu
Studio and upload it to PlateShelf: prints of the last 30 days are then matched to it by
project name and plate. This only happens half an hour after the start, so a file the printer
provides itself always wins. The history marks such prints with “No file” and explains this above
the list.

**Sent again under the same name:** Bambu Studio sends a project again under the same name, for
example re-sliced in another colour. If something was already printed from the file PlateShelf
fetched before, it keeps that file and stores the new one next to it as `Name (2).gcode.3mf`. Both
end up in the same project and appear as versions of the plate, each with its colour; every print
stays with the file it came from. A file nothing was printed from yet is simply replaced.

**Filament per print (Bambu Lab):** at the start of a print, the printer reports which AMS tray
(or the external spool) each filament of the sliced file uses. PlateShelf keeps material and colour
of these trays with the print, so a file printed once in white and once in black shows both: as
colour dots next to each print, and in the project's filament box under “Printed” with the weight
per colour. “For one print of all plates” below it is the filament from the files. Other printers do not
report their spools; their prints count with the filament from the file.

**Assigning by hand:** “Assign” next to a print in the history or on the project page opens a
page where you choose the file it came from (or “No file”). Suggested are files with a matching
name and files fetched from the same printer around the start. PlateShelf leaves prints assigned
by hand alone from then on.

**Notes per print:** under “Note” in the history and on the project page, you rate a
print (👍 turned out well, 👎 failed) and write down what went well or wrong, for example
“warping at one corner, use a brim next time”. The project notes describe the model, these
notes a single print.

Test prints and the like can be removed from the history with “×”, on the history page
or the project page. They no longer count, and if such a print had set the project to
“Printed” and no other finished print remains, the status is reset.

Several prints at once: on the history page, select them with the checkboxes on the left; the
checkbox in the table header selects all prints shown. “Remove from history” in the bar at the
bottom removes the selection after a confirmation. If a print has a timelapse, its video is
deleted for good along with it; the confirmation says so. The filters above the table show only the
prints of one printer or with one status, e.g. all prints of a test printer or all cancelled
ones. The page shows the newest 100 prints first; “Show more prints” loads the next ones.

Prints removed from the history do not go to the trash and cannot be brought back into the
history from the interface. PlateShelf keeps them hidden in the database so that Klipper,
OctoPrint and PrusaLink do not add them to the history again on the next poll.

The history can be switched off under “Settings” → “Print history”, e.g. if a Bambu
printer should not get an additional MQTT connection. `PRINT_HISTORY=true` or `false` in
the `.env` fixes the setting; the switch in the interface is then hidden.

**Statistics:** the “Statistics” tab on the history page lets you switch between the last
30 days, the last twelve months (default), this year and all time, showing finished prints,
print time, filament and costs, prints per day or month (finished and cancelled or failed),
costs per day or month, filament by material, filament by colour (switchable between
exact filament colours and colour families) and the success rate per printer.
Filament and costs only count finished prints.

## Print again (Bambu Lab)

A sliced plate from the library can be sent back to a Bambu printer and started: **“Print”** next
to the plate on the project page. Nothing is sliced again; the file already holds the G-code.

This is **off by default**. Switch it on in **Settings → Print history → Allow printing from
PlateShelf** (or with `PRINT_SEND=true`), and on the printer switch on **LAN-only mode** and then
**developer mode** (Settings → Network). Without developer mode the printer answers “mqtt message
verify failed” and PlateShelf shows that it refused. In this mode the printer is not connected to
the Bambu cloud (no Bambu Handy remote access, no cloud or MakerWorld prints).

1. Choose the printer (if there are several). The one the file was sliced for is preselected, and
   PlateShelf shows whether it is connected and free. If the file was sliced for a different model,
   PlateShelf warns you and only starts the print after you confirm it; models that Bambu Studio
   treats as interchangeable, such as the P1S and X1 Carbon, do not need this.
2. Check the filaments: for each filament of the plate, PlateShelf suggests the AMS slot with the
   same material and the closest colour, and points out if no slot has a similar colour. Plates
   with a single filament can also use the external spool.
3. Options: level the bed first (on by default) and record a timelapse.
4. Confirm that the bed is clear and the right build plate is in place, then **Start print**.

PlateShelf uploads the file to the SD card over the same connection the import uses and starts the
plate over MQTT. The print then appears in the history like any other, and the direct import does
not fetch the file again. If another library file already has the same name on the SD card, the
file gets a number added there, so it does not replace the other one.

- Only possible while the printer is idle, and only for admins and users (not “Read only”).
- Needs the print history (MQTT connection) to be on.
- Newer Bambu firmware only accepts start commands from other programs in **LAN mode with
  developer mode** switched on.
- Prusa, Klipper and OctoPrint are not supported yet.

## Timelapse videos (Bambu Lab)

PlateShelf can fetch finished timelapse videos from Bambu Lab printers (`/timelapse/` via FTPS)
into `.timelapses/` in the library folder and link each video to its print in the history and on
the project page.

This is **off by default**. Switch it on under **Settings → Print history → Timelapse** (or with
`TIMELAPSE_IMPORT=true`).

- **Read-only on the printer:** PlateShelf never deletes videos on the printer.
- **New prints only:** on the first sync after enabling, existing videos on the printer are
  recorded as already known so old files are not downloaded.
- **Storage limit:** an optional limit in MB removes the oldest local timelapses automatically
  when exceeded; the print history entries remain untouched.
- **Playback:** `.mp4` videos play directly in the browser; MJPEG `.avi` videos (such as from
  P1/A1 printers) play via a built-in canvas player with a download link as fallback.
