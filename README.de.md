<p align="center"><img src="app/static/logo.svg" width="96" alt="PlateShelf"></p>

# PlateShelf

[English](README.md) · **Deutsch**

<p align="center">
  <img src="https://img.shields.io/badge/Python-3.15-3776AB?logo=python&logoColor=white" alt="Python 3.15">
  <a href="https://github.com/Schnuecks/plateshelf/pkgs/container/plateshelf"><img src="https://img.shields.io/badge/Docker-ready-2496ED?logo=docker&logoColor=white" alt="Docker ready"></a>
  <img src="https://img.shields.io/badge/platform-amd64%20%7C%20arm64-E4572E" alt="Platform amd64 | arm64">
  <a href="https://github.com/Schnuecks/plateshelf/actions/workflows/ci.yml"><img src="https://github.com/Schnuecks/plateshelf/actions/workflows/ci.yml/badge.svg" alt="CI"></a>
  <a href="https://github.com/Schnuecks/plateshelf/actions/workflows/zap.yml"><img src="https://github.com/Schnuecks/plateshelf/actions/workflows/zap.yml/badge.svg" alt="ZAP scan"></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-AGPL--3.0-4C9A2A" alt="License AGPL-3.0"></a>
  <img src="https://img.shields.io/badge/maintained-yes-4C9A2A" alt="Maintained">
</p>

PlateShelf ist ein selbstgehostetes Archiv für deine 3D-Drucke. Es liest
`.gcode.3mf`-Dateien aus Bambu Studio und OrcaSlicer, `.gcode`-Dateien aus PrusaSlicer,
OrcaSlicer, Cura und ähnlichen Slicern sowie binäre `.bgcode`-Dateien aus PrusaSlicer aus
und zeigt sie so übersichtlich an, wie du es aus dem
Slicer kennst: Platten mit Vorschaubildern, Druckzeit, Gewicht, Filamente mit Farbe und
Kosten, die wichtigsten Druckeinstellungen und eine 3D-Vorschau der Druckbahnen.

![Übersicht aller Projekte](docs/screenshots/overview.png)

## Funktionen

- **Übersicht** aller Projekte mit Suche und Filtern nach Material, Drucker, Status und Tags
- **Projektseite** mit allen Platten, Vorschaubildern, Druckzeit, Gewicht, Filamenten und
  Kosten, dazu Angaben von MakerWorld, sofern in der Datei enthalten
- **3D-Vorschau** der Druckbahnen mit Schichtregler, Wiedergabe des Drucks und Einfärbung
  nach Filament, Linientyp, Geschwindigkeit, Volumenstrom, Lüfter oder Temperatur
- **Automatische Projekte** aus Ordnern oder Dateinamen, Notizen, Tags und Status pro Projekt,
  eigene **Fotos vom Druck** als Titelbild
- **Hochladen** per Drag & Drop, **Papierkorb** mit Wiederherstellen, mehrere Projekte auf
  einmal bearbeiten und Projekte als ZIP
- **Tägliche automatische Sicherungen**, Zurückspielen in der Oberfläche
- **Direktimport von Druckern:** Bambu Lab, Prusa über PrusaLink, Klipper-Drucker über
  Moonraker (etwa Creality K1/K2, Sovol SV08, Qidi, Voron) und OctoPrint
- **Druckverlauf und Statistik:** was wann auf welchem Drucker gedruckt wurde und ob der
  Druck durchlief, mit Notiz und Bewertung pro Druck
- **Erneut drucken (optional, Bambu Lab):** eine geslicte Platte wieder an den Drucker schicken
  und starten, mit Zuordnung der Filamente zu den AMS-Fächern
- **Benutzerkonten** mit Rollen (Admin, Benutzer, Nur lesen), Geräteliste und API-Tokens;
  Single Sign-on mit Authelia, Authentik, Keycloak & Co. (OIDC)
  nur zum Lesen
- **Sechs Sprachen** und **fünf Stile** (Klassisch, Bonbon, Werkbank, Blaupause, Pinnwand), jeweils
  hell und dunkel, als App auf dem Homescreen, Kennzahlen als JSON für Dashboards

![3D-Vorschau: eine zweifarbige Vase entsteht Schicht für Schicht](docs/screenshots/preview-printing.gif)

| Projekt | 3D-Vorschau |
|---|---|
| ![Projektseite](docs/screenshots/project.png) | ![3D-Vorschau, eingefärbt nach Linientyp](docs/screenshots/preview.png) |

| Druckverlauf | Statistik |
|---|---|
| ![Druckverlauf mit laufendem Druck](docs/screenshots/history.png) | ![Statistik der letzten zwölf Monate](docs/screenshots/statistics.png) |

Die Screenshots zeigen die englische Oberfläche; die Sprache lässt sich oben rechts umstellen.

## Schnellstart

Du brauchst Docker mit Docker Compose 2.24 oder neuer (amd64 oder arm64, z. B. Raspberry
Pi 4/5).

```bash
mkdir plateshelf && cd plateshelf
curl -O https://raw.githubusercontent.com/schnuecks/plateshelf/main/compose.yaml
curl -o .env https://raw.githubusercontent.com/schnuecks/plateshelf/main/.env.example
mkdir -p library data
docker compose up -d
```

Öffne `http://<server>:8000` und lege das Admin-Konto an; den Einrichtungscode findest du im
Protokoll (`docker compose logs plateshelf`). Danach legst du deine Druckdateien in den Ordner `library`.
Aktualisieren: `docker compose pull && docker compose up -d`.

## Drucken aus PlateShelf (optional)

Standardmäßig aus. Um eine geslicte Platte direkt von der Projektseite auf einem Bambu-Lab-Drucker
zu drucken:

1. Den Drucker für den Direktimport einrichten und den Druckverlauf eingeschaltet lassen.
2. Am Drucker den **LAN-Only-Modus** und danach den **Entwicklermodus** einschalten (Einstellungen
   → Netzwerk). Sonst lehnt neuere Bambu-Firmware Startbefehle von anderen Programmen ab. In
   diesem Modus ist der Drucker **nicht mit der Bambu-Cloud verbunden**: kein Fernzugriff über
   Bambu Handy, keine Cloud-Drucke.
3. In PlateShelf **Einstellungen → Druckverlauf → Drucken aus PlateShelf erlauben** einschalten
   (oder `PRINT_SEND=true` in der `.env` setzen).

Danach steht bei den Platten **Drucken**. Mehr unter [Drucker](docs/de/printers.md#erneut-drucken-bambu-lab).

## Dokumentation

- [Installation](docs/de/installation.md): Aktualisieren, Reverse-Proxy, Daten und Sicherung
- [Konfiguration](docs/de/configuration.md): alle Einstellungen, Benutzerkonten und Geheimnisse
- [Bedienung](docs/de/usage.md): Bibliothek, Projekte, 3D-Vorschau, Kosten, Papierkorb
- [Drucker und Druckverlauf](docs/de/printers.md): Direktimport, Verlauf, Statistik
- [Dashboard-Widget](docs/de/dashboard.md): Kennzahlen für Homepage und andere
- [Entwicklung](docs/de/development.md): lokal starten, Tests, Übersetzungen

Was sich in einer Version geändert hat, steht im [CHANGELOG](CHANGELOG.md) (auf Englisch).

## Sicherheit

PlateShelf liest Dateien aus dem Internet und spricht mit deinen Druckern, deshalb geht es mit
beidem vorsichtig um:

- **Dateien:** Größengrenzen für jeden Teil einer `.3mf`-, `.gcode`- oder `.bgcode`-Datei (keine
  ZIP-Bomben), sichere Dateinamen, eigene Fotos werden neu kodiert und ohne Metadaten gespeichert.
- **Drucker:** Der Import listet und lädt nur Dateien; das Starten von Drucken ist
  standardmäßig aus und muss ausdrücklich eingeschaltet werden. Mit gesetztem `SECRET_KEY`
  werden die Zugangsdaten der Drucker verschlüsselt gespeichert.
- **Anmeldung:** Begrenzung fehlgeschlagener Anmeldungen je Adresse und je Benutzer, Passkeys,
  Single Sign-on, das nie ein bestehendes Konto über seinen Namen übernimmt, eine strikte
  Content-Security-Policy ohne Inline-Code und ein Container ohne Root.
- **Bei jeder Änderung geprüft:** Python- und Browser-Tests, Trivy-Scan des Images,
  OWASP-ZAP-Baseline-Scan, Dependabot.
- **Überprüft:** Vor der Veröffentlichung ein Sicherheits-Review (mit KI-Unterstützung); die
  Funde wurden behoben, die wichtigsten vorher mit Tests nachgestellt – nachzulesen bei den
  Versionen 0.17 und 0.18 im [Changelog](CHANGELOG.md).

Sicherheitslücken bitte vertraulich melden, siehe [SECURITY.md](SECURITY.md).

## Wie es entsteht

PlateShelf entsteht mit Unterstützung eines KI-Assistenten. Funktionen und Verhalten lege ich
fest, prüfe die Änderungen und teste sie an meinen eigenen Druckern und Testumgebungen (Bambu
Lab, Prusa, Klipper, OctoPrint). Veröffentlicht wird nur, was die automatischen Prüfungen
besteht: Python-Tests, Browsertests und ein Sicherheitsscan des Containers.

## Unterstützen

PlateShelf ist kostenlos und bleibt es. Wenn es dir Zeit spart, kannst du mir einen Kaffee
ausgeben; das hält das Projekt am Laufen. Danke!

<p>
  <a href="https://ko-fi.com/schnuecks"><img src="https://ko-fi.com/img/githubbutton_sm.svg" alt="Support me on Ko-fi"></a>
</p>

## Rückmeldungen

Fehler und Ideen sind als [Issue auf GitHub](https://github.com/schnuecks/plateshelf/issues)
willkommen. Bei Fehlern füge bitte den Text aus „Einstellungen“ → „Diagnose“ → „Kopieren“
ein; er enthält keine Zugangsdaten, Adressen oder Druckernamen. Siehe auch
[CONTRIBUTING](CONTRIBUTING.md) und [SECURITY](SECURITY.md).

## Lizenz

Copyright (C) 2026 Schnuecks

PlateShelf ist freie Software unter der
[GNU Affero General Public License, Version 3 oder später](LICENSE)
(AGPL-3.0-or-later). Du darfst es nutzen, verändern und weitergeben.

Gibst du eine veränderte Fassung weiter oder bietest sie anderen über ein Netzwerk zur
Nutzung an, musst du ihnen den Quellcode deiner Fassung unter derselben Lizenz
zugänglich machen. Der Link „Quellcode auf GitHub“ im Footer erfüllt das für diese
Fassung; bei einer eigenen Fassung passe ihn auf deinen Quellcode an (`APP_REPO` in
`app/web.py`).

Das Programm wird ohne jede Gewährleistung bereitgestellt. Einzelheiten stehen in der
[Lizenz](LICENSE). `app/static/vendor/` enthält [three.js](https://threejs.org) und
OrbitControls, beide unter der MIT-Lizenz (siehe `three-LICENSE`), die mit der AGPL
vereinbar ist. Die Schriften Barlow in `app/static/fonts/` stehen unter der SIL Open Font
License (siehe `OFL.txt` dort); PlateShelf liefert sie selbst aus, keine Seite lädt etwas von
Google oder anderen Servern.
