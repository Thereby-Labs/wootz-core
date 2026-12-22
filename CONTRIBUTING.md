# Zu Wootz Core beitragen

## Wo anfangen?

| Änderung | Einstieg | Kleinste Gegenprobe |
|---|---|---|
| Syntax und Typprüfung | [Parser](compiler/block_parse.py) und [Typprüfung](compiler/block_check.py) | Eine gültige Eingabe und eine Eingabe mit genau einem falschen Typ |
| C11-Ausgabe | [Backend](compiler/block_c.py) | Leerer Puffer, Restbreiten und Überlauf mit einer getrennt berechneten Antwort |
| Projekt und CLI | [Projektformat](compiler/project77.py) und [Befehle](compiler/kit68.py) | Zwei Module, danach ein falsch benannter Export samt Diagnose und Quellstelle |
| Lokale Werkzeuge | [Installer](tools/install.py) und [Werkzeugtest](tools/core/smoke.py) | Frisches Ziel mit Leerzeichen, identische Ausgabe und ein erwarteter Fehler |
| Portierung | [Plattformvergleich](tools/portable.py) | Alle 23 Eingaben einschließlich null Bytes in allen fünf Fassungen prüfen |

Das Projekt verwendet englische Bezeichner und Meldungscodes. Für eine Änderung einen kleinen eigenen Zweig anlegen. Ein minimales Beispiel, die erwartete Ausgabe und den beobachteten Fehler dokumentieren. Persönliche Daten, Zugangsdaten, kundenspezifische Auszüge, Binärdateien und generierte Messberichte weglassen. Nur Beiträge einreichen, für die die nötigen Rechte vorliegen.

## Tests und geänderte Quellen

Im unveränderten Paketstamm vor der Änderung und nach dem Review ausführen.

```sh
python3 -B tools/core/smoke.py
work=$(mktemp -d)
python3 -B -m tools.core14c --output "$work/source.tar"
mkdir "$work/clean"
tar xf "$work/source.tar" -C "$work/clean"
(cd "$work/clean" && python3 -B tools/core/smoke.py)
```

Der Test prüft die ausführbaren Beispiele im [Handbuch](README.md), den Fehlercode eines falschen Typs, einen falschen Einstieg, den nativen Bytezähler, beide Beispielprogramme und die fünf Werkzeuge. Er ist eine erste Funktionsprüfung. Bei Änderungen eigenständige positive und negative Tests ergänzen.

Der Installer vergleicht die Quellen mit `tools/core/pins.json`. Eine bearbeitete Datei zuerst inhaltlich prüfen, ihre SHA-256-Summe mit `sha256sum PFAD` oder `shasum -a 256 PFAD` berechnen und den zugehörigen Eintrag im Manifest aktualisieren. Die Datei enthält ausschließlich die expliziten Namen aus `tools/core14c.py`. Bei Änderungen am Handbuch oder am Lizenztext müssen die beiden Exemplare im Paketstamm und in `tools/core/` identisch sein. Für neue Quelldateien zuerst die Liste und ihre Verwendung im Installer prüfen.

Nach der inhaltlichen Prüfung die geänderten Einträge in `SHA256SUMS` einschließlich des geänderten Manifests aktualisieren. Die Liste enthält jede Paketdatei außer sich selbst, sortiert nach Pfad, mit zwei Leerzeichen zwischen Hash und Pfad. Keine Verzeichnisse automatisch übernehmen. Die Installation prüft ihre Quellen, der Paketbau zusätzlich die vollständige Prüfsummenliste. Neue Archive immer in einem frischen Verzeichnis testen.

## Was gehört in einen Pull Request?

- Zweck der Änderung, minimale Reproduktion und betroffene Schnittstellen.
- Betriebssystem, Architektur, Python- und Compiler-Version, Testbefehle und Ergebnisse.
- Bei Messungen identische Eingaben, Ausgabeprüfung, Zieloptionen und Rohwerte. Abweichungen sowie negative Ergebnisse nennen. Emulation und native Ausführung trennen.
- Herkunft neuer Bestandteile, Lizenzhinweise und verbleibende Grenzen. Der [Lizenztext](LICENSE) gilt für das Kernpaket. Keine Dateien mit ungeklärten Rechten beifügen.
