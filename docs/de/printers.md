# Drucker und Druckverlauf

[English](../en/printers.md) · **Deutsch** · [← Dokumentation](README.md)

![Einstellungen mit Druckern dreier Typen](../screenshots/settings.png)

## Direktimport von Druckern

PlateShelf kann geslicte Drucke selbst von deinen Druckern holen:

- **Bambu Lab** per FTPS von der SD-Karte (Port 990) sowie – bei Modellen, deren Firmware
  den Download interner Modelle erlaubt (etwa X2D) – auch aus dem internen Speicher über
  Port 6000, mit demselben Zugangscode. Der LAN-only-Modus ist dafür nicht nötig, sofern
  die Firmware den Dateizugriff erlaubt.
  PlateShelf holt die `.gcode.3mf`-Dateien aus dem Hauptverzeichnis und die geslicten
  Projekte aus dem Ordner `cache`, in dem die P1- und A1-Serie Drucke aus Bambu Studio
  ablegt. Der P1S braucht dafür eine microSD-Karte. Beim Import aus dem internen Speicher
  werden vorinstallierte Werk-Demomodelle unter `/userdata/model/bbl/` bewusst ausgelassen,
  damit nur eigene Druckjobs in der Bibliothek landen. Drucker, deren Firmware den Abruf
  aus dem internen Speicher nicht freigibt (etwa P2S, H2C oder H2D), brauchen beim Senden
  weiterhin SD-Karte bzw. USB-Stick als Speicherziel – sonst steht der Druck ohne Datei im
  Verlauf (siehe unten).
- **Prusa-Drucker** über PrusaLink (MK4, MK3.9, XL, Mini, Core One). PlateShelf holt
  die `.bgcode`- und `.gcode`-Dateien vom USB-Stick oder internen Speicher.
- **Klipper-Drucker** über [Moonraker](https://moonraker.readthedocs.io), die
  Schnittstelle hinter Mainsail und Fluidd. Dazu gehören etwa Creality K1 und K2,
  Sovol SV08, Qidi, Elegoo Neptune 4 und Voron. PlateShelf holt die `.gcode`-Dateien
  aus dem G-Code-Ordner des Druckers.
- **OctoPrint**, etwa OctoPi am Ender, an Anycubic-Druckern oder an der Prusa MK3.
  PlateShelf holt die `.gcode`-Dateien aus dem Dateispeicher von OctoPrint.

**Einrichten in der Oberfläche:** Trage deine Drucker unter „Einstellungen“ →
„Drucker für den Direktimport“ ein und wähle den Typ. Statt der IP-Adresse geht auch ein
Hostname wie `drucker.local` oder `mini.fritz.box`, sofern PlateShelf ihn auflösen kann
(im Docker-Container nicht immer bei `.local`-Namen).

- *Bambu Lab:* Name, IP-Adresse oder Hostname, Seriennummer und Zugangscode. Die Angaben findest du
  am Drucker in den Netzwerkeinstellungen.
- *Prusa (PrusaLink):* Name, IP-Adresse oder Hostname und das PrusaLink-Passwort. Du findest es am
  Drucker unter Einstellungen → Netzwerk → PrusaLink, der Benutzername ist `maker`.
  Ältere Firmware nutzt stattdessen einen API-Schlüssel: Trag ihn als Passwort ein.
- *Klipper (Moonraker):* Name und Adresse des Druckers. Ohne Portangabe nutzt
  PlateShelf den Moonraker-Standardport 7125; du kannst auch eine vollständige Adresse
  wie `http://192.0.2.21:7125` eintragen. Einen API-Schlüssel brauchst du nur, wenn
  Moonraker den PlateShelf-Rechner nicht unter `trusted_clients` führt. Den Schlüssel
  findest du in Mainsail oder Fluidd oder von einem vertrauenswürdigen Gerät aus unter
  `http://<drucker>:7125/access/api_key`.
- *OctoPrint:* Name, Adresse und ein API-Schlüssel. Den Schlüssel legst du in OctoPrint
  unter Einstellungen → Application Keys an, etwa mit dem Namen „PlateShelf“. Ohne
  Portangabe gilt Port 80, wie bei OctoPi.

Der Punkt vor jedem Drucker in den Einstellungen zeigt alle paar Sekunden, ob er
erreichbar ist. Kommt ein Drucker wieder, holt PlateShelf seine Dateien sofort.


Zugangscodes und API-Schlüssel werden gespeichert, aber nie wieder angezeigt; lässt du
das Feld beim Ändern leer, bleiben sie erhalten. Nach dem Speichern werden die Drucker
sofort abgefragt, das Ergebnis steht bei jedem Drucker.

**Einrichten über die `.env`:** Alternativ gibst du die Drucker durchnummeriert ab 1 vor:

```bash
PRINTER_1_NAME=P2S
PRINTER_1_IP=192.0.2.20
PRINTER_1_SERIAL=<Seriennummer>
PRINTER_1_CODE=<Zugangscode>
PRINTER_2_TYPE=moonraker
PRINTER_2_NAME=K1
PRINTER_2_IP=192.0.2.21
PRINTER_2_API_KEY=<optional>
PRINTER_3_TYPE=prusalink
PRINTER_3_NAME=MK4S
PRINTER_3_IP=192.0.2.22
PRINTER_3_PASSWORD=<PrusaLink-Passwort>
PRINTER_4_TYPE=octoprint
PRINTER_4_NAME=Ender
PRINTER_4_IP=192.0.2.23
PRINTER_4_API_KEY=<Application Key>
# …
```

`PRINTER_<n>_TYPE` ist `bambu` (Standard), `prusalink`, `moonraker` oder `octoprint`. So eingerichtete Drucker
erscheinen in den Einstellungen schreibgeschützt. Ist ein Drucker an beiden Stellen
eingetragen, hat die `.env` Vorrang.

**Ablauf:**

- Alle `PRINTER_SYNC_INTERVAL` Sekunden (Standard 600) oder sofort über „Von Druckern
  holen“ in der Übersicht fragt PlateShelf die Dateien auf dem Drucker ab.
- Neue Drucke landen unter `From printer/<Druckername>/` in der Bibliothek und werden
  über ihren Namen zu Projekten zusammengefasst.
- Der Drucker speichert ein Projekt immer unter demselben Namen und überschreibt es,
  wenn eine andere Platte gedruckt wird. PlateShelf legt deshalb jede gedruckte
  Platte als eigene Datei ab (`…_plate_2.gcode.3mf`), so geht nichts verloren.
  Bei Prusa- und Klipper-Druckern bleibt der Dateiname erhalten; eine geänderte Datei
  ersetzt die bisherige Kopie.
- Jede Datei wird nur einmal geholt. Was du im Archiv löschst, wird nicht erneut
  importiert.
- Die Dateien auf dem Drucker werden nur gelesen, nie verändert oder gelöscht.
- Ist ein Drucker ausgeschaltet oder im Standby, wird er beim nächsten Durchlauf erneut
  abgefragt. Nur ein falscher Zugangscode, ein falsches Passwort oder ein falscher
  API-Schlüssel erscheint in der Übersicht als Warnung.

## Druckverlauf

Für die Drucker aus dem Direktimport schreibt PlateShelf jeden Druck mit: Start, Ende,
Dauer, Drucker und Ausgang (fertig, abgebrochen, fehlgeschlagen). Unter Einstellungen →
Druckverlauf → Drucker im Verlauf lassen sich einzelne eingerichtete Drucker aus der
Aufzeichnung herausnehmen (Datei-Direktimport und bereits gespeicherte Drucke laufen bzw.
bleiben unverändert). „Verlauf“ in der
Titelleiste zeigt alle Drucke, die Projektseite die Drucke ihrer Dateien, die Übersicht,
wie oft ein Projekt gedruckt wurde. Die Übersicht lässt sich nach „Zuletzt gedruckt“ oder
„Am häufigsten gedruckt“ sortieren und nach „Schon gedruckt“, „Noch nie gedruckt“ oder
„Teilweise gedruckt“ filtern.

**Gedruckte Platten:** Bei Projekten mit mehreren Platten zeigt die Übersicht, wie viele davon
gedruckt sind („3/4 Platten gedruckt“), und die Projektseite markiert jede gedruckte Platte mit
einem Haken und „Gedruckt (2×)“. Ist jede Platte eine eigene Datei, wie bei vom Bambu-Drucker
geholten Platten oder G-Code-Dateien, zählt jeder Druck dieser Datei; enthält eine Datei
mehrere Platten, zählt die Platte, die der Drucker gemeldet hat. „Teilweise gedruckt“ zeigt die
Projekte, bei denen noch Platten fehlen.

Ein laufender Druck erscheint in der Titelleiste mit Drucker, Projekt, Fortschritt und
Restzeit sowie auf der Karte des Projekts in der Übersicht und im Titel des Browser-Tabs;
alles frischt sich alle 15 Sekunden auf. Laufen mehrere Drucke, zeigt die Titelleiste den,
der als Nächstes fertig wird; „+2“ klappt die Liste aller Drucke auf. Druckt dasselbe
Projekt auf mehreren Druckern, steht auf der Karte zum Beispiel „Druckt 2× 80 % / 20 %“.
Die Drucker werden gleichzeitig abgefragt, ein ausgeschalteter hält die anderen nicht auf. Bambu und Prusa melden die Restzeit selbst, bei Klipper wird sie aus
dem bisherigen Fortschritt geschätzt.

- **Bambu Lab:** PlateShelf hält eine MQTT-Verbindung zum Drucker (Port 8883, derselbe
  Zugangscode) und erfährt so sofort von jedem Druck.
- **Klipper:** Moonraker führt selbst einen Verlauf, den PlateShelf jede Minute abruft.
- **Prusa:** PrusaLink kennt nur den aktuellen Druck; PlateShelf fragt ihn jede Minute ab
  und schreibt ihn mit.
- **OctoPrint:** führt ohne Zusatz-Plugin keinen Verlauf; PlateShelf fragt den aktuellen
  Druck jede Minute ab. Endet er bei 100 %, gilt er als fertig, sonst als abgebrochen.

Ein Druck wird der vom Drucker geholten Datei zugeordnet und damit ihrem Projekt. Liegt
die Datei noch nicht in der Bibliothek, holt PlateShelf sie sofort und ordnet den Druck
danach zu. Ein fertiger Druck setzt ein Projekt ohne Status auf „Gedruckt“.

Hat der Drucker keine Datei zum Holen, etwa weil sie im internen Speicher liegt, bleibt der
Druck ohne Projekt im Verlauf. Exportier die geslicte Datei in Bambu Studio und lade sie in
PlateShelf hoch: Drucke der letzten 30 Tage werden ihr dann über Projektname und Platte
zugeordnet. Das passiert erst eine halbe Stunde nach dem Start, damit eine Datei, die der
Drucker selbst bereitstellt, immer Vorrang hat. Der Verlauf markiert solche Drucke mit „Keine
Datei“ und erklärt das über der Liste.

**Erneut unter gleichem Namen gesendet:** Bambu Studio schickt ein Projekt erneut unter demselben
Namen, etwa in einer anderen Farbe neu geslict. Wurde aus der vorher geholten Datei schon gedruckt,
behält PlateShelf sie und legt die neue daneben als `Name (2).gcode.3mf` ab. Beide landen im selben
Projekt und erscheinen als Fassungen der Platte, jeweils mit ihrer Farbe; jeder Druck bleibt bei der
Datei, aus der er stammt. Eine Datei, aus der noch nichts gedruckt wurde, wird einfach ersetzt.

**Filament je Druck (Bambu Lab):** Beim Start eines Drucks meldet der Drucker, welche AMS-Spule
(oder die externe Spule) jedes Filament der geslicten Datei nutzt. PlateShelf merkt sich Material
und Farbe dieser Spulen beim Druck. Eine Datei, die einmal in Weiß und einmal in Schwarz gedruckt
wurde, zeigt deshalb beides: als Farbpunkte neben jedem Druck und im Filament-Kasten des Projekts
unter „Gedruckt“ mit dem Gewicht je Farbe. „Für einen Druck aller Platten“ darunter ist das Filament
aus den Dateien. Andere Drucker melden ihre Spulen nicht; ihre Drucke zählen mit dem Filament aus
der Datei.

**Von Hand zuordnen:** „Zuordnen“ neben einem Druck im Verlauf oder auf der Projektseite öffnet
eine Seite, auf der du die Datei wählst, aus der er stammt (oder „Keine Datei“). Vorgeschlagen
werden Dateien mit passendem Namen und Dateien, die rund um den Start vom selben Drucker geholt
wurden. Von Hand zugeordnete Drucke ändert PlateShelf danach nicht mehr von selbst.

**Notizen pro Druck:** Unter „Notiz“ im Verlauf und auf der Projektseite bewertest du einen
Druck (👍 gelungen, 👎 misslungen) und hältst fest, was gut oder schief lief, etwa „Warping
an einer Ecke, nächstes Mal mit Brim“. Die Projektnotizen beschreiben das Modell, diese
Notizen einen einzelnen Druck.

Testdrucke und Ähnliches entfernst du mit „×“ aus dem Verlauf, auf der Verlaufsseite
oder der Projektseite. Sie zählen dann nicht mehr mit; hatte so ein Druck das Projekt
auf „Gedruckt“ gesetzt und bleibt kein anderer fertiger Druck übrig, wird der Status
zurückgesetzt.

Mehrere Drucke auf einmal: Auf der Verlaufsseite wählst du sie mit den Kästchen links aus,
das Kästchen im Tabellenkopf wählt alle angezeigten Drucke. „Aus dem Verlauf entfernen“ in
der Leiste unten entfernt die Auswahl nach einer Rückfrage. Gehört zu einem Druck ein
Zeitraffer, wird das Video dabei endgültig gelöscht; die Rückfrage weist darauf hin. Mit den Filtern über der Tabelle
zeigst du nur die Drucke eines Druckers oder mit einem Status, etwa alle Drucke eines
Testdruckers oder alle abgebrochenen. Die Seite zeigt zuerst die neuesten 100 Drucke,
„Weitere Drucke anzeigen“ lädt die nächsten.

Aus dem Verlauf entfernte Drucke landen nicht im Papierkorb und lassen sich in der Oberfläche
nicht wieder in den Verlauf holen. PlateShelf behält sie unsichtbar in der Datenbank, damit
Klipper, OctoPrint und PrusaLink sie bei der nächsten Abfrage nicht neu in den Verlauf
eintragen.

Abschalten lässt sich der Verlauf unter „Einstellungen“ → „Druckverlauf“, etwa wenn ein
Bambu-Drucker keine zusätzliche MQTT-Verbindung bekommen soll. `PRINT_HISTORY=true` oder
`false` in der `.env` legt die Einstellung fest; der Schalter in der Oberfläche
entfällt dann.

**Statistik:** Der Reiter „Statistik“ auf der Verlaufsseite lässt sich zwischen 30 Tagen,
den letzten zwölf Monaten (Standard), diesem Jahr und dem gesamten Verlauf umschalten und
zeigt fertige Drucke, Druckzeit, Filament und Kosten, Drucke pro Tag bzw. Monat (fertig sowie
abgebrochen oder fehlgeschlagen), Kosten pro Tag bzw. Monat, Filament nach Material, Filament nach
Farbe (umschaltbar zwischen exakten Filamentfarben und Farbfamilien) und die
Erfolgsquote je Drucker. Filament und Kosten zählen nur fertige Drucke.

## Erneut drucken (Bambu Lab)

Eine geslicte Platte aus der Bibliothek lässt sich wieder an einen Bambu-Drucker schicken und
starten: **„Drucken“** neben der Platte auf der Projektseite. Neu gesliced wird dabei nichts, die
Datei enthält den G-Code schon.

Das ist **standardmäßig aus**. Einschalten unter **Einstellungen → Druckverlauf → Drucken aus
PlateShelf erlauben** (oder mit `PRINT_SEND=true`), und am Drucker den **LAN-Only-Modus** und danach
den **Entwicklermodus** einschalten (Einstellungen → Netzwerk). Ohne Entwicklermodus antwortet der
Drucker „mqtt message verify failed“, und PlateShelf zeigt an, dass er abgelehnt hat. In diesem
Modus ist der Drucker nicht mit der Bambu-Cloud verbunden (kein Fernzugriff über Bambu Handy, keine
Cloud- oder MakerWorld-Drucke).

1. Drucker wählen (bei mehreren). Vorausgewählt ist der, für den die Datei geslict wurde, und
   PlateShelf zeigt, ob er verbunden und frei ist. Wurde die Datei für ein anderes Modell geslict,
   warnt PlateShelf und startet erst, wenn du das bestätigst; bei Modellen, die Bambu Studio als
   austauschbar behandelt, etwa P1S und X1 Carbon, ist das nicht nötig.
2. Filamente prüfen: Für jedes Filament der Platte schlägt PlateShelf das AMS-Fach mit gleichem
   Material und der ähnlichsten Farbe vor und weist darauf hin, wenn kein Fach eine ähnliche Farbe
   hat. Platten mit nur einem Filament können auch die externe Spule nehmen.
3. Optionen: Druckbett vorher vermessen (voreingestellt) und Zeitraffer aufnehmen.
4. Bestätigen, dass das Druckbett leer ist und die richtige Druckplatte aufliegt, dann **Druck
   starten**.

PlateShelf lädt die Datei über dieselbe Verbindung wie der Import auf die SD-Karte und startet die
Platte per MQTT. Der Druck erscheint danach wie jeder andere im Druckverlauf, und der Direktimport
holt die Datei nicht noch einmal. Liegt auf der SD-Karte schon eine andere Datei der Bibliothek unter
demselben Namen, bekommt die Datei dort eine Nummer angehängt und ersetzt die andere nicht.

- Geht nur, wenn der Drucker frei ist, und nur für Admins und Benutzer (nicht „Nur lesen“).
- Der Druckverlauf (MQTT-Verbindung) muss eingeschaltet sein.
- Neuere Bambu-Firmware nimmt Startbefehle von anderen Programmen nur im **LAN-Modus mit
  Entwicklermodus** an.
- Prusa, Klipper und OctoPrint werden noch nicht unterstützt.

## Zeitraffer (Bambu Lab)

PlateShelf kann fertige Zeitraffer-Videos von Bambu-Lab-Druckern (`/timelapse/` per FTPS) in den
Bibliotheksordner `.timelapses/` holen und direkt am jeweiligen Druck im Verlauf sowie auf der
Projektseite verknüpfen.

Das ist **standardmäßig aus**. Einschalten unter **Einstellungen → Druckverlauf → Zeitraffer**
(oder mit `TIMELAPSE_IMPORT=true`).

- **Nur lesend auf dem Drucker:** PlateShelf löscht keine Videos auf dem Drucker.
- **Nur neue Drucke:** Beim ersten Abgleich nach dem Einschalten merkt sich PlateShelf bereits
  vorhandene Videos auf dem Drucker, sodass keine Altbestände nachgeladen werden.
- **Speicherlimit:** Über ein optionales Limit in MB werden älteste lokale Zeitraffer automatisch
  entfernt; die Drucke im Verlauf bleiben erhalten.
- **Wiedergabe:** `.mp4`-Videos laufen direkt im Browser; MJPEG-`.avi`-Videos (etwa von P1/A1)
  werden über einen eingebauten Canvas-Player abgespielt, mit Download-Link als Rückfall.
